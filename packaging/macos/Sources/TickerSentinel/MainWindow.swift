import AppKit
import SwiftUI
import TickerSentinelCore

/// 主窗口：网页或原生占位页，没有标题栏和工具栏——网页铺到窗口最上面，红黄绿按钮落在它的侧栏上（WindowChrome 告诉网页让出多大）。
/// 运行状态在网页左下角；启动 / 停止 / 重启、刷新、在浏览器中打开在它旁边的“⋯”（ServiceMenu）和应用菜单里。
struct MainWindow: View {
    @ObservedObject var model: AppModel
    @StateObject private var web: WebController

    init(model: AppModel) {
        self.model = model
        _web = StateObject(wrappedValue: WebController(model: model))
    }

    var body: some View {
        GeometryReader { geo in
            VStack(spacing: 0) {
                if model.hasNotices { NoticeBanners(model: model) }
                content
            }
            .onAppear { web.titlebar(height: titlebarHeight(geo)) }
            .onChange(of: titlebarHeight(geo)) { _, h in web.titlebar(height: h) }
        }
            .background(WindowSetup())
            .frame(minWidth: 720, minHeight: 480)
            .navigationTitle("TickerSentinel")
            .onAppear {
                model.windowAppeared()
                syncWeb()
            }
            .onDisappear { model.windowDisappeared() }
            .onChange(of: model.route) { _, _ in syncWeb() }
            .onChange(of: model.port) { _, _ in syncWeb() }
            .onChange(of: model.setupBaseURL) { _, _ in syncWeb() }
            .onChange(of: model.reloadSerial) { _, _ in
                if model.route.isServiceWeb || (model.route.isSetupWeb && model.setupBaseURL != nil) { web.reload() }
            }
            .onChange(of: model.navigationSerial) { _, _ in syncWeb(force: true) }
            // 正式网页加载失败（服务重启中、换端口的那一下）之后服务跑起来了：自动再加载一次，不用手动点“重试”
            .onChange(of: model.state) { _, new in
                if new == .running, model.route.isServiceWeb, web.loadError != nil { syncWeb() }
            }
            .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
                model.wake()
            }
    }

    /// 网页要给标题栏让出的高度：上面有提示条时提示条已经垫在标题栏下面，全屏时没有标题栏，都是 0
    private func titlebarHeight(_ geo: GeometryProxy) -> Double {
        model.hasNotices ? 0 : geo.safeAreaInsets.top
    }

    @ViewBuilder private var content: some View {
        switch model.route {
        case .installProblem:
            if let problem = model.installProblem { InstallProblemView(model: model, location: problem) }
        case .serviceWeb:
            if let err = web.loadError {
                PlaceholderView(model: model, override: .webFailed(err), retry: { web.reload(); model.refreshNow() })
            } else {
                WebViewRepresentable(controller: web).ignoresSafeArea(edges: .top)
            }
        case .setupWeb:
            if let err = model.setupError {
                PlaceholderView(model: model, override: .setupFailed(err), retry: { model.retrySetupServer() })
            } else if model.setupBaseURL == nil {
                VStack(spacing: 12) {
                    ProgressView().controlSize(.large)
                    Text(L("正在打开设置页…")).foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if let err = web.loadError {
                PlaceholderView(model: model, override: .setupWebFailed(err), retry: { web.reload(); model.refreshNow() })
            } else {
                WebViewRepresentable(controller: web).ignoresSafeArea(edges: .top)
            }
        case .native:
            PlaceholderView(model: model, override: nil, retry: nil)
        }
    }

    /// 让 WKWebView 跟上 route：正式网页 / 设置模式网页（换了端口才重新加载；force = 用户点了“盯盘设置…”之类，同一个网页也跳过去）。
    private func syncWeb(force: Bool = false) {
        switch model.route {
        case .serviceWeb(let path):
            // 带 path（/settings）时一定跳过去；跳完 wantsSettings 清掉，path 变回 nil，不会再跳
            web.ensureLoaded(base: model.webBaseURL, path: path, source: .service, force: force || path != nil)
            if path != nil { model.monitorSettingsShown() }
        case .setupWeb(let path):
            guard let base = model.setupBaseURL else { web.reset(); return }
            web.ensureLoaded(base: base, path: path, source: .setup, force: force)
            model.setupPageShown(path)
        case .installProblem, .native:
            web.reset()
        }
    }
}

/// 给窗口挂一条空的工具栏：只为了让标题栏高一点、红黄绿按钮往里收（没有工具栏时按钮紧贴窗口左上角）。里面什么都没有，也看不见。
/// 全屏时工具栏会一直占着屏幕顶上一条、盖住页头：进全屏前摘掉，退出后装回。
private struct WindowSetup: NSViewRepresentable {
    final class Probe: NSView {
        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            NotificationCenter.default.removeObserver(self)
            guard let window else { return }
            let center = NotificationCenter.default
            center.addObserver(self, selector: #selector(remove), name: NSWindow.willEnterFullScreenNotification, object: window)
            center.addObserver(self, selector: #selector(install), name: NSWindow.didExitFullScreenNotification, object: window)
            if !window.styleMask.contains(.fullScreen) { install() }
        }

        @objc private func remove() { window?.toolbar = nil }

        @objc private func install() {
            guard let window, window.toolbar == nil else { return }
            let bar = NSToolbar(identifier: "main")
            bar.displayMode = .iconOnly
            bar.allowsUserCustomization = false
            window.toolbarStyle = .unifiedCompact
            window.toolbar = bar
            window.titlebarSeparatorStyle = .none
        }
    }

    func makeNSView(context: Context) -> Probe { Probe() }
    func updateNSView(_ nsView: Probe, context: Context) {}
}

/// 主窗口顶部的提示条：服务还在跑旧版本、服务在跑但配置读不通（网页照常显示）、端口被占（设置模式网页上方）。
struct NoticeBanners: View {
    @ObservedObject var model: AppModel

    var body: some View {
        VStack(spacing: 0) {
            if case .portConflict(let port, let serviceLoaded) = model.state, model.route.isSetupWeb {
                if serviceLoaded {
                    // 盯盘照常在跑，只是没起网页：改了端口要重启才用上（菜单里的“启动盯盘”是灰的）
                    banner("exclamationmark.triangle.fill",
                           L("端口 {0} 被另一个 tickersentinel 占用，盯盘在跑但没有网页：在下面的“网页端口”改一个、保存，再重启盯盘。",
                             String(port))) {
                        Button(L("重启盯盘")) { model.restart() }.disabled(model.busy != nil)
                        Button(L("重新检查")) { model.refreshNow() }
                    }
                } else {
                    banner("exclamationmark.triangle.fill",
                           L("端口 {0} 被另一个 tickersentinel 占用：在下面的“网页端口”改一个，再启动盯盘。", String(port))) {
                        Button(L("重新检查")) { model.refreshNow() }
                    }
                }
            }
            if model.serviceOutdated {
                banner("arrow.triangle.2.circlepath.circle.fill",
                       L("盯盘还在跑更新 app 之前启动的旧版本。重启盯盘，换成现在的版本。")) {
                    Button(L("重启盯盘")) { model.restart() }.disabled(model.busy != nil)
                }
            }
            if let err = model.configWarning {
                banner("exclamationmark.triangle.fill",
                       L("配置有错（盯盘照旧用之前读进来的配置在跑；改好之前重启会失败）：{0}", err)) {
                    if !model.wantsRepair {
                        Button(L("修复…")) { model.openRepair() }.disabled(model.installProblem != nil)
                    }
                    Button(L("重新检查")) { model.refreshNow() }
                }
            }
        }
    }

    private func banner<Buttons: View>(_ symbol: String, _ text: String, @ViewBuilder buttons: () -> Buttons) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            Image(systemName: symbol).foregroundStyle(Color.orange)
            Text(text)
                .font(.callout)
                .textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
            buttons().controlSize(.small)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 8)
        .background(Color.orange.opacity(0.12).ignoresSafeArea(edges: .top))
        .overlay(alignment: .bottom) { Divider() }
    }
}

/// “中文 / English”切换：第一次打开时（还没进网页、也还不知道设置在哪）就能换语言。和“设置”里的语言、网页的“中 / EN”是同一个开关。
struct LanguageSwitch: View {
    @ObservedObject var model: AppModel

    var body: some View {
        Picker(L("语言"), selection: Binding(get: { model.language }, set: { model.adoptLanguage($0) })) {
            // 语言名用它自己的文字写：看不懂当前界面的人也认得
            Text(LanguagePreference.zh.displayName).tag(AppLanguage.zh)
            Text(LanguagePreference.en.displayName).tag(AppLanguage.en)
        }
        .pickerStyle(.segmented)
        .labelsHidden()
        .fixedSize()
    }
}

/// 从 DMG 里、或被系统放在随机路径（App Translocation）里打开时：只提示先拖到“应用程序”，不给启动、初始化这些按钮。
struct InstallProblemView: View {
    @ObservedObject var model: AppModel
    let location: InstallLocation

    var body: some View {
        VStack(spacing: 18) {
            HStack { Spacer(); LanguageSwitch(model: model) }
            Spacer(minLength: 20)
            Image(systemName: "arrow.down.app")
                .font(.system(size: 52, weight: .light))
                .foregroundStyle(Color.orange)
                .symbolRenderingMode(.hierarchical)
            Text(InstallLocation.moveToApplicationsTitle)
                .font(.title2.weight(.semibold))
                .multilineTextAlignment(.center)
            Text(location.reason ?? "")
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .fixedSize(horizontal: false, vertical: true)
            Text(L("做法：在 Finder 里把 TickerSentinel 拖进“应用程序”文件夹，退出这个窗口，再从“应用程序”里打开它。"))
                .font(.callout)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .fixedSize(horizontal: false, vertical: true)
            HStack {
                Button { model.revealApp() } label: { Label(L("在 Finder 中显示"), systemImage: "folder") }
                    .keyboardShortcut(.defaultAction)
                    .controlSize(.large)
                Button(L("打开“应用程序”文件夹")) { model.openApplicationsFolder() }
                    .controlSize(.large)
                Button(L("退出")) { NSApp.terminate(nil) }
                    .controlSize(.large)
            }
            Spacer(minLength: 40)
        }
        .frame(maxWidth: 640)
        .padding(32)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

/// 服务不正常时的原生占位页：按状态给出下一步。
struct PlaceholderView: View {
    enum Override {
        /// 正式网页加载失败
        case webFailed(String)
        /// 设置模式网页的进程起不来 / 意外退出
        case setupFailed(String)
        /// 设置模式网页起来了，但窗口里加载失败
        case setupWebFailed(String)
    }

    @ObservedObject var model: AppModel
    let override: Override?
    let retry: (() -> Void)?

    var body: some View {
        ScrollView {
            VStack(spacing: 18) {
                Spacer(minLength: 40)
                switch (override, model.state) {
                case (.webFailed(let err)?, _):
                    header("exclamationmark.icloud", L("网页打不开"), L("盯盘在运行，但窗口里的网页加载失败：{0}", err), tint: .orange)
                    HStack {
                        Button(L("重试")) { retry?() }.keyboardShortcut(.defaultAction)
                        Button(L("在浏览器中打开")) { model.openInBrowser() }
                        Button(L("查看日志")) { model.openLog() }
                    }
                case (.setupFailed(let err)?, _):
                    header("exclamationmark.triangle.fill", L("设置页打不开"), err, tint: .orange)
                    if case .configError(let cfg) = model.state {
                        Text(L("配置有错：{0}", cfg))
                            .font(.callout).foregroundStyle(.secondary)
                            .multilineTextAlignment(.center).textSelection(.enabled)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    Text(L("设置页（含配置修复页）打不开时，才需要在配置文件夹里手改配置文件。"))
                        .font(.callout).foregroundStyle(.secondary).multilineTextAlignment(.center)
                    HStack {
                        Button(L("重试")) { retry?() }.keyboardShortcut(.defaultAction)
                        Button(L("打开配置文件夹")) { model.openConfigFolder() }
                        Button(L("查看日志")) { model.openSetupServerLog() }
                    }
                case (.setupWebFailed(let err)?, _):
                    header("exclamationmark.icloud", L("设置页打不开"), L("窗口里的设置页加载失败：{0}", err), tint: .orange)
                    HStack {
                        Button(L("重试")) { retry?() }.keyboardShortcut(.defaultAction)
                        Button(L("在浏览器中打开")) { model.openInBrowser() }
                        Button(L("查看日志")) { model.openSetupServerLog() }
                    }
                case (nil, .notInitialized):
                    SetupView(model: model)
                case (nil, .stopped):
                    header("pause.circle", L("盯盘已停止"), L("启动后在后台运行（关掉窗口、退出 app 都不影响），登录后自动起来。"))
                    HStack {
                        Button { model.start() } label: { Label(L("启动盯盘"), systemImage: "play.fill") }
                            .keyboardShortcut(.defaultAction)
                            .controlSize(.large)
                            .disabled(model.busy != nil)
                        Button { model.openMonitorSettings() } label: { Label(L("盯盘设置…"), systemImage: "slider.horizontal.3") }
                            .controlSize(.large)
                    }
                    Text(L("模型、推送、股票等在“盯盘设置”里改。"))
                        .font(.callout).foregroundStyle(.secondary)
                case (nil, .starting):
                    ProgressView().controlSize(.large)
                    header(nil, L("正在启动…"), L("第一次启动要取历史行情、估计基线，可能要一两分钟。"))
                    Button(L("查看日志")) { model.openLog() }
                case (nil, .stopping):
                    ProgressView().controlSize(.large)
                    header(nil, L("正在停止…"), L("盯盘在收尾（最多等 90 秒，把手上的归因做完）。"))
                case (nil, .configError(let err)):
                    header("exclamationmark.triangle.fill", L("配置有错"), err, tint: .red)
                    Text(L("设置页（含配置修复页）打不开时，才需要在配置文件夹里手改配置文件。"))
                        .font(.callout).foregroundStyle(.secondary).multilineTextAlignment(.center)
                    HStack {
                        Button(L("打开配置文件夹")) { model.openConfigFolder() }.keyboardShortcut(.defaultAction)
                        Button(L("查看日志")) { model.openLog() }
                        Button(L("重新检查")) { model.refreshNow() }
                    }
                case (nil, .crashing(let code)):
                    header("exclamationmark.octagon.fill", L("盯盘反复崩溃"),
                           L("后台服务退出了（退出码 {0}），launchd 会每 30 秒重试一次。看一下日志里的错误。",
                             code.map(String.init) ?? "?"), tint: .red)
                    HStack {
                        Button(L("查看日志")) { model.openLog() }.keyboardShortcut(.defaultAction)
                        Button(L("查看 launchd.log")) { model.openLaunchdLog() }
                        Button(L("打开配置文件夹")) { model.openConfigFolder() }
                        Button(L("停止盯盘")) { model.stop() }.disabled(model.busy != nil)
                        Button(L("重启盯盘")) { model.restart() }.disabled(model.busy != nil)
                    }
                case (nil, .kernelUnavailable(let err)):
                    header("xmark.octagon.fill", L("内核不可用"), err, tint: .red)
                    HStack {
                        Button(L("重新检查")) { model.refreshNow() }.keyboardShortcut(.defaultAction)
                        Button(L("检查更新")) { model.checkForUpdates() }
                    }
                case (nil, .stale):
                    header("clock.badge.exclamationmark", L("心跳过期"), L("网页能连上，但盯盘没有在写心跳。"), tint: .orange)
                case (nil, .external):
                    header("person.2.circle", L("在别处运行"), L("这个数据文件夹已经有别的 tsen run 在运行（不是这个 app 启动的）。"))
                case (nil, .portConflict(let port, let loaded)):
                    header("exclamationmark.triangle.fill", L("端口被占用"),
                           L("端口 {0} 上是另一个 tickersentinel（不是这个数据文件夹的）。请停掉它，或者在“盯盘设置 → 高级”里换一个网页端口。",
                             String(port)), tint: .orange)
                    HStack {
                        Button(L("盯盘设置…")) { model.openMonitorSettings() }.keyboardShortcut(.defaultAction)
                        Button(L("重新检查")) { model.refreshNow() }
                        if loaded {
                            Button(L("重启盯盘")) { model.restart() }.disabled(model.busy != nil)
                        }
                    }
                case (nil, .otherHome(let other)):
                    header("folder.badge.questionmark", L("在别的数据文件夹运行"),
                           L("后台的盯盘服务用的是另一个数据文件夹：{0}\n这里是：{1}\n要换成这里的，先停止那边的盯盘，再启动。", other, model.home),
                           tint: .orange)
                    HStack {
                        Button(L("停止盯盘")) { model.stop() }.disabled(model.busy != nil)
                        Button(L("重新检查")) { model.refreshNow() }
                    }
                case (nil, .running):
                    ProgressView()
                }
                // 启动中 / 停止中自己有转圈，首次设置自己显示
                if let busy = model.busy, ![.starting, .stopping, .notInitialized].contains(model.state) {
                    HStack(spacing: 8) {
                        ProgressView().controlSize(.small)
                        Text(busy).font(.callout).foregroundStyle(.secondary)
                    }
                }
                Spacer(minLength: 40)
            }
            .frame(maxWidth: 640)
            .padding(32)
            .frame(maxWidth: .infinity)
        }
    }

    @ViewBuilder
    private func header(_ symbol: String?, _ title: String, _ detail: String, tint: Color = .accentColor) -> some View {
        if let symbol {
            Image(systemName: symbol)
                .font(.system(size: 52, weight: .light))
                .foregroundStyle(tint)
                .symbolRenderingMode(.hierarchical)
        }
        Text(title).font(.title2.weight(.semibold))
        Text(detail)
            .font(.body)
            .foregroundStyle(.secondary)
            .multilineTextAlignment(.center)
            .textSelection(.enabled)
            .fixedSize(horizontal: false, vertical: true)
    }
}

/// 首次设置（HOME 未初始化时自动出现在主窗口里）。
struct SetupView: View {
    @ObservedObject var model: AppModel

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack(spacing: 12) {
                Image(systemName: "sparkles")
                    .font(.system(size: 36))
                    .foregroundStyle(Color.accentColor)
                VStack(alignment: .leading) {
                    Text(L("欢迎使用 TickerSentinel")).font(.title.weight(.semibold))
                    Text(L("先准备一个数据文件夹：配置、密钥、数据库和日志都放在里面。")).foregroundStyle(.secondary)
                }
                Spacer(minLength: 12)
                LanguageSwitch(model: model)
            }

            GroupBox {
                VStack(alignment: .leading, spacing: 8) {
                    Text(L("数据文件夹")).font(.headline)
                    Text(model.home)
                        .font(.system(.callout, design: .monospaced))
                        .textSelection(.enabled)
                    HStack {
                        Button(L("更换位置…")) { model.chooseDataHome() }
                            .disabled(!model.canChangeHome)
                        if model.homeOverride != nil {
                            Text(L("（这次用 --home 指定，不能在这里换）")).font(.caption).foregroundStyle(.secondary)
                        }
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(6)
            }

            GroupBox {
                VStack(alignment: .leading, spacing: 10) {
                    Label(L("新建：用示例配置初始化"), systemImage: "1.circle")
                        .font(.headline)
                    Text(L("生成示例配置，然后用向导一步步设置（股票、大模型、推送……）。已有的文件不会被覆盖。"))
                        .foregroundStyle(.secondary).font(.callout)
                    Button { model.initializeHome() } label: { Label(L("初始化"), systemImage: "wand.and.stars") }
                        .keyboardShortcut(.defaultAction)
                        .controlSize(.large)
                        .disabled(model.busy != nil)
                    Divider()
                    Label(L("或者：从已有的 tickersentinel 文件夹导入"), systemImage: "2.circle")
                        .font(.headline)
                    Text(L("把旧目录里的配置、密钥和数据库搬过来（旧目录不会被改动），搬过来后直接到“检查并启动”。"))
                        .foregroundStyle(.secondary).font(.callout)
                    Button { model.chooseImportFolder() } label: { Label(L("选择文件夹导入…"), systemImage: "square.and.arrow.down") }
                        .disabled(model.busy != nil)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(6)
            }

            if let busy = model.busy {
                HStack { ProgressView().controlSize(.small); Text(busy) }
            }
            if !model.setupLog.isEmpty {
                ScrollView {
                    Text(model.setupLog)
                        .font(.system(.caption, design: .monospaced))
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(maxHeight: 160)
                .padding(8)
                .background(RoundedRectangle(cornerRadius: 6).fill(Color(nsColor: .textBackgroundColor)))
            }
        }
    }
}
