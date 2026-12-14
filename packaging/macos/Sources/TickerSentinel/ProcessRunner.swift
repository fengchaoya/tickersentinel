import Foundation
import TickerSentinelCore

/// 跑一个外部命令的结果。
struct ProcessResult: Sendable {
    var status: Int32
    var stdout: Data
    var stderr: Data
    var timedOut: Bool
    /// 根本没跑起来（找不到可执行文件之类）时的说明
    var launchError: String?

    var ok: Bool { launchError == nil && !timedOut && status == 0 }
    var out: String { String(decoding: stdout, as: UTF8.self) }
    var err: String { String(decoding: stderr, as: UTF8.self) }

    /// 给用户看的一行说明（出错时）
    var summary: String {
        if let e = launchError { return e }
        if timedOut { return L("超时没有结束") }
        let text = (err.isEmpty ? out : err).trimmingCharacters(in: .whitespacesAndNewlines)
        let last = text.split(whereSeparator: \.isNewline).suffix(3).joined(separator: " ")
        return last.isEmpty ? L("退出码 {0}", String(status)) : last
    }
}

/// 所有外部命令（python、launchctl）都走这里：后台执行、带超时、捕获 stdout / stderr。
enum ProcessRunner {
    private final class Box: @unchecked Sendable {
        let lock = NSLock()
        var out = Data()
        var err = Data()
        var done = false
        var timedOut = false
    }

    static func run(_ executable: String, _ arguments: [String], environment: [String: String]? = nil,
                    currentDirectory: String? = nil, timeout: TimeInterval) async -> ProcessResult {
        await withCheckedContinuation { (cont: CheckedContinuation<ProcessResult, Never>) in
            let p = Process()
            p.executableURL = URL(fileURLWithPath: executable)
            p.arguments = arguments
            if let environment { p.environment = environment }
            if let dir = currentDirectory, FileManager.default.fileExists(atPath: dir) {
                p.currentDirectoryURL = URL(fileURLWithPath: dir, isDirectory: true)
            }
            let outPipe = Pipe(), errPipe = Pipe()
            p.standardOutput = outPipe
            p.standardError = errPipe
            p.standardInput = FileHandle.nullDevice
            let box = Box()
            let group = DispatchGroup()

            func finish(_ result: ProcessResult) {
                box.lock.lock()
                let already = box.done
                box.done = true
                box.lock.unlock()
                if !already { cont.resume(returning: result) }
            }

            for (pipe, isOut) in [(outPipe, true), (errPipe, false)] {
                group.enter()
                pipe.fileHandleForReading.readabilityHandler = { h in
                    let chunk = h.availableData
                    if chunk.isEmpty {
                        h.readabilityHandler = nil
                        group.leave()
                        return
                    }
                    box.lock.lock()
                    if isOut { box.out.append(chunk) } else { box.err.append(chunk) }
                    box.lock.unlock()
                }
            }
            group.enter()
            p.terminationHandler = { _ in group.leave() }

            do {
                try p.run()
            } catch {
                outPipe.fileHandleForReading.readabilityHandler = nil
                errPipe.fileHandleForReading.readabilityHandler = nil
                finish(ProcessResult(status: -1, stdout: Data(), stderr: Data(), timedOut: false,
                                     launchError: L("运行 {0} 失败：{1}", executable, error.localizedDescription)))
                return
            }
            // 子进程那一端的写口在父进程里要关掉，否则读不到 EOF
            try? outPipe.fileHandleForWriting.close()
            try? errPipe.fileHandleForWriting.close()

            group.notify(queue: .global()) {
                box.lock.lock()
                let r = ProcessResult(status: p.terminationStatus, stdout: box.out, stderr: box.err, timedOut: box.timedOut,
                                      launchError: nil)
                box.lock.unlock()
                finish(r)
            }

            DispatchQueue.global().asyncAfter(deadline: .now() + timeout) {
                guard p.isRunning else { return }
                box.lock.lock(); box.timedOut = true; box.lock.unlock()
                p.terminate()
                DispatchQueue.global().asyncAfter(deadline: .now() + 3) {
                    if p.isRunning { kill(p.processIdentifier, SIGKILL) }
                    // 孙进程还拿着管道不放时，别一直等 EOF
                    DispatchQueue.global().asyncAfter(deadline: .now() + 2) {
                        box.lock.lock()
                        let r = ProcessResult(status: p.isRunning ? -1 : p.terminationStatus, stdout: box.out, stderr: box.err,
                                              timedOut: true, launchError: nil)
                        box.lock.unlock()
                        outPipe.fileHandleForReading.readabilityHandler = nil
                        errPipe.fileHandleForReading.readabilityHandler = nil
                        finish(r)
                    }
                }
            }
        }
    }
}
