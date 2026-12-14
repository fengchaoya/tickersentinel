import Foundation
import TickerSentinelCore

/// 设置模式网页起不来的原因（给用户看的原文）
struct SetupServerFailure: Error, CustomStringConvertible {
    let message: String
    init(_ message: String) { self.message = message }
    var description: String { message }
}

/// 设置模式网页的子进程（`python -m tickersentinel.setup_server --parent-pid <外壳 pid>`，docs/macos-app.md §4.1）。
/// 没有盯盘网页时（向导、已停止时的设置、配置修复、端口冲突）由外壳起它，窗口里装它给的随机端口；同一时间最多一个。
/// 不进 launchd：app 退出时停掉它；外壳崩溃时它自己每 2 秒查一次父进程，父进程没了就退出。
@MainActor
final class SetupServerController {
    /// 等 stdout 第一行（ready / error）的上限
    static let readyTimeout: TimeInterval = 20
    /// stop：SIGTERM 之后最多等这么久，不退就 SIGKILL
    nonisolated static let stopGrace: TimeInterval = 5

    /// 进程意外退出（不是外壳停的）：参数是给用户看的一行说明
    var onUnexpectedExit: ((String) -> Void)?

    private(set) var home: String?
    /// http://127.0.0.1:<端口>/（ready 之后才有）
    private(set) var baseURL: URL?
    private(set) var port: Int?
    private var process: Process?
    private var starting: (home: String, task: Task<Result<URL, SetupServerFailure>, Never>)?
    /// 每起一个进程加一：旧进程的退出、旧的启动结果对不上就不理
    private var generation = 0

    /// 现在活着的那个（applicationWillTerminate 用）
    private(set) static weak var current: SetupServerController?

    init() {
        SetupServerController.current = self
    }

    var isRunning: Bool { baseURL != nil && process?.isRunning == true }

    func url(path: String) -> URL? {
        baseURL.map { WindowRoute.url(base: $0, path: path) }
    }

    /// 同一个 home 已经在跑（或正在起）就复用；home 变了先停旧的。成功返回 base URL（http://127.0.0.1:<端口>/）。
    func ensureRunning(home: String, env: ShellEnvironment) async -> Result<URL, SetupServerFailure> {
        if let h = self.home, !DataHome.sameDirectory(h, home) { stop() }
        if isRunning, let base = baseURL { return .success(base) }
        if let s = starting, s.home == home { return await s.task.value }
        stop()
        generation += 1
        let gen = generation
        self.home = home
        let task = Task { await self.launch(home: home, env: env, generation: gen) }
        starting = (home, task)
        let result = await task.value
        if generation == gen { starting = nil }
        return result
    }

    private func launch(home: String, env: ShellEnvironment, generation gen: Int) async -> Result<URL, SetupServerFailure> {
        guard let py = env.python?.path, FileManager.default.isExecutableFile(atPath: py) else {
            return .failure(SetupServerFailure(L("找不到内核的 Python（app 包里应有 Resources/python/bin/python3；开发时设 TSEN_PYTHON）")))
        }
        let fm = FileManager.default
        let p = Process()
        p.executableURL = URL(fileURLWithPath: py)
        p.arguments = ["-m", "tickersentinel.setup_server", "--parent-pid", String(getpid())]
        p.environment = env.processEnvironment(home: home)
        p.currentDirectoryURL = URL(fileURLWithPath: fm.fileExists(atPath: home) ? home : env.userHome.path, isDirectory: true)
        p.standardInput = FileHandle.nullDevice
        // stderr 追加到 HOME/logs/setup-server.log（建不了就丢掉）
        let logs = (home as NSString).appendingPathComponent("logs")
        try? fm.createDirectory(atPath: logs, withIntermediateDirectories: true)
        let logPath = (logs as NSString).appendingPathComponent("setup-server.log")
        if !fm.fileExists(atPath: logPath) { fm.createFile(atPath: logPath, contents: nil) }
        let logHandle = FileHandle(forWritingAtPath: logPath)
        if let h = logHandle {
            h.seekToEndOfFile()
            p.standardError = h
        } else {
            p.standardError = FileHandle.nullDevice
        }
        let outPipe = Pipe()
        p.standardOutput = outPipe

        let first = FirstLine()
        outPipe.fileHandleForReading.readabilityHandler = { h in
            let chunk = h.availableData
            if chunk.isEmpty {  // EOF：进程关了 stdout（退出了）
                h.readabilityHandler = nil
                first.finish(nil, .eof)
                return
            }
            first.append(chunk)  // 第一行之后照样读走、丢掉（免得管道写满把子进程卡住）
        }
        p.terminationHandler = { [weak self] proc in
            let status = proc.terminationStatus
            // 一般先读到 EOF（管道里剩下的那一行先交出去）；孙进程拿着管道不放时 1 秒后也算结束
            DispatchQueue.global().asyncAfter(deadline: .now() + 1) { first.finish(nil, .eof) }
            DispatchQueue.main.async {
                MainActor.assumeIsolated { self?.exited(generation: gen, status: status) }
            }
        }
        do {
            try p.run()
        } catch {
            outPipe.fileHandleForReading.readabilityHandler = nil
            try? logHandle?.close()
            return .failure(SetupServerFailure(L("运行 {0} 失败：{1}", py, error.localizedDescription)))
        }
        try? outPipe.fileHandleForWriting.close()
        try? logHandle?.close()  // 子进程有自己的一份
        process = p

        let (line, ending) = await first.wait(timeout: Self.readyTimeout)
        guard generation == gen else {  // 等的时候被 stop 了（换了数据文件夹、离开了设置页）
            Self.terminate(p)
            return .failure(SetupServerFailure(L("设置模式网页已停止")))
        }
        let parsed = line.flatMap { SetupReadyLine.parse($0) }
        switch parsed {
        case .ready(let port, _, _)?:
            let base = WebEndpoint.baseURL(host: "127.0.0.1", port: port)
            self.port = port
            self.baseURL = base
            return .success(base)
        case .error(let msg)?:
            stop()
            return .failure(SetupServerFailure(msg))
        case nil:
            let why: String
            if let line {
                why = L("第一行输出认不出：{0}", String(line.prefix(200)))
            } else if ending == .timeout {
                why = L("{0} 秒内没有回应", String(Int(Self.readyTimeout)))
            } else {
                // 读到 EOF：进程在退出，等它一下拿退出码
                for _ in 0..<20 where p.isRunning { try? await Task.sleep(nanoseconds: 50_000_000) }
                why = p.isRunning ? L("设置模式网页关掉了输出") : L("进程退出了（退出码 {0}）", String(p.terminationStatus))
            }
            stop()
            return .failure(SetupServerFailure(why + "\n" + L("详细信息在 {0}", logPath)))
        }
    }

    /// 停掉（SIGTERM，最多等 5 秒，不退就 SIGKILL）；幂等，不阻塞主线程。
    func stop() {
        generation += 1
        starting = nil
        baseURL = nil
        port = nil
        home = nil
        guard let p = process else { return }
        process = nil
        Self.terminate(p)
    }

    /// app 退出时：同步等它退出（最多 5 秒）
    func stopAndWait() {
        let p = process
        stop()
        guard let p else { return }
        let deadline = Date().addingTimeInterval(Self.stopGrace + 0.5)
        while p.isRunning && Date() < deadline { usleep(50_000) }
    }

    static func stopForTermination() {
        current?.stopAndWait()
    }

    private nonisolated static func terminate(_ p: Process) {
        guard p.isRunning else { return }
        p.terminate()  // SIGTERM：setup_server 自己处理，正常退出
        let pid = p.processIdentifier
        DispatchQueue.global().asyncAfter(deadline: .now() + stopGrace) {
            if p.isRunning { kill(pid, SIGKILL) }
        }
    }

    private func exited(generation gen: Int, status: Int32) {
        guard gen == generation, baseURL != nil else { return }  // 外壳自己停的、或还在等第一行（那边会报错）
        process = nil
        baseURL = nil
        port = nil
        home = nil
        onUnexpectedExit?(L("设置模式网页退出了（退出码 {0}）", String(status)))
    }
}

/// 读 stdout 的第一行（跨线程：readabilityHandler 在后台队列）。
private final class FirstLine: @unchecked Sendable {
    enum Ending { case line, eof, timeout }

    private let lock = NSLock()
    private var buffer = Data()
    private var result: (String?, Ending)?
    private var waiter: CheckedContinuation<(String?, Ending), Never>?

    func append(_ chunk: Data) {
        lock.lock()
        if result != nil { lock.unlock(); return }
        buffer.append(chunk)
        let text: String?
        if let nl = buffer.firstIndex(of: UInt8(ascii: "\n")) {
            text = String(decoding: buffer[buffer.startIndex..<nl], as: UTF8.self)
        } else if buffer.count > 64 * 1024 {  // 第一行不会这么长：当认不出
            text = String(decoding: buffer.prefix(300), as: UTF8.self)
        } else {
            text = nil
        }
        lock.unlock()
        if let text { finish(text, .line) }
    }

    func finish(_ text: String?, _ ending: Ending) {
        lock.lock()
        if result != nil { lock.unlock(); return }
        result = (text, ending)
        let w = waiter
        waiter = nil
        lock.unlock()
        w?.resume(returning: (text, ending))
    }

    func wait(timeout: TimeInterval) async -> (String?, Ending) {
        DispatchQueue.global().asyncAfter(deadline: .now() + timeout) { [weak self] in self?.finish(nil, .timeout) }
        return await withCheckedContinuation { (cont: CheckedContinuation<(String?, Ending), Never>) in
            lock.lock()
            if let r = result {
                lock.unlock()
                cont.resume(returning: r)
                return
            }
            waiter = cont
            lock.unlock()
        }
    }
}
