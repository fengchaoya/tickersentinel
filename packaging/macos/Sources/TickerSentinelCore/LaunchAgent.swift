import Foundation

/// 后台盯盘服务 = 一个 LaunchAgent（docs/macos-app.md §4.1）。这里只算 plist 的内容和 launchctl 的参数，不调用任何系统命令。
public enum LaunchAgent {
    /// 正式的 label。测试用环境变量 TSEN_LAUNCHD_LABEL 换掉，别碰正式那个。
    public static let defaultLabel = "io.github.fengchaoya.tickersentinel.monitor"
    public static let labelEnv = "TSEN_LAUNCHD_LABEL"

    /// label 只许字母、数字、点、横线、下划线（会拼进文件名和 launchctl 的服务路径）。
    public static func isValidLabel(_ s: String) -> Bool {
        !s.isEmpty && s.count <= 200 && s.unicodeScalars.allSatisfy {
            CharacterSet.alphanumerics.contains($0) && $0.isASCII || "._-".unicodeScalars.contains($0)
        } && !s.hasPrefix(".")
    }

    public struct InvalidLabel: Error, CustomStringConvertible {
        public let value: String
        public var description: String { "\(LaunchAgent.labelEnv)=\(value) 不是合法的 label（只许字母、数字、点、横线、下划线）" }
    }

    /// 环境变量 TSEN_LAUNCHD_LABEL（设了就必须合法：不合法时抛错，绝不悄悄退回正式 label——那会动到正式的服务），没设时用正式 label。
    public static func label(environment: [String: String]) throws -> String {
        guard let raw = environment[labelEnv] else { return defaultLabel }
        let s = raw.trimmingCharacters(in: .whitespaces)
        guard isValidLabel(s) else { throw InvalidLabel(value: raw) }
        return s
    }

    public static func plistURL(label: String, userHome: URL) -> URL {
        userHome.appendingPathComponent("Library/LaunchAgents", isDirectory: true).appendingPathComponent("\(label).plist")
    }

    /// 用命令行 --home 临时指定了数据文件夹（只管这一次，§4.2）、用的又是正式 label 时，不许启动 / 停止 / 重启服务：
    /// 启动、重启会把常驻的 LaunchAgent 改成指向这个临时数据文件夹（RunAtLoad，以后每次登录都跑它），停止会停掉设置里那个数据文件夹的
    /// 正式服务。返回拒绝的说明；可以时 nil。
    public static func overrideRefusal(homeOverridden: Bool, label: String) -> String? {
        guard homeOverridden, label == defaultLabel else { return nil }
        return L("用 --home 临时指定数据文件夹时，不能启动、停止或重启正式的盯盘服务（它属于设置里的数据文件夹）。测试请同时设环境变量 {0} 换一个 label。",
                 labelEnv)
    }

    public static func domain(uid: UInt32) -> String { "gui/\(uid)" }
    public static func serviceTarget(uid: UInt32, label: String) -> String { "gui/\(uid)/\(label)" }
}

/// 写进 ~/Library/LaunchAgents/<label>.plist 的内容。每次启动服务前按当前的 app 位置、HOME、选项重新生成。
public struct LaunchAgentSpec: Equatable, Sendable {
    public var label: String
    /// app 里的 python3（开发时是 TSEN_PYTHON）
    public var python: String
    /// 数据目录（TICKERSENTINEL_HOME）
    public var home: String
    /// 盯盘时防止空闲睡眠：外面包一层 /usr/bin/caffeinate -is（它会把 SIGTERM 转给子进程，launchd 停服务时内核照样能正常收尾）
    public var preventSleep: Bool
    /// 额外的环境变量（开发 / 测试模式下外壳自己的 PYTHONPATH）
    public var extraEnvironment: [String: String]

    public static let caffeinate = "/usr/bin/caffeinate"
    public static let throttleInterval = 30
    /// 内核退出时最多等 60 秒后台归因，再留一点余量
    public static let exitTimeOut = 90

    public init(label: String, python: String, home: String, preventSleep: Bool = true, extraEnvironment: [String: String] = [:]) {
        self.label = label
        self.python = python
        self.home = home
        self.preventSleep = preventSleep
        self.extraEnvironment = extraEnvironment
    }

    public var logsDir: String { (home as NSString).appendingPathComponent("logs") }
    public var logFile: String { (logsDir as NSString).appendingPathComponent("tsen.log") }
    public var launchdLog: String { (logsDir as NSString).appendingPathComponent("launchd.log") }

    public var programArguments: [String] {
        let run = [python, "-m", "tickersentinel", "run", "--log-file", logFile]
        return preventSleep ? [LaunchAgentSpec.caffeinate, "-is"] + run : run
    }

    public var environment: [String: String] {
        var env = extraEnvironment
        for (k, v) in KernelEnvironment.fixed(home: home) { env[k] = v }
        env["TICKERSENTINEL_LAUNCHED_BY"] = "app"
        return env
    }

    /// plist 的字典（键见 §4.1）。
    public var dictionary: [String: Any] {
        [
            "Label": label,
            "ProgramArguments": programArguments,
            "EnvironmentVariables": environment,
            "WorkingDirectory": home,
            "RunAtLoad": true,
            "KeepAlive": ["SuccessfulExit": false],  // 崩溃自动拉起，正常退出不拉
            "ThrottleInterval": LaunchAgentSpec.throttleInterval,
            "ExitTimeOut": LaunchAgentSpec.exitTimeOut,
            "StandardOutPath": launchdLog,
            "StandardErrorPath": launchdLog,
            "ProcessType": "Interactive",  // 不让系统按后台任务降低定时器精度和 CPU 优先级
        ]
    }

    public func xmlData() throws -> Data {
        try PropertyListSerialization.data(fromPropertyList: dictionary, format: .xml, options: 0)
    }

    /// 磁盘上已有的 plist 和现在要写的是否一样（不一样时“重启”要重写再加载，而不是 kickstart）。
    public func matches(plistData data: Data) -> Bool {
        guard let existing = try? PropertyListSerialization.propertyList(from: data, options: [], format: nil) as? NSDictionary else {
            return false
        }
        return existing.isEqual(to: dictionary)
    }
}

/// 调用内核时一律带的环境变量（§4.1）。LaunchAgent plist、外壳起的 Process、~/.local/bin/tsen 都用这一份
/// （packaging/macos/build.py 的 KERNEL_FIXED_ENV 是它的副本，冒烟按它跑；tests/test_build_script.py 核对两边一致）。
public enum KernelEnvironment {
    /// - PYTHONDONTWRITEBYTECODE：app 里的模块都已按 unchecked-hash 预编译，这里再保险一层——运行时往 app 包里写 .pyc 会破坏签名封条。
    /// - PYTHONNOUSERSITE：不加载用户 site-packages（~/.local/lib/python3.12/site-packages：`pip install --user` 装的 pandas 之类会排在
    ///   app 自己的 site-packages 前面，把 requirements.lock 锁定的版本遮住；那里的 .pth 每次启动还会执行）。
    /// - PYTHONSAFEPATH：`python -m` 不把当前目录放进 sys.path 最前面（plist 的 WorkingDirectory 是数据文件夹，命令行工具在读者的
    ///   研究项目里跑：那里的 calendar.py、statistics.py 会遮住标准库）。
    public static func fixed(home: String) -> [String: String] {
        ["TICKERSENTINEL_HOME": home, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
         "PYTHONNOUSERSITE": "1", "PYTHONSAFEPATH": "1"]
    }

    /// 继承来的环境里要去掉的 Python 变量（会把别处的代码、配置带进来）。PYTHONPATH 只在开发模式下由外壳重新设。
    public static let strippedPythonVariables = ["PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONUSERBASE", "PYTHONEXECUTABLE",
                                                 "VIRTUAL_ENV"]

    /// 给 Process 用的完整环境：继承外壳的环境，但去掉会干扰内核的变量（TICKERSENTINEL_*：数据目录由外壳指定，
    /// TICKERSENTINEL_SETTINGS 之类该由 HOME 里的 .env 决定；PYTHONHOME；不是开发模式时的 PYTHONPATH），再加上固定的几个。
    public static func forProcess(inherited: [String: String], home: String, devPythonPath: String?) -> [String: String] {
        var env = inherited.filter { key, _ in
            !key.hasPrefix("TICKERSENTINEL_") && !strippedPythonVariables.contains(key)
        }
        if let pp = devPythonPath, !pp.isEmpty { env["PYTHONPATH"] = pp }
        for (k, v) in fixed(home: home) { env[k] = v }
        return env
    }
}

/// `launchctl print gui/<uid>/<label>` 的输出里外壳关心的几项（只看第一层的键，嵌套块里的同名键不算；
/// 例外是第一层的 `environment = { K => V }` 块，读出服务的环境变量）。
public struct LaunchdServiceInfo: Equatable, Sendable {
    public var state: String?
    public var pid: Int?
    /// nil = 从没退出过（"(never exited)"）或没写
    public var lastExitCode: Int?
    public var lastTerminatingSignal: String?
    public var runs: Int?
    public var path: String?
    /// 服务的环境变量（plist 的 EnvironmentVariables）
    public var environment: [String: String]

    public init(state: String? = nil, pid: Int? = nil, lastExitCode: Int? = nil, lastTerminatingSignal: String? = nil,
                runs: Int? = nil, path: String? = nil, environment: [String: String] = [:]) {
        self.state = state
        self.pid = pid
        self.lastExitCode = lastExitCode
        self.lastTerminatingSignal = lastTerminatingSignal
        self.runs = runs
        self.path = path
        self.environment = environment
    }

    /// 服务用的数据文件夹（环境变量 TICKERSENTINEL_HOME）；读不到时 nil
    public var home: String? {
        environment["TICKERSENTINEL_HOME"].flatMap { $0.isEmpty ? nil : $0 }
    }

    public var isRunning: Bool { !isStopping && (state == "running" || (pid ?? 0) > 0) }

    /// launchctl bootout 之后、进程退出之前：state 是 "SIGTERMed"（超时后 "SIGKILLed"）之类
    public var isStopping: Bool {
        guard let s = state?.lowercased() else { return false }
        return s.hasPrefix("sig") || s == "exiting" || s == "stopping"
    }

    /// 上一次是异常退出（退出码非 0）。被信号结束（停止、kickstart -k 重启都会发 SIGTERM）不算。
    public var lastExitFailed: Bool {
        if let c = lastExitCode, c != 0 { return true }
        return false
    }

    public static func parse(_ text: String) -> LaunchdServiceInfo {
        var info = LaunchdServiceInfo()
        var depth = 0
        var inEnvironment = false
        for raw in text.split(whereSeparator: \.isNewline) {
            let line = raw.trimmingCharacters(in: .whitespaces)
            // 第一行 "gui/501/label = {" 把深度提到 1；第一层的键就在深度 1
            let opens = line.hasSuffix("{") ? 1 : 0
            let closes = line == "}" || line.hasPrefix("}") ? 1 : 0
            if depth == 1, opens == 1 { inEnvironment = line == "environment = {" }
            if depth == 2, inEnvironment, opens == 0, closes == 0, let arrow = line.range(of: " => ") {
                info.environment[String(line[..<arrow.lowerBound])] = String(line[arrow.upperBound...])
            }
            if depth == 1, opens == 0, closes == 0, let eq = line.range(of: " = ") {
                let key = String(line[..<eq.lowerBound])
                let value = String(line[eq.upperBound...]).trimmingCharacters(in: .whitespaces)
                switch key {
                case "state": info.state = value
                case "pid": info.pid = Int(value)
                case "last exit code": info.lastExitCode = leadingInt(value)
                case "last terminating signal": info.lastTerminatingSignal = value.isEmpty ? nil : value
                case "runs": info.runs = Int(value)
                case "path": info.path = value
                default: break
                }
            }
            depth += opens - closes
            if depth < 0 { depth = 0 }
        }
        return info
    }

    /// "1" → 1；"78: EX_CONFIG" → 78；"(never exited)" → nil
    static func leadingInt(_ s: String) -> Int? {
        let head = s.prefix { $0 == "-" || $0.isNumber }
        return head.isEmpty || head == "-" ? nil : Int(head)
    }
}
