import Foundation
import TickerSentinelCore

/// 后台盯盘服务（LaunchAgent）的控制：写 plist、launchctl bootstrap / bootout / kickstart / print（§4.1）。
/// 不是外壳的子进程：关掉窗口、退出 app，盯盘照常。
struct ServiceManager: Sendable {
    let env: ShellEnvironment
    let home: String
    let preventSleep: Bool
    /// 这次的数据文件夹是命令行 --home 临时指定的（只管这一次，§4.2）：不许动正式 label 的服务
    var homeOverridden = false

    static let launchctl = "/bin/launchctl"

    enum ServiceError: Error, CustomStringConvertible {
        case notReady(String)
        case launchctl(String)
        case io(String)

        var description: String {
            switch self {
            case .notReady(let s), .launchctl(let s), .io(let s): return s
            }
        }
    }

    var kernel: Kernel { Kernel(env: env, home: home) }

    func spec() throws -> LaunchAgentSpec {
        let python = try kernel.pythonPath()
        var extra: [String: String] = [:]
        // 开发 / 测试模式：launchd 拉起的进程拿不到外壳的环境，PYTHONPATH 要写进 plist
        if env.python?.isDevelopment == true, let pp = env.python?.pythonPath { extra["PYTHONPATH"] = pp }
        return LaunchAgentSpec(label: env.label, python: python, home: home, preventSleep: preventSleep, extraEnvironment: extra)
    }

    // MARK: - 查询

    /// launchctl print：nil = 没加载
    func printInfo() async -> LaunchdServiceInfo? {
        let r = await ProcessRunner.run(Self.launchctl, ["print", env.serviceTarget], timeout: 10)
        guard r.ok else { return nil }
        return LaunchdServiceInfo.parse(r.out)
    }

    /// GET /api/status（超时 3 秒）；连不上 nil
    static func webStatus(host: String, port: Int) async -> WebStatus? {
        var req = URLRequest(url: WebEndpoint.statusURL(host: host, port: port), cachePolicy: .reloadIgnoringLocalCacheData,
                             timeoutInterval: 3)
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        do {
            let (data, resp) = try await statusSession.data(for: req)
            guard let http = resp as? HTTPURLResponse, http.statusCode == 200 else { return nil }
            return WebStatus.decode(data)
        } catch {
            return nil
        }
    }

    private static let statusSession: URLSession = {
        let c = URLSessionConfiguration.ephemeral
        c.timeoutIntervalForRequest = 3
        c.timeoutIntervalForResource = 3
        c.connectionProxyDictionary = [:]  // 本机地址不走代理
        c.waitsForConnectivity = false
        return URLSession(configuration: c)
    }()

    /// 采集一次观测值并归纳状态。appInfo 传进来时不再调内核（外壳控制刷新频率）。
    /// 服务进程跑了多久：有 pid 时按进程的启动时刻算，否则用 fallbackStart（外壳最近一次发出启动 / 重启的时刻）。
    /// fallbackWeb：这个数据文件夹上一次读通配置时的网页设置。配置读不通时 appinfo 只能给默认端口，在跑的服务用的还是原来的端口。
    /// portMemory：正在运行的服务实际监听的端口（设置页改了网页端口、还没重启时，appinfo 给的是磁盘上的新端口）。
    func observe(appInfo cached: AppInfo? = nil, fallbackStart: Date? = nil, fallbackWeb: AppInfo.Web? = nil,
                 portMemory: ServicePortMemory = ServicePortMemory()) async
        -> (ServiceState, ServiceObservation) {
        async let ld = printInfo()
        var info = cached
        var infoError: String?
        if info == nil {
            do { info = try await kernel.appInfo().0 } catch { infoError = String(describing: error) }
        }
        if var i = info, i.configError != nil, let fw = fallbackWeb {
            i.web = fw
            info = i
        }
        let launchd = await ld
        if var i = info {
            let p = portMemory.port(configured: i.web.port, launchd: launchd)
            if p != i.web.port {
                i.web.port = p
                info = i
            }
        }
        var web: WebStatus?
        // 配置读不通时照样问网页：服务可能还按读进来的旧配置在跑（ServiceStatus.summarize 以运行状态为准）
        if let i = info, i.initialized || i.configError != nil, i.web.enabled {
            web = await Self.webStatus(host: i.web.host, port: i.web.port)
        }
        var started = launchd?.pid.flatMap { Self.processStartDate(pid: Int32($0)) }
        if let f = fallbackStart, started == nil || f > started! { started = f }
        let obs = ServiceObservation(appInfo: info, appInfoError: infoError, launchd: launchd, web: web,
                                     secondsSinceStart: started.map { Date().timeIntervalSince($0) })
        return (ServiceStatus.summarize(obs), obs)
    }

    /// 后台服务还在跑更新之前的旧版本：端口上的网页确实是这个服务进程时，比它的 python 可执行文件和内核版本与 app 包里现在的是否一致
    func isServiceOutdated(_ obs: ServiceObservation) -> Bool {
        guard let web = obs.web, ServiceStatus.webIsService(web, launchd: obs.launchd) else { return false }
        return ServiceFreshness.isOutdated(serviceExecutable: web.executable,
                                           appExecutable: env.python.flatMap { ServiceFreshness.fileIdentity($0.path) },
                                           serviceVersion: web.version, appVersion: obs.appInfo?.version)
    }

    /// 进程的启动时刻（sysctl，不起子进程）
    static func processStartDate(pid: Int32) -> Date? {
        guard pid > 0 else { return nil }
        var info = kinfo_proc()
        var size = MemoryLayout<kinfo_proc>.stride
        var mib: [Int32] = [CTL_KERN, KERN_PROC, KERN_PROC_PID, pid]
        guard sysctl(&mib, u_int(mib.count), &info, &size, nil, 0) == 0, size > 0 else { return nil }
        let tv = info.kp_proc.p_un.__p_starttime
        guard tv.tv_sec > 0 else { return nil }
        return Date(timeIntervalSince1970: Double(tv.tv_sec) + Double(tv.tv_usec) / 1e6)
    }

    // MARK: - 控制

    /// 写 plist → bootstrap（已加载就先 bootout）。返回给用户看的一行说明。
    @discardableResult
    func start() async throws -> String {
        try requireInstalled()
        try requireOwnLabel()
        try await requireSameHome()
        let (info, _) = try await kernel.appInfo()
        if let err = info.configError { throw ServiceError.notReady(L("配置有错：{0}", err)) }
        if !info.initialized { throw ServiceError.notReady(L("数据文件夹还没初始化")) }
        if info.running, await printInfo() == nil {
            throw ServiceError.notReady(L("这个数据文件夹已经有别的 tsen run 在运行（不是这个 app 启动的），先停掉它"))
        }
        let spec = try spec()
        try writePlist(spec)
        if await printInfo() != nil {
            _ = await bootout()
            guard await waitUntilUnloaded() else {
                throw ServiceError.launchctl(L("旧的盯盘进程还没退出，稍后再试"))
            }
        }
        var r = await ProcessRunner.run(Self.launchctl, ["bootstrap", env.domain, env.plistURL.path], timeout: 30)
        if !r.ok {
            // bootout 刚结束时 launchd 可能还没清理完（Input/output error）：稍等再试一次
            try? await Task.sleep(nanoseconds: 1_500_000_000)
            if await printInfo() == nil {
                r = await ProcessRunner.run(Self.launchctl, ["bootstrap", env.domain, env.plistURL.path], timeout: 30)
            } else {
                r.status = 0
            }
        }
        guard r.ok || r.status == 0 else {
            throw ServiceError.launchctl(L("launchctl bootstrap 失败：{0}", r.summary))
        }
        return L("已启动盯盘（{0}）", env.label)
    }

    /// bootout 并删 plist（停了就不再开机自动起）。
    @discardableResult
    func stop() async throws -> String {
        try requireOwnLabel()
        var message = L("盯盘没在运行")
        if await printInfo() != nil {
            let r = await bootout()
            // bootout 只是发出 SIGTERM 就返回；内核收尾（最多 ExitTimeOut 秒）完、launchd 卸掉服务才算停了
            guard await waitUntilUnloaded() else {
                throw ServiceError.launchctl(r.ok ? L("盯盘进程过了 {0} 秒还没退出", String(LaunchAgentSpec.exitTimeOut + 15))
                                             : L("launchctl bootout 失败：{0}", r.summary))
            }
            message = L("已停止盯盘")
        }
        let fm = FileManager.default
        if fm.fileExists(atPath: env.plistURL.path) {
            do { try fm.removeItem(at: env.plistURL) } catch {
                throw ServiceError.io(L("删不掉 {0}：{1}", env.plistURL.path, error.localizedDescription))
            }
        }
        return message
    }

    /// 没加载 → 启动；plist 和现在要写的不一样（app 挪了位置、改了选项）→ 重写并重新加载；否则 kickstart -k。
    @discardableResult
    func restart() async throws -> String {
        try requireInstalled()
        try requireOwnLabel()
        try await requireSameHome()
        guard await printInfo() != nil else { return try await start() }
        // 服务在跑时配置读不通只是提示（照旧用旧配置在盯）；这时重启会让它带着坏配置起不来
        let (info, _) = try await kernel.appInfo()
        if let err = info.configError { throw ServiceError.notReady(L("配置有错，改好之前重启会失败：{0}", err)) }
        let spec = try spec()
        if let data = try? Data(contentsOf: env.plistURL), spec.matches(plistData: data) {
            let r = await ProcessRunner.run(Self.launchctl, ["kickstart", "-k", env.serviceTarget], timeout: 120)
            guard r.ok else { throw ServiceError.launchctl(L("launchctl kickstart 失败：{0}", r.summary)) }
            return L("已重启盯盘")
        }
        _ = try await start()
        return L("已按现在的设置重写服务并重启盯盘")
    }

    /// 路径随机化 / DMG / 只读卷上运行时不写 LaunchAgent（写进去的 python 路径下次就失效了）；停止照常可以
    func requireInstalled() throws {
        if let why = env.installLocation.refusal { throw ServiceError.notReady(why) }
    }

    /// --home 只管这一次：用正式 label 时启动 / 重启会把常驻的 LaunchAgent 改成指向这个临时数据文件夹（RunAtLoad，以后每次登录都跑它），
    /// 停止会停掉设置里那个数据文件夹的正式服务。测试要同时用 TSEN_LAUNCHD_LABEL 换一个 label。
    func requireOwnLabel() throws {
        if let why = LaunchAgent.overrideRefusal(homeOverridden: homeOverridden, label: env.label) { throw ServiceError.notReady(why) }
    }

    /// 已加载的服务指向别的数据文件夹（设置里换过、或用 --home 打开）：不去改写它，让用户先在那边停掉
    func requireSameHome() async throws {
        guard let ld = await printInfo(), let other = ld.home, !DataHome.sameDirectory(other, home) else { return }
        throw ServiceError.notReady(L("盯盘服务正在用另一个数据文件夹运行：{0}。先停止它，再用这个数据文件夹启动。", other))
    }

    /// 等 launchd 卸掉服务（launchctl print 找不到它）。超过 ExitTimeOut 再加一点余量还在就返回 false。
    func waitUntilUnloaded(timeout: TimeInterval = TimeInterval(LaunchAgentSpec.exitTimeOut + 15)) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if await printInfo() == nil { return true }
            try? await Task.sleep(nanoseconds: 500_000_000)
        }
        return await printInfo() == nil
    }

    private func bootout() async -> ProcessResult {
        // 内核收尾最多 ExitTimeOut（90 秒），launchctl 会等它
        await ProcessRunner.run(Self.launchctl, ["bootout", env.serviceTarget], timeout: TimeInterval(LaunchAgentSpec.exitTimeOut + 30))
    }

    func writePlist(_ spec: LaunchAgentSpec) throws {
        let fm = FileManager.default
        do {
            try fm.createDirectory(at: env.plistURL.deletingLastPathComponent(), withIntermediateDirectories: true)
            // launchd 不会替我们建日志目录
            try fm.createDirectory(atPath: spec.logsDir, withIntermediateDirectories: true)
            try spec.xmlData().write(to: env.plistURL, options: .atomic)
        } catch {
            throw ServiceError.io(L("写不了 {0}：{1}", env.plistURL.path, error.localizedDescription))
        }
    }
}
