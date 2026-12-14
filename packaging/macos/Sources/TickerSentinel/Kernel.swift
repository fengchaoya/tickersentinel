import Foundation
import TickerSentinelCore

/// 外壳运行时的固定信息：Python 在哪、LaunchAgent label、外壳版本。
struct ShellEnvironment: Sendable {
    let python: PythonLocation?
    let label: String
    let uid: UInt32
    let userHome: URL
    let inherited: [String: String]
    /// Info.plist 的 TSKernelVersion（build.py 写进去的完整版本，含 rc 之类后缀），没有时 CFBundleShortVersionString（只能是点分数字）；没打包时 "dev"
    let shellVersion: String
    /// app 从哪里运行：不在装好的位置（路径随机化 / DMG / 只读卷）时不许启动服务、写 LaunchAgent、装命令行工具
    var installLocation: InstallLocation = .installed

    static func current() -> ShellEnvironment {
        let env = ProcessInfo.processInfo.environment
        let info = Bundle.main.infoDictionary
        let version = ["TSKernelVersion", "CFBundleShortVersionString"].lazy
            .compactMap { (info?[$0] as? String).flatMap { $0.isEmpty ? nil : $0 } }.first ?? "dev"
        // 没打包（swift run）时 Bundle.main.resourceURL 是可执行文件所在目录，里面没有 python/：照样给出路径，appinfo 会报“找不到”
        return ShellEnvironment(python: PythonLocation.resolve(environment: env, resourceURL: Bundle.main.resourceURL),
                                // 不合法的 TSEN_LAUNCHD_LABEL 在 Entry 里就拒绝运行了，这里不会悄悄退回正式 label
                                label: (try? LaunchAgent.label(environment: env)) ?? LaunchAgent.defaultLabel, uid: getuid(),
                                userHome: FileManager.default.homeDirectoryForCurrentUser, inherited: env, shellVersion: version,
                                installLocation: InstallProbe.current)
    }

    var plistURL: URL { LaunchAgent.plistURL(label: label, userHome: userHome) }
    var serviceTarget: String { LaunchAgent.serviceTarget(uid: uid, label: label) }
    var domain: String { LaunchAgent.domain(uid: uid) }
    var isOfficialLabel: Bool { label == LaunchAgent.defaultLabel }

    func processEnvironment(home: String) -> [String: String] {
        KernelEnvironment.forProcess(inherited: inherited, home: home,
                                     devPythonPath: python?.isDevelopment == true ? python?.pythonPath : nil)
    }
}

/// 调用内核（python -m tickersentinel …）。都在后台、带超时。
struct Kernel: Sendable {
    let env: ShellEnvironment
    let home: String

    enum KernelError: Error, CustomStringConvertible {
        case noPython
        case failed(String)

        var description: String {
            switch self {
            case .noPython: return L("找不到内核的 Python（app 包里应有 Resources/python/bin/python3；开发时设 TSEN_PYTHON）")
            case .failed(let s): return s
            }
        }
    }

    func pythonPath() throws -> String {
        guard let p = env.python?.path, FileManager.default.isExecutableFile(atPath: p) else { throw KernelError.noPython }
        return p
    }

    func run(_ args: [String], timeout: TimeInterval) async throws -> ProcessResult {
        let py = try pythonPath()
        // 工作目录：HOME 已有就用它，否则用户主目录（不在 app 包里跑，免得相对路径落进包里）
        let cwd = FileManager.default.fileExists(atPath: home) ? home : env.userHome.path
        return await ProcessRunner.run(py, args, environment: env.processEnvironment(home: home), currentDirectory: cwd,
                                       timeout: timeout)
    }

    /// python -m tickersentinel.appinfo（目标 1 秒内；冷启动、磁盘忙时给 20 秒）
    func appInfo() async throws -> (AppInfo, Data) {
        let r = try await run(["-m", "tickersentinel.appinfo"], timeout: 20)
        guard r.launchError == nil, !r.timedOut else { throw KernelError.failed(r.summary) }
        do {
            return (try AppInfo.decode(r.stdout), r.stdout)
        } catch {
            let detail = r.err.trimmingCharacters(in: .whitespacesAndNewlines)
            throw KernelError.failed(detail.isEmpty ? String(describing: error)
                                     : String(detail.split(whereSeparator: \.isNewline).suffix(3).joined(separator: " ")))
        }
    }

    /// python -m tickersentinel init（从不覆盖已有文件）
    func initialize() async throws -> ProcessResult {
        try await run(["-m", "tickersentinel", "init"], timeout: 120)
    }

    /// python -m tickersentinel migrate --from DIR（拷数据库可能要一会儿）
    func migrate(from dir: String) async throws -> ProcessResult {
        try await run(["-m", "tickersentinel", "migrate", "--from", dir], timeout: 1800)
    }
}
