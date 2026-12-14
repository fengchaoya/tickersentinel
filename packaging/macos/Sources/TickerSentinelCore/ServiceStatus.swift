import Foundation

/// 网页 `/api/status` 的回答（web/factory.py）：`{"mode", "mode_name", "running", "age_seconds", "heartbeat": {"at", "pid", ...},
/// "pid", "home", "version", "executable", "segments"}`。
public struct WebStatus: Equatable, Sendable {
    public var mode: String?
    public var running: Bool
    public var ageSeconds: Double?
    public var heartbeatAt: Date?
    /// 写心跳的 tsen run 的 pid（可能是上一次运行留下的）
    public var pid: Int?
    /// 回答这个请求的网页进程的 pid（随 tsen run 运行时就是 tsen run 自己）
    public var serverPid: Int?
    /// 网页进程的数据文件夹（TICKERSENTINEL_HOME）：和 appinfo 的 home 比，认出端口上是不是别的数据文件夹的 tickersentinel
    public var home: String?
    /// 网页进程的内核版本
    public var version: String?
    /// 网页进程启动时 Python 可执行文件的身份 "st_dev:st_ino"（app 换了新版、服务还在跑旧的时和 app 包里的对不上）
    public var executable: String?

    public init(mode: String? = nil, running: Bool = false, ageSeconds: Double? = nil, heartbeatAt: Date? = nil, pid: Int? = nil,
                serverPid: Int? = nil, home: String? = nil, version: String? = nil, executable: String? = nil) {
        self.mode = mode
        self.running = running
        self.ageSeconds = ageSeconds
        self.heartbeatAt = heartbeatAt
        self.pid = pid
        self.serverPid = serverPid
        self.home = home
        self.version = version
        self.executable = executable
    }

    public static func decode(_ data: Data) -> WebStatus? {
        guard let d = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        let hb = d["heartbeat"] as? [String: Any]
        let age = (d["age_seconds"] as? NSNumber).flatMap { AppInfo.isBool($0) ? nil : $0.doubleValue }
        return WebStatus(mode: d["mode"] as? String,
                         running: AppInfo.bool(d["running"]) ?? false,
                         ageSeconds: age,
                         heartbeatAt: (hb?["at"] as? String).flatMap(parseISODate),
                         pid: AppInfo.int(hb?["pid"]),
                         serverPid: AppInfo.int(d["pid"]),
                         home: AppInfo.nonEmpty(d["home"] as? String),
                         version: AppInfo.nonEmpty(d["version"] as? String),
                         executable: AppInfo.nonEmpty(d["executable"] as? String))
    }

    /// Python 的 datetime.isoformat()：可能带微秒、带 +00:00。
    public static func parseISODate(_ s: String) -> Date? {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let d = f.date(from: s) { return d }
        f.formatOptions = [.withInternetDateTime]
        if let d = f.date(from: s) { return d }
        // 微秒（6 位小数）ISO8601DateFormatter 有的版本不认：截成毫秒再试
        if let dot = s.firstIndex(of: "."), let tz = s[dot...].firstIndex(where: { $0 == "+" || $0 == "-" || $0 == "Z" }) {
            let frac = s[s.index(after: dot)..<tz].prefix(3)
            let trimmed = String(s[..<dot]) + "." + frac + String(s[tz...])
            f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
            return f.date(from: trimmed)
        }
        return nil
    }
}

/// 外壳显示的服务状态（§4.1）。
public enum ServiceState: Equatable, Sendable {
    /// 找不到 Python / appinfo 跑不起来
    case kernelUnavailable(String)
    case notInitialized
    case configError(String)
    case stopped
    /// launchd 在跑但网页还没响应（最多等 90 秒）
    case starting
    /// 已发出停止（launchd 显示 SIGTERMed 之类），内核还在收尾
    case stopping
    case running
    /// 网页能连上但 `running` 为假（心跳过期），或进程在但网页一直不响应
    case stale
    /// launchd 里的服务上次异常退出（last exit code 非 0）
    case crashing(exitCode: Int?)
    /// 同一个 HOME 已经有别的 `tsen run` 在跑（不是这个 app 的服务）：提示，不去抢
    case external
    /// 网页端口上回答的是另一个 tickersentinel（别的数据文件夹的 tsen run，或单独运行的 tsen web），不是这个数据文件夹的。
    /// serviceLoaded：这个 app 的服务是否已加载（已加载时可以停止 / 重启）
    case portConflict(port: Int, serviceLoaded: Bool)
    /// 这个 label 的服务已加载，但指向另一个数据文件夹（设置里换过文件夹、或用 --home 打开）：不显示、不去动它的网页
    case otherHome(String)

    public var key: String {
        switch self {
        case .kernelUnavailable: return "kernel_unavailable"
        case .notInitialized: return "not_initialized"
        case .configError: return "config_error"
        case .stopped: return "stopped"
        case .starting: return "starting"
        case .stopping: return "stopping"
        case .running: return "running"
        case .stale: return "stale"
        case .crashing: return "crashing"
        case .external: return "external"
        case .portConflict: return "port_conflict"
        case .otherHome: return "other_home"
        }
    }

    /// 每种状态各一个（测试用：文案表、key 不重复）
    public static var allExamples: [ServiceState] {
        [.kernelUnavailable(""), .notInitialized, .configError(""), .stopped, .starting, .stopping, .running, .stale,
         .crashing(exitCode: nil), .external, .portConflict(port: 8765, serviceLoaded: false), .otherHome("")]
    }

    /// 状态标签（中文原文，显示时过 L）。
    public var title: String {
        switch self {
        case .kernelUnavailable: return "内核不可用"
        case .notInitialized: return "未初始化"
        case .configError: return "配置有错"
        case .stopped: return "已停止"
        case .starting: return "启动中"
        case .stopping: return "正在停止"
        case .running: return "运行中"
        case .stale: return "心跳过期"
        case .crashing: return "反复崩溃"
        case .external: return "在别处运行"
        case .portConflict: return "端口被占用"
        case .otherHome: return "在别的数据文件夹运行"
        }
    }

    public enum Tone: String, Sendable { case green, yellow, red, gray }

    public var tone: Tone {
        switch self {
        case .running, .external: return .green
        case .starting, .stopping, .stale, .portConflict, .otherHome: return .yellow
        case .kernelUnavailable, .configError, .crashing: return .red
        case .notInitialized, .stopped: return .gray
        }
    }

    /// 网页能看（窗口里放 WKWebView）
    public var showsWeb: Bool {
        switch self {
        case .running, .stale, .external: return true
        default: return false
        }
    }

    /// 这个 app 的服务已加载（可以停止 / 重启）
    public var serviceActive: Bool {
        switch self {
        case .running, .starting, .stopping, .stale, .crashing, .otherHome: return true
        case .portConflict(_, let loaded): return loaded
        default: return false
        }
    }

    /// 已停止、反复崩溃时可以点“启动”
    public var canStart: Bool {
        switch self {
        case .stopped, .crashing: return true
        default: return false
        }
    }
}

/// 归纳服务状态用的观测值（都由外壳采集，这里只做判断）。
public struct ServiceObservation: Sendable {
    public var appInfo: AppInfo?
    public var appInfoError: String?
    /// launchctl print 成功（服务已加载）时的解析结果；nil = 没加载
    public var launchd: LaunchdServiceInfo?
    /// /api/status 的回答；nil = 连不上（或网页没开）
    public var web: WebStatus?
    /// 服务进程（或外壳发出“启动”）以来过了多少秒；不知道时 nil
    public var secondsSinceStart: TimeInterval?

    public init(appInfo: AppInfo?, appInfoError: String? = nil, launchd: LaunchdServiceInfo?, web: WebStatus?,
                secondsSinceStart: TimeInterval? = nil) {
        self.appInfo = appInfo
        self.appInfoError = appInfoError
        self.launchd = launchd
        self.web = web
        self.secondsSinceStart = secondsSinceStart
    }
}

public enum ServiceStatus {
    /// 启动后最多等网页这么久，还没响应就不再算“启动中”
    public static let startupGrace: TimeInterval = 90

    /// 先看服务在不在跑，再看配置：服务在跑时 appinfo 读配置失败（手改 assets.yaml 存盘时少了个冒号）不算“配置有错”——
    /// tsen run 照旧用读进来的旧配置在盯，主窗口照常显示网页，只加一条提示（AppModel.configWarning）。
    /// 服务没在跑时才显示整页的“配置有错 / 未初始化”。
    public static func summarize(_ o: ServiceObservation) -> ServiceState {
        guard let info = o.appInfo else {
            return .kernelUnavailable(o.appInfoError ?? L("appinfo 没有结果"))
        }
        let port = info.web.port
        // 端口上回答的网页不是这个数据文件夹的（别的数据文件夹的 tsen run、单独运行的 tsen web）：不嵌进窗口
        let foreignWeb = o.web.map { !webBelongs($0, info: info, launchd: o.launchd) } ?? false

        if let ld = o.launchd {
            // 这个 label 的服务指向别的数据文件夹：它的状态、网页都不是这里的
            if let h = ld.home, let mine = info.home, !DataHome.sameDirectory(h, mine) { return .otherHome(h) }
            if ld.isStopping { return .stopping }
            if ld.isRunning {
                if foreignWeb { return .portConflict(port: port, serviceLoaded: true) }
                if let web = o.web { return web.running ? .running : .stale }
                if !info.web.enabled {
                    // 网页关了：只能看 run.lock 有没有被持着
                    return info.running ? .running : .starting
                }
                // 崩溃后被 KeepAlive 重新拉起、网页还没起来：让用户看到在反复崩溃，而不是一直“启动中”
                if ld.lastExitFailed { return .crashing(exitCode: ld.lastExitCode) }
                if let s = o.secondsSinceStart, s > startupGrace { return .stale }
                return .starting
            }
            // 加载了但没在跑：拿不到锁退出（别处在跑）、崩溃后等 ThrottleInterval、或正常退出
            if info.running { return foreignWeb ? .portConflict(port: port, serviceLoaded: true) : .external }
            if let err = info.configError { return .configError(err) }
            if !info.initialized { return .notInitialized }
            if ld.lastExitFailed { return .crashing(exitCode: ld.lastExitCode) }
            if foreignWeb { return .portConflict(port: port, serviceLoaded: true) }
            if ld.state == "spawn scheduled" || ld.lastExitCode == nil { return .starting }
            return .stopped
        }
        // 没加载：别的 tsen run（源码目录里手工启动的、指向同一 HOME）
        if info.running { return foreignWeb ? .portConflict(port: port, serviceLoaded: false) : .external }
        if let err = info.configError { return .configError(err) }
        if !info.initialized { return .notInitialized }
        if foreignWeb { return .portConflict(port: port, serviceLoaded: false) }
        // 端口上是这个数据文件夹单独运行的 tsen web（没有 tsen run）：盯盘没在跑，可以启动
        return .stopped
    }

    /// 端口上回答的网页是不是这个数据文件夹的。内核报了 home 就按文件身份比；旧内核没报时，服务在跑就比 pid
    /// （caffeinate 带命令运行时 launchd 记下的就是 python，随 tsen run 运行的网页 pid 也是它）；都比不了时当作自己的。
    public static func webBelongs(_ web: WebStatus, info: AppInfo, launchd: LaunchdServiceInfo?) -> Bool {
        if let h = web.home, let mine = info.home { return DataHome.sameDirectory(h, mine) }
        if let p = web.serverPid, let ld = launchd, ld.isRunning, let lp = ld.pid { return p == lp }
        return true
    }

    /// 网页是这个 app 的服务进程自己的（不是同一数据文件夹里单独运行的 tsen web）
    public static func webIsService(_ web: WebStatus, launchd: LaunchdServiceInfo?) -> Bool {
        guard let p = web.serverPid, let ld = launchd, ld.isRunning, let lp = ld.pid else { return false }
        return p == lp
    }
}

/// 后台服务是不是还在跑更新之前的旧版本：用户退出界面（盯盘照常）、把新版 app 拖进“应用程序”替换旧版，后台的 python 还是旧的
/// （手上是已删除的旧文件，之后按需 import 的模块却从新包里读）。外壳发现后提示重启盯盘。
public enum ServiceFreshness {
    /// serviceExecutable / appExecutable：服务进程启动时和 app 包里现在的 python 可执行文件的身份（"st_dev:st_ino"）；
    /// serviceVersion / appVersion：服务进程报的内核版本和 app 包里的内核版本（appinfo）。只在网页确实是这个 app 的服务进程时比。
    public static func isOutdated(serviceExecutable: String?, appExecutable: String?, serviceVersion: String?, appVersion: String?)
        -> Bool {
        if let s = serviceVersion, let a = appVersion, s != a { return true }
        if let s = serviceExecutable, let a = appExecutable, s != a { return true }
        return false
    }

    /// 文件的身份 "st_dev:st_ino"（跟随符号链接；和 web/factory.py 的 executable_id 同一个写法）。取不到时 nil。
    public static func fileIdentity(_ path: String) -> String? {
        let resolved = URL(fileURLWithPath: path).resolvingSymlinksInPath().path
        guard let attrs = try? FileManager.default.attributesOfItem(atPath: resolved),
              let dev = (attrs[.systemNumber] as? NSNumber)?.int64Value,
              let ino = (attrs[.systemFileNumber] as? NSNumber)?.uint64Value else { return nil }
        return "\(dev):\(ino)"
    }
}

public enum RelativeTime {
    /// “12 秒前” / “3 分钟前” / “2 小时前”（中文原文，英文由 L 换）
    public static func describe(seconds: TimeInterval) -> String {
        let s = max(0, Int(seconds.rounded()))
        if s < 60 { return L("{0} 秒前", String(s)) }
        if s < 3600 { return L("{0} 分钟前", String(s / 60)) }
        if s < 86400 { return L("{0} 小时前", String(s / 3600)) }
        return L("{0} 天前", String(s / 86400))
    }
}

/// 正在运行的服务实际监听的网页端口。设置页改了“网页端口”（web.port 要重启才生效）之后，appinfo 读到的是磁盘上的新端口，
/// 服务却还在旧端口上：外壳要是跟着新端口探测、加载，状态变成“没响应”，窗口打不开网页（2026-12-13 复查）。
/// 记下“这个服务进程（launchd 的 pid）是在哪个端口上回答的”，同一个进程还在跑时就沿用这个端口；进程换了（重启过）再用配置里的。
public struct ServicePortMemory: Equatable, Sendable {
    public private(set) var pid: Int?
    public private(set) var port: Int?

    public init() {}

    /// 这一轮该去哪个端口探测网页：服务还是记下端口时的那个进程就用记下的端口，否则用配置里的
    public func port(configured: Int, launchd: LaunchdServiceInfo?) -> Int {
        guard let p = pid, let port, let ld = launchd, ld.isRunning, let lp = ld.pid, lp == p else { return configured }
        return port
    }

    /// 端口上回答的网页确实是这个服务进程（webIsService）时记下；服务没在跑时清掉
    public mutating func record(port: Int, web: WebStatus?, launchd: LaunchdServiceInfo?) {
        guard let ld = launchd, ld.isRunning else {
            pid = nil
            self.port = nil
            return
        }
        guard let web, ServiceStatus.webIsService(web, launchd: ld), let lp = ld.pid else { return }
        pid = lp
        self.port = port
    }
}
