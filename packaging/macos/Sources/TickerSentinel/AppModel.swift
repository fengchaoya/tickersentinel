import AppKit
import Combine
import Foundation
import TickerSentinelCore

extension Notification.Name {
    /// 外壳的语言变了：各窗口的网页改 cookie tsen_lang 并刷新
    static let tsenLanguageChanged = Notification.Name("tsenLanguageChanged")
}

/// 外壳的状态与操作（界面都读这里）。
@MainActor
final class AppModel: ObservableObject {
    let env: ShellEnvironment
    /// 命令行 --home：本次运行用这个数据目录，不写进设置
    let homeOverride: String?

    @Published private(set) var home: String
    @Published private(set) var state: ServiceState = .stopped
    @Published private(set) var appInfo: AppInfo?
    @Published private(set) var observation: ServiceObservation?
    @Published private(set) var lastRefresh: Date?
    /// 正在做的操作（按钮置灰、显示转圈）
    @Published private(set) var busy: String?
    @Published private(set) var language: AppLanguage
    @Published var languagePreference: LanguagePreference {
        didSet {
            Preferences.language = languagePreference
            applyLanguage(languagePreference.resolve(preferredLanguages: Preferences.systemPreferredLanguages))
        }
    }
    @Published var preventSleep: Bool {
        didSet { Preferences.preventSleep = preventSleep }
    }
    @Published private(set) var loginItemEnabled = LoginItem.isEnabled
    /// 首次设置向导里最近一次 init / migrate 的输出
    @Published private(set) var setupLog: String = ""
    /// 后台服务还在跑更新 app 之前的旧版本（ServiceFreshness）：提示重启盯盘
    @Published private(set) var serviceOutdated = false

    private var visibleWindows = 0
    private var lastAppInfoAt: Date?
    private var lastServiceAction: Date?
    /// 正在进行的那一轮刷新（refresh 排队用）
    private var refreshTask: Task<Void, Never>?
    /// 这个数据文件夹上一次读通配置时的网页设置：配置读不通时 appinfo 只给默认端口，在跑的服务用的还是原来的
    private var lastGoodWeb: (home: String, web: AppInfo.Web)?
    /// 正在运行的服务实际监听的网页端口（设置页改了网页端口、还没重启时沿用旧端口；服务换了进程才用新的）
    private var servicePort = ServicePortMemory()
    private var pollTask: Task<Void, Never>?
    private var wakeRequested = false
    private var menuObserver: NSObjectProtocol?

    // MARK: 主窗口显示什么（WindowRoute）与设置模式网页

    /// 主窗口的内容：正式网页 / 设置模式网页 / 原生页（WindowRoute.decide，每次刷新状态、点了“盯盘设置…”“修复…”后重算）
    @Published private(set) var route: WindowRoute = .native(.stopped)
    /// 用户要看盯盘设置（菜单、设置窗口、占位页的“盯盘设置…”；或已经在设置模式网页里、服务停着，外壳替他留在设置页）
    @Published private(set) var wantsSettings = false
    /// 服务在跑、磁盘配置读不通（configWarning），用户点了“修复…”：临时装设置模式网页的 /setup/repair
    @Published private(set) var wantsRepair = false
    /// 一次性的起始页（导入成功后 /setup#finish：“检查并启动”）
    private var pendingSetupPath: String?
    /// 设置模式网页的地址（http://127.0.0.1:<随机端口>/；进程起好之后才有）
    @Published private(set) var setupBaseURL: URL?
    /// 设置模式网页起不来 / 意外退出：窗口显示“设置页打不开”
    @Published private(set) var setupError: String?
    /// 用户明确要求跳到某一页（“盯盘设置…”）时加一：窗口即使已经装着同一个网页也重新导航
    @Published private(set) var navigationSerial = 0
    /// “刷新”（⌘R、左下角菜单）加一：窗口重新加载网页
    @Published private(set) var reloadSerial = 0
    let setupServer = SetupServerController()
    /// 网页（向导最后一步、修复页）通过 JS 桥要求启动盯盘：到这个时间之前，刷新看到的“已停止”不让窗口离开设置模式网页、
    /// 也不把 wantsSettings 置上（WindowRoute.stick 的 keepCurrent）。动作进行中是 distantFuture，成功后再留一会儿等状态跟上，失败时清掉
    private var webStartUntil: Date?
    /// 网页通过 JS 桥要求重启：重启的过渡状态里窗口继续装着正式网页（WindowRoute.decide 的 holdServiceWeb）
    private var webRestartHold = ServiceWebHold()
    private var setupStartTask: Task<Void, Never>?
    private var setupTaskSerial = 0

    init(options: LaunchOptions) {
        env = ShellEnvironment.current()
        homeOverride = options.home
        home = Preferences.dataHome(override: options.home, userHome: env.userHome)
        preventSleep = Preferences.preventSleep
        let pref = Preferences.language
        languagePreference = pref
        language = pref.resolve(preferredLanguages: Preferences.systemPreferredLanguages)
        Localization.language = language
        Preferences.applySystemMenuLanguage(pref)
        // 装过命令行工具的：按 app 现在的位置重写（临时的 --home、开发用的 python 不写进去）
        if homeOverride == nil, env.python?.isDevelopment != true {
            CLIInstaller.refreshIfInstalled(env, home: home)
        }
        // 菜单栏的菜单（以及任何菜单）打开时立刻刷新一次状态
        menuObserver = NotificationCenter.default.addObserver(forName: NSMenu.didBeginTrackingNotification, object: nil,
                                                              queue: .main) { [weak self] _ in
            MainActor.assumeIsolated { self?.wake() }
        }
        setupServer.onUnexpectedExit = { [weak self] why in self?.setupServerExited(why) }
        startPolling()
    }

    // MARK: - 派生值

    var manager: ServiceManager {
        ServiceManager(env: env, home: home, preventSleep: preventSleep, homeOverridden: homeOverride != nil)
    }
    var kernel: Kernel { Kernel(env: env, home: home) }

    var port: Int { appInfo?.web.port ?? 8765 }
    var webBaseURL: URL { WebEndpoint.baseURL(host: appInfo?.web.host ?? "127.0.0.1", port: port) }

    var configDirectory: String {
        if let s = appInfo?.settingsPath { return (s as NSString).deletingLastPathComponent }
        return (home as NSString).appendingPathComponent("config")
    }

    var logsDirectory: String { appInfo?.logsDir ?? (home as NSString).appendingPathComponent("logs") }
    var logFile: String { appInfo?.logFile ?? (logsDirectory as NSString).appendingPathComponent("tsen.log") }
    var launchdLog: String { (logsDirectory as NSString).appendingPathComponent("launchd.log") }

    var kernelVersion: String? { appInfo?.version }

    /// 外壳版本和内核版本对不上（没打包的 "dev" 不比）
    var versionMismatch: Bool {
        guard env.shellVersion != "dev", let k = kernelVersion, let a = AppVersion(env.shellVersion), let b = AppVersion(k) else {
            return false
        }
        return a != b
    }

    /// 服务在跑、但 appinfo 读配置失败（手改配置存盘时写错了）：主窗口照常显示网页，顶部加一条提示。
    /// 服务没在跑时整页显示“配置有错”（state = .configError），这里不再重复。
    /// 只在窗口显示正式网页的状态（running / stale / external）给：启动中、停止中、崩溃中、端口冲突时“盯盘照旧在跑”不成立，
    /// “修复…”也没有落点（启动中 / 崩溃中配置坏了时 decide 直接给修复页）。
    var configWarning: String? {
        guard let err = appInfo?.configError, state.showsWeb else { return nil }
        return err
    }

    var heartbeatText: String? {
        guard let at = observation?.web?.heartbeatAt else { return nil }
        return RelativeTime.describe(seconds: Date().timeIntervalSince(at))
    }

    /// 不在装好的位置（路径随机化 / DMG / 只读卷）：主窗口和菜单只提示先拖到“应用程序”，不许启动服务、装命令行工具
    var installProblem: InstallLocation? { env.installLocation.isInstalled ? nil : env.installLocation }

    /// 在 Finder 里显示这个 app（路径随机化时显示原来那份），方便拖进“应用程序”
    func revealApp() {
        Opener.revealInFinder(InstallProbe.revealTarget().path)
    }

    func openApplicationsFolder() {
        NSWorkspace.shared.open(URL(fileURLWithPath: "/Applications", isDirectory: true))
    }

    var canChangeHome: Bool { homeOverride == nil && !state.serviceActive && busy == nil }

    // MARK: - 轮询

    func windowAppeared() {
        visibleWindows += 1
        wake()
    }

    func windowDisappeared() {
        visibleWindows = max(0, visibleWindows - 1)
    }

    /// 菜单栏菜单打开、app 被激活时：立刻刷新一次
    func wake() {
        wakeRequested = true
    }

    private var pollInterval: TimeInterval {
        // 窗口或菜单开着时 5 秒，否则 30 秒；启动中、刚操作过时也快一点
        if visibleWindows > 0 || NSApp?.isActive == true || state == .starting { return 5 }
        return 30
    }

    private func startPolling() {
        pollTask = Task { [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                await self.refresh()
                // 每半秒看一眼：到时间了，或者有人要求立刻刷新（打开窗口、菜单）
                var waited: TimeInterval = 0
                while !Task.isCancelled {
                    try? await Task.sleep(nanoseconds: 500_000_000)
                    waited += 0.5
                    if self.wakeRequested || waited >= self.pollInterval { break }
                }
                self.wakeRequested = false
            }
        }
    }

    /// 刷新状态。appinfo（起一个 python）在没运行、超过 30 秒、或 force 时才重新调。
    /// 已有一轮在跑时排队：等它跑完再跑自己这一轮，不直接返回——那一轮可能在刚做完的操作（启动、换数据文件夹……）之前就采集完了，
    /// 直接返回的话操作之后显示的仍是操作之前的状态（菜单里“启动”又能点，再点一次会把刚起来的服务无谓地重启一遍）。
    func refresh(force: Bool = false) async {
        while let running = refreshTask { await running.value }
        let task = Task {
            await self.collect(force: force)
            self.refreshTask = nil  // 在任务里清掉：排队的调用醒来时已经看不到它
        }
        refreshTask = task
        await task.value
    }

    private func collect(force: Bool) async {
        // 修复页开着时每轮都读配置：修好了（configWarning 消失）就回到正式网页
        let needInfo = force || appInfo == nil || state != .running || wantsRepair
            || (lastAppInfoAt.map { Date().timeIntervalSince($0) > 30 } ?? true)
        let manager = self.manager
        let home = self.home
        let cached = needInfo ? nil : appInfo
        let fallback = lastServiceAction
        let fallbackWeb = lastGoodWeb.flatMap { $0.home == home ? $0.web : nil }
        let (newState, obs) = await manager.observe(appInfo: cached, fallbackStart: fallback, fallbackWeb: fallbackWeb,
                                                    portMemory: servicePort)
        guard home == self.home else { return }  // 采集期间换了数据文件夹：这一轮作废（换文件夹时会再刷新一次）
        if let info = obs.appInfo { servicePort.record(port: info.web.port, web: obs.web, launchd: obs.launchd) }
        if needInfo { lastAppInfoAt = Date() }
        if let info = obs.appInfo {
            appInfo = info
            if info.configError == nil, info.initialized { lastGoodWeb = (home, info.web) }
        } else if needInfo {
            appInfo = nil
        }
        observation = obs
        if newState != state { state = newState }
        let outdated = manager.isServiceOutdated(obs)
        if outdated != serviceOutdated { serviceOutdated = outdated }
        lastRefresh = Date()
        loginItemEnabled = LoginItem.isEnabled
        webRestartHold.update(state: state, webPid: obs.web?.serverPid, now: Date())
        updateRoute(sticky: true)
    }

    // MARK: - 窗口路由与设置模式网页

    /// 重算 route，并让设置模式进程跟上：route 是 setupWeb 时起（已在跑就复用），不是时停。
    /// sticky：刷新状态引起的变化里，从设置模式网页落到“已停止”原生页（向导点了完成 / 跳过、端口冲突改好了端口、配置修好了）时
    /// 留在设置模式网页（当作 wantsSettings）；用户自己的操作（点“启动盯盘”）不粘。
    func updateRoute(sticky: Bool = false) {
        if wantsRepair, configWarning == nil { wantsRepair = false }
        func compute() -> WindowRoute {
            WindowRoute.decide(state: state, setup: appInfo?.setup ?? .done, wantsSettings: wantsSettings, wantsRepair: wantsRepair,
                               installProblem: installProblem != nil, pendingSetupPath: pendingSetupPath,
                               configBroken: appInfo?.configError != nil, holdServiceWeb: webRestartHold.isActive)
        }
        if let until = webStartUntil, until <= Date() { webStartUntil = nil }
        var next = compute()
        switch WindowRoute.stick(current: route, next: next, sticky: sticky, webStartPending: webStartUntil != nil) {
        case .none:
            break
        case .keepSettings:
            wantsSettings = true
            next = compute()
        case .keepCurrent:
            next = route
        }
        // 网页发起的启动已经让窗口离开设置模式网页（启动中 / 正式网页）：不再需要拦着
        if webStartUntil != nil, !next.isSetupWeb { webStartUntil = nil }
        if next != route {
            // 同一个设置模式网页里从端口冲突 / 盯盘设置变成“向导没走完”：跳进向导（其余 path 变化不跳）
            if let old = route.setupPagePath, let new = next.setupPagePath, WindowRoute.shouldNavigate(fromPath: old, toPath: new) {
                navigationSerial += 1
            }
            route = next
        }
        if next.isSetupWeb {
            if setupBaseURL == nil, setupError == nil { ensureSetupServer() }
        } else {
            stopSetupServer()
        }
    }

    private func ensureSetupServer() {
        guard setupStartTask == nil, installProblem == nil else { return }
        let home = self.home
        setupTaskSerial += 1
        let serial = setupTaskSerial
        setupStartTask = Task { [weak self] in
            guard let self else { return }
            let result = await self.setupServer.ensureRunning(home: home, env: self.env)
            guard serial == self.setupTaskSerial else { return }  // 中途停过（离开了设置页、换了数据文件夹）：这一次作废
            self.setupStartTask = nil
            guard home == self.home, self.route.isSetupWeb else {
                if !self.route.isSetupWeb { self.setupServer.stop() }
                return
            }
            switch result {
            case .success(let base):
                self.setupBaseURL = base
                self.setupError = nil
            case .failure(let f):
                self.setupBaseURL = nil
                self.setupError = f.message
            }
        }
    }

    private func stopSetupServer() {
        setupTaskSerial += 1
        setupStartTask = nil
        setupServer.stop()
        setupBaseURL = nil
        setupError = nil
    }

    private func setupServerExited(_ why: String) {
        setupBaseURL = nil
        if route.isSetupWeb { setupError = why }
    }

    /// “设置页打不开”页的“重试”
    func retrySetupServer() {
        setupError = nil
        setupServer.stop()
        updateRoute()
    }

    /// 菜单、设置窗口、占位页的“盯盘设置…”：服务在跑时装正式网页的 /settings，没在跑时起设置模式网页的 /settings
    func openMonitorSettings() {
        wantsSettings = true
        wantsRepair = false
        updateRoute()
        // 正式网页带 path 时 syncWeb 本来就强制导航，不再加 navigationSerial：同一拍里两个 onChange 先后触发，
        // 后一个读到的是 monitorSettingsShown 改回的 route（path = nil），会把刚发出的 /settings 换成首页。
        // 设置模式网页里 path 没变（已经在 /settings）或只是 path 变了时才要它强制跳
        if !route.isServiceWeb { navigationSerial += 1 }
    }

    /// configWarning 横幅的“修复…”：服务照跑，窗口临时装设置模式网页的配置修复页
    func openRepair() {
        guard configWarning != nil else { return }
        wantsRepair = true
        navigationSerial += 1
        updateRoute()
    }

    /// 窗口已经把正式网页导航到 /settings：清掉 wantsSettings（之后的刷新不再跳）。
    /// 放到下一轮主线程再改 route：syncWeb 是在 onChange 里调的，同一拍里别的 onChange（navigationSerial、port……）
    /// 再调 syncWeb 时要看到的仍是 /settings（ensureLoaded 按同一个目标去重），不能被这里改回首页
    func monitorSettingsShown() {
        guard wantsSettings, route.isServiceWeb else { return }
        Task { @MainActor [weak self] in
            guard let self, self.wantsSettings, self.route.isServiceWeb else { return }
            self.wantsSettings = false
            self.updateRoute()
        }
    }

    /// 窗口已经装上一次性的起始页（/setup#finish）：清掉它，之后服务停着也留在设置模式网页
    func setupPageShown(_ path: String) {
        guard let p = pendingSetupPath, p == path else { return }
        pendingSetupPath = nil
        wantsSettings = true
        updateRoute()
    }

    /// 在浏览器里打开现在窗口里装的那个网页（设置模式网页、或正式网页）
    var canOpenInBrowser: Bool {
        switch route {
        case .serviceWeb: return true
        case .setupWeb: return setupBaseURL != nil
        default: return state.showsWeb
        }
    }

    private func clearPageRequests() {
        wantsSettings = false
        wantsRepair = false
        pendingSetupPath = nil
    }


    func refreshNow() {
        Task { await refresh(force: true) }
    }

    /// 重新加载窗口里的网页，并刷新服务状态
    func reloadPage() {
        reloadSerial += 1
        refreshNow()
    }

    // 菜单栏图标的菜单、应用菜单“盯盘”、网页左下角的“⋯”共用
    var canStartService: Bool { busy == nil && !state.serviceActive && state.canStart && installProblem == nil }
    var canStopService: Bool { busy == nil && observation?.launchd != nil }
    var canRestartService: Bool { canStopService && installProblem == nil }

    /// 窗口顶上有原生提示条（NoticeBanners）
    var hasNotices: Bool {
        guard installProblem == nil else { return false }
        if case .portConflict = state, route.isSetupWeb { return true }
        return serviceOutdated || configWarning != nil
    }

    // MARK: - 服务控制

    private func perform(_ label: String, _ action: @escaping (ServiceManager) async throws -> String, quietSuccess: Bool = true)
        async -> Bool {
        guard busy == nil else { return false }
        busy = label
        // 用户在原生界面上操作服务：网页发起的启动 / 重启留下的“稳住窗口”不再算数
        webRestartHold.cancel()
        webStartUntil = nil
        defer { busy = nil }
        let manager = self.manager
        do {
            let message = try await action(manager)
            if !quietSuccess { Notice.show(message) }
            await refresh(force: true)
            return true
        } catch {
            await refresh(force: true)
            Notice.show(L("操作没有完成"), String(describing: error), style: .warning)
            return false
        }
    }

    func start() {
        clearPageRequests()
        updateRoute()
        Task {
            lastServiceAction = Date()
            _ = await perform(L("正在启动…"), { try await $0.start() })
        }
    }

    func stop() {
        Task { _ = await perform(L("正在停止…"), { try await $0.stop() }) }
    }

    func restart() {
        Task {
            lastServiceAction = Date()
            _ = await perform(L("正在重启…"), { try await $0.restart() })
        }
    }

    /// 网页（向导最后一步、修复页）通过 JS 桥要求启动盯盘：不弹窗，失败原因交回网页显示（reply(nil) = 成功）。
    /// 设置模式网页先留着（失败时网页还要显示原因）；启动成功后状态变成“启动中”，route 不再是 setupWeb，那时停掉它。
    /// 动作进行中、刷新状态之前，轮询看到的“已停止”不让粘住逻辑把 wantsSettings 置上（否则服务起来后落到 /settings 而不是总览）；
    /// 成功后才清掉 wantsSettings / 起始页（这期间被置上的一并清掉）。
    func startFromWeb(reply: @escaping @MainActor (String?) -> Void) async {
        await performFromWeb(L("正在启动…"), reply: reply,
                             begin: { $0.webStartUntil = .distantFuture },
                             finished: { model, ok in
                                 if ok {
                                     model.clearPageRequests()
                                     model.webStartUntil = Date().addingTimeInterval(20)
                                 } else {
                                     model.webStartUntil = nil
                                 }
                             },
                             action: { try await $0.start() })
    }

    /// 网页的“现在重启”（设置改了要重启才生效）：同上，不弹窗。重启的过渡状态里窗口继续装着正式网页（ServiceWebHold），
    /// 网页自己的遮罩等服务回来再提示“盯盘已重启”，不被换成原生的“正在启动…”页、也不回到总览
    func restartFromWeb(reply: @escaping @MainActor (String?) -> Void) async {
        let pid = observation?.web?.serverPid
        await performFromWeb(L("正在重启…"), reply: reply,
                             begin: { $0.webRestartHold.begin(pid: pid) },
                             finished: { model, ok in model.webRestartHold.finished(ok: ok, now: Date()) },
                             action: { try await $0.restart() })
    }

    /// busy 一直占到刷新完状态（和 perform 一样）：刷新之前 state 还是旧的，“启动”按钮能点，再点一次会把刚起来的服务无谓地重启一遍。
    /// 顺序：做动作 → 回复网页 → 刷新状态 → 放开 busy。
    private func performFromWeb(_ label: String, reply: @escaping @MainActor (String?) -> Void,
                                begin: (AppModel) -> Void, finished: (AppModel, Bool) -> Void,
                                action: @escaping (ServiceManager) async throws -> String) async {
        if let other = busy { reply(L("另一个操作正在进行：{0}", other)); return }
        if let why = installProblem?.refusal { reply(why); return }
        busy = label
        defer { busy = nil }
        lastServiceAction = Date()
        begin(self)
        var failure: String?
        do {
            _ = try await action(manager)
        } catch {
            failure = String(describing: error)
        }
        finished(self, failure == nil)
        reply(failure)
        await refresh(force: true)
    }

    /// 停止盯盘并退出
    func stopAndQuit() {
        Task {
            if state.serviceActive || observation?.launchd != nil {
                let ok = await perform(L("正在停止…"), { try await $0.stop() })
                if !ok { return }
            }
            NSApp.terminate(nil)
        }
    }

    // MARK: - 首次设置

    func initializeHome() {
        Task {
            guard busy == nil else { return }
            busy = L("正在初始化…")
            defer { busy = nil }
            do {
                let r = try await kernel.initialize()
                setupLog = (r.out + r.err).trimmingCharacters(in: .whitespacesAndNewlines)
                if r.ok {
                    // appinfo 的 setup 变成 pending：刷新后 route 自动进向导（设置模式网页的 /setup）
                    clearPageRequests()
                } else {
                    Notice.show(L("初始化失败"), r.summary, style: .warning)
                }
            } catch {
                Notice.show(L("初始化失败"), String(describing: error), style: .warning)
            }
            await refresh(force: true)
        }
    }

    func importFrom(_ dir: String) {
        Task {
            guard busy == nil else { return }
            busy = L("正在导入…")
            defer { busy = nil }
            do {
                let r = try await kernel.migrate(from: dir)
                setupLog = (r.out + r.err).trimmingCharacters(in: .whitespacesAndNewlines)
                if r.ok {
                    // 导入的配置是现成的（setup = done）：跳过向导前面几步，直接到“检查并启动”
                    clearPageRequests()
                    pendingSetupPath = WindowRoute.finishPath
                } else {
                    Notice.show(L("导入失败"), r.summary, style: .warning)
                }
            } catch {
                Notice.show(L("导入失败"), String(describing: error), style: .warning)
            }
            await refresh(force: true)
        }
    }

    func chooseImportFolder() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.message = L("选一个已有的 tickersentinel 文件夹（源码目录，或别的数据文件夹）")
        panel.prompt = L("导入")
        NSApp.activate(ignoringOtherApps: true)
        guard panel.runModal() == .OK, let url = panel.url else { return }
        importFrom(url.path)
    }

    // MARK: - 数据文件夹

    func chooseDataHome() {
        guard homeOverride == nil else { return }
        guard !state.serviceActive, observation?.launchd == nil else {
            Notice.show(L("先停止盯盘"), L("更换数据文件夹前要先停止盯盘。"))
            return
        }
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.canCreateDirectories = true
        panel.allowsMultipleSelection = false
        panel.directoryURL = URL(fileURLWithPath: (home as NSString).deletingLastPathComponent)
        panel.message = L("选一个文件夹存放配置、密钥和数据库（可以是空文件夹）")
        panel.prompt = L("使用这个文件夹")
        NSApp.activate(ignoringOtherApps: true)
        guard panel.runModal() == .OK, let url = panel.url else { return }
        if let place = DataHome.protectedLocation(url.path, userHome: env.userHome) {
            let keep = Notice.ask(
                L("不建议放在“{0}”里", L(place)),
                L("后台的盯盘服务读写“{0}”要另外授权；这个 app 是临时签名的，每次更新都要重新授权，授权之前盯盘一启动就会因为没有权限退出、反复崩溃。建议用默认的位置：{1}",
                  L(place), DataHome.defaultPath(userHome: env.userHome)),
                confirm: L("换一个位置"), cancel: L("仍要使用"), style: .warning)
            if keep { return chooseDataHome() }
        }
        setDataHome(url.path)
    }

    func resetDataHome() {
        guard homeOverride == nil, !state.serviceActive, observation?.launchd == nil else { return }
        setDataHome(nil)
    }

    private func setDataHome(_ path: String?) {
        let defaultPath = DataHome.defaultPath(userHome: env.userHome)
        Preferences.savedDataHome = (path == defaultPath) ? nil : path
        home = Preferences.dataHome(override: nil, userHome: env.userHome)
        appInfo = nil
        lastAppInfoAt = nil
        servicePort = ServicePortMemory()
        serviceOutdated = false
        setupLog = ""
        clearPageRequests()
        stopSetupServer()
        // 装过的命令行工具里写死了旧的数据文件夹：跟着换（条件和 init 里一样）
        if homeOverride == nil, env.python?.isDevelopment != true {
            CLIInstaller.refreshIfInstalled(env, home: home)
        }
        refreshNow()
    }

    // MARK: - 语言

    private func applyLanguage(_ lang: AppLanguage) {
        Preferences.applySystemMenuLanguage(languagePreference)
        guard lang != language else { return }
        Localization.language = lang  // 先改全局的，界面重画时 L() 已经是新语言
        language = lang
        NotificationCenter.default.post(name: .tsenLanguageChanged, object: lang)
    }

    /// 网页里点了“中 / EN”（cookie 变了）、或在欢迎页选了语言：整个外壳跟着变
    func adoptLanguage(_ lang: AppLanguage) {
        guard lang != language else { return }
        languagePreference = languagePreference.choosing(lang, preferredLanguages: Preferences.systemPreferredLanguages)
    }

    // MARK: - 其他操作

    func openInBrowser() {
        if case .setupWeb(let path) = route, let url = setupServer.url(path: path) {
            Opener.openExternal(url)
            return
        }
        Opener.openExternal(webBaseURL)
    }

    var setupServerLog: String { (logsDirectory as NSString).appendingPathComponent("setup-server.log") }
    func openSetupServerLog() { Opener.openLog(setupServerLog, fallbackDirectory: logsDirectory) }

    func openDataFolder() { Opener.reveal(home) }
    func openConfigFolder() { Opener.reveal(FileManager.default.fileExists(atPath: configDirectory) ? configDirectory : home) }
    func openLog() { Opener.openLog(logFile, fallbackDirectory: logsDirectory) }
    func openLaunchdLog() { Opener.openLog(launchdLog, fallbackDirectory: logsDirectory) }

    func installCLI() {
        do {
            switch try CLIInstaller.install(env, home: home) {
            case .written(let url), .unchanged(let url):
                var msg = L("已写好 {0}。在终端里运行 tsen --help 试试。", url.path)
                if !CLIWrapper.pathContains(url.deletingLastPathComponent(), path: env.inherited["PATH"]) {
                    msg += "\n\n" + L("如果终端提示找不到 tsen，把这一行加进 ~/.zshrc：export PATH=\"{0}:$PATH\"",
                                      url.deletingLastPathComponent().path)
                }
                if homeOverride != nil {
                    msg += "\n\n" + L("注意：这次是用 --home 打开的，脚本里写的是这个临时的数据文件夹。")
                }
                Notice.show(L("命令行工具已安装"), msg)
            case .foreign(let url):
                Notice.show(L("没有安装命令行工具"), L("{0} 已经存在，而且不是这个 app 写的，不覆盖。要换成 app 的版本，先把它挪走。", url.path),
                            style: .warning)
            }
        } catch {
            Notice.show(L("没有安装命令行工具"), String(describing: error), style: .warning)
        }
    }

    func checkForUpdates() {
        Task {
            let current = env.shellVersion == "dev" ? (kernelVersion ?? "dev") : env.shellVersion
            switch await Updater.check(currentVersion: current) {
            case .noRelease:
                Notice.show(L("还没有发布版本"), L("GitHub 上还没有正式发布。"))
            case .failed(let why):
                Notice.show(L("检查更新失败"), L("稍后再试。（{0}）", why))
            case .result(let r):
                switch r {
                case .available(let cur, let latest, let url):
                    if Notice.ask(L("有新版本 {0}", latest),
                                  L("现在是 {0}。更新步骤：先在菜单栏里点“停止盯盘并退出”；到 Releases 页面下载新的 DMG，用里面的 TickerSentinel 替换“应用程序”里的旧版；然后打开它、启动盯盘。数据文件夹不受影响。", cur),
                                  confirm: L("打开 Releases 页面")) {
                        Opener.openExternal(URL(string: url) ?? UpdateCheck.releasesPage)
                    }
                case .upToDate(let cur, _):
                    Notice.show(L("已是最新版本"), L("现在是 {0}。", cur))
                case .unknownCurrent(let latest, let url):
                    if Notice.ask(L("最新版本是 {0}", latest), L("认不出现在的版本号（开发版）。"), confirm: L("打开 Releases 页面")) {
                        Opener.openExternal(URL(string: url) ?? UpdateCheck.releasesPage)
                    }
                case .unparsableRelease(let tag):
                    Notice.show(L("检查更新失败"), L("认不出最新发布的版本号：{0}", tag))
                }
            }
        }
    }

    func setLoginItem(_ enabled: Bool) {
        if let err = LoginItem.set(enabled) {
            Notice.show(enabled ? L("没能开启“登录时打开”") : L("没能关闭“登录时打开”"),
                        L("{0}\n\n临时签名的 app 有时注册不了登录项；可以在“系统设置 → 通用 → 登录项”里手动添加 TickerSentinel。", err),
                        style: .warning)
        }
        loginItemEnabled = LoginItem.isEnabled
    }

    /// 主窗口：已有就拿到前面（最小化了先还原），没有就新开
    func showMainWindow(open: () -> Void) {
        NSApp.activate(ignoringOtherApps: true)
        // 最小化的窗口 canBecomeMain 是 false（不可见），要单独算上：否则点图标 / “打开主窗口”会另开第二个窗口
        if let w = NSApp.windows.first(where: {
            $0.identifier?.rawValue.hasPrefix(AppScene.mainWindowID) == true && ($0.canBecomeMain || $0.isMiniaturized)
        }) {
            if w.isMiniaturized { w.deminiaturize(nil) }
            w.makeKeyAndOrderFront(nil)
        } else {
            open()
        }
    }
}
