import AppKit
import SwiftUI
import TickerSentinelCore
import WebKit

/// 主窗口里的网页（WKWebView）。先后装正式网页（web.port）和设置模式网页（setup_server 的随机端口）：只放行 http://127.0.0.1 /
/// localhost 上**现在装的那个**端口的导航；外站链接（含 target=_blank、window.open）和别的端口一律交给默认浏览器。
/// 语言 cookie `tsen_lang` 双向同步：外壳改语言 → 写 cookie 刷新；网页里点“中 / EN” → 外壳跟着变。
/// JS 桥：网页的 `tsen.native.call(action)` → `window.webkit.messageHandlers.tsen` → 这里执行 → `window.tsenNativeReply(id, result)`。
@MainActor
final class WebController: NSObject, ObservableObject {
    let webView: ShellWebView
    @Published private(set) var loadError: String?
    @Published private(set) var isLoading = false
    @Published private(set) var loadedURL: URL?

    private weak var model: AppModel?
    private var port: Int = 0
    private var languageObserver: NSObjectProtocol?
    /// 内容进程崩溃后自动重载的次数限制（不然一加载就崩的页面会无限循环）
    private var crashGuard = CrashLoopGuard()
    /// JS 桥：同一个动作同时只做一个
    private var inFlight = NativeInFlight()
    /// 正在写 cookie、马上要加载的地址
    private var pendingTarget: URL?
    /// 现在装的是哪个网页（两个进程碰巧用同一个端口时也要重新加载）
    enum Source { case service, setup }
    private var loadedSource: Source?
    /// 网页给标题栏让出的地方（每个页面开始加载时由 WKUserScript 写上，变了再写一次）
    private var chrome: WindowChrome?

    static let cookieName = "tsen_lang"
    /// 网页靠它（或 UA 里的 TickerSentinelApp/）认出自己在 app 的窗口里（web/common.py 的 in_app）
    static let shellCookieName = "tsen_shell"

    init(model: AppModel) {
        self.model = model
        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .default()
        cfg.preferences.javaScriptCanOpenWindowsAutomatically = false
        cfg.preferences.isElementFullscreenEnabled = true
        // UA 末尾加 “TickerSentinelApp/<外壳版本>”（customUserAgent 不动）：网页据此显示 app 里才有的按钮
        cfg.applicationNameForUserAgent = "TickerSentinelApp/\(model.env.shellVersion)"
        // 弱引用代理：WKUserContentController 强持有 handler，直接加 self 会和 WKWebView 循环引用
        let proxy = ScriptMessageProxy()
        cfg.userContentController.add(proxy, name: NativeBridge.handlerName)
        webView = ShellWebView(frame: .zero, configuration: cfg)
        webView.allowsBackForwardNavigationGestures = true
        webView.allowsMagnification = true
        webView.setValue(false, forKey: "drawsBackground")  // 加载前不闪白
        super.init()
        webView.navigationDelegate = self
        webView.uiDelegate = self
        cfg.websiteDataStore.httpCookieStore.add(self)
        proxy.target = self
        languageObserver = NotificationCenter.default.addObserver(forName: .tsenLanguageChanged, object: nil, queue: .main) {
            [weak self] note in
            guard let lang = note.object as? AppLanguage else { return }
            MainActor.assumeIsolated { self?.languageChanged(lang) }
        }
    }

    deinit {
        if let o = languageObserver { NotificationCenter.default.removeObserver(o) }
    }

    /// 装 base（http://127.0.0.1:<端口>/）上的 path（端口变了、还没加载过、上次失败了，或 force 时）。
    /// 先把语言和 tsen_shell 写进 cookie，网页按外壳的语言渲染。同一个端口上只是 path 不同时不跳（用户在网页里自己点到别处了）。
    func ensureLoaded(base: URL, path: String?, source: Source, force: Bool = false) {
        let newPort = base.port ?? 80
        if !force, loadedURL != nil, port == newPort, loadedSource == source, loadError == nil { return }
        port = newPort
        loadedSource = source
        let target = WindowRoute.url(base: base, path: path)
        if pendingTarget == target { return }  // 同一个目标正在写 cookie（route 和“盯盘设置…”同时触发）
        loadedURL = target  // 写 cookie 是异步的：先记下，免得这期间重复加载
        pendingTarget = target
        loadError = nil
        let lang = model?.language ?? .zh
        setLanguageCookie(lang, base: base) { [weak self] in
            guard let self, self.pendingTarget == target else { return }  // 这期间又换了目标
            self.pendingTarget = nil
            self.load(target)
        }
    }

    /// 现在允许的本机端口（导航白名单、JS 桥都只认它）：没装网页时一个都没有
    var allowedPorts: Set<Int> { loadedURL == nil ? [] : [port] }

    func load(_ url: URL) {
        loadError = nil
        loadedURL = url
        webView.load(URLRequest(url: url))
    }

    /// 用户点了重试 / 刷新：崩溃计数清零
    func reload() {
        crashGuard.reset()
        loadError = nil
        if webView.url == nil, let u = loadedURL { load(u) } else { webView.reload() }
    }

    /// 服务停了 / 换成原生页：下次再显示网页时重新加载
    func reset() {
        loadedURL = nil
        pendingTarget = nil
        loadError = nil
    }

    // MARK: - 标题栏

    /// 高度来自窗口布局（MainWindow），宽度量红黄绿按钮最右边那个
    func titlebar(height: Double) {
        let zoom = webView.window?.standardWindowButton(.zoomButton) ?? NSApp.windows.lazy.compactMap {
            $0.identifier?.rawValue.hasPrefix(AppScene.mainWindowID) == true ? $0.standardWindowButton(.zoomButton) : nil
        }.first
        let width = zoom.map { $0.convert($0.bounds, to: nil).maxX + 10 } ?? 80
        let new = WindowChrome(height: height, width: width)
        guard new != chrome else { return }
        chrome = new
        let controller = webView.configuration.userContentController
        controller.removeAllUserScripts()
        controller.addUserScript(WKUserScript(source: new.script, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        applyChrome()
    }

    private func applyChrome() {
        if let chrome { webView.evaluateJavaScript(chrome.script, completionHandler: nil) }
    }

    // MARK: - JS 桥（tsen.native）

    fileprivate func receive(_ message: WKScriptMessage) {
        let origin = message.frameInfo.securityOrigin
        guard message.webView === webView,
              NativeBridge.accepts(isMainFrame: message.frameInfo.isMainFrame, scheme: origin.protocol, host: origin.host,
                                   port: origin.port, allowedPorts: allowedPorts),
              let req = NativeBridge.parse(message.body) else { return }  // 别处来的、格式不对的：静默丢掉
        guard inFlight.begin(req.action) else {
            reply(req.id, ["error": L("正在进行")])
            return
        }
        Task { [weak self] in
            guard let self else { return }
            await self.perform(req) { [weak self] result in
                self?.inFlight.end(req.action)
                self?.reply(req.id, result)
            }
        }
    }

    /// 执行一个动作，done 恰好调一次。启动 / 重启由 AppModel 先回复网页、再刷新状态，刷新完才放开 busy（performFromWeb）。
    private func perform(_ req: NativeRequest, done: @escaping @MainActor ([String: Any]) -> Void) async {
        guard let model else { done(["error": L("app 正在退出")]); return }
        func answer(_ err: String?) { done(err.map { ["error": $0] } ?? ["ok": true]) }
        switch req.action {
        case .start:
            await model.startFromWeb(reply: answer)
        case .restart:
            await model.restartFromWeb(reply: answer)
        case .openDataFolder:
            if req.payload["sub"] == "config" { model.openConfigFolder() } else { model.openDataFolder() }
            done(["ok": true])
        case .chooseFolder:
            let panel = NSOpenPanel()
            panel.canChooseDirectories = true
            panel.canChooseFiles = false
            panel.allowsMultipleSelection = false
            panel.canCreateDirectories = true
            NSApp.activate(ignoringOtherApps: true)
            guard panel.runModal() == .OK, let url = panel.url else { done(["cancelled": true]); return }
            done(["path": url.path])
        case .showMenu:
            let at = NSPoint(x: Double(req.payload["left"] ?? "") ?? 0, y: Double(req.payload["top"] ?? "") ?? webView.bounds.height)
            done(["ok": true])
            // 菜单开着时 popUp 不返回。放进 RunLoop 的回调里弹：这里是主队列的任务，占着它的话状态轮询、别的桥回复都要等菜单关掉
            RunLoop.main.perform(inModes: [.common]) { [weak self] in
                MainActor.assumeIsolated {
                    guard let self, let model = self.model else { return }
                    let menu = ServiceMenu(model: model)
                    withExtendedLifetime(menu) { menu.popUp(above: at, in: self.webView) }  // 菜单项的 target 是弱引用
                }
            }
        case .dragWindow:
            webView.dragWindow()
            done(["ok": true])
        case .syncWindow:
            let name: NSAppearance.Name? = ["light": .aqua, "dark": .darkAqua][req.payload["theme"] ?? ""]
            if NSApp.appearance?.name != name { NSApp.appearance = name.flatMap { NSAppearance(named: $0) } }
            applyChrome()
            done(["ok": true])
        }
    }

    private func reply(_ id: String, _ result: [String: Any]) {
        webView.evaluateJavaScript(NativeBridge.replyScript(id: id, result: result), completionHandler: nil)
    }

    // MARK: - 语言 cookie

    /// 外壳的语言变了。变化来自网页自己（点了“中 / EN”，网页已经写好 cookie 并刷新了）时什么都不做，免得再刷新一次。
    private func languageChanged(_ lang: AppLanguage) {
        guard let base = loadedURL, let host = base.host else { return }
        webView.configuration.websiteDataStore.httpCookieStore.getAllCookies { [weak self] cookies in
            let values = cookies.filter { $0.name == Self.cookieName && Self.sameHost($0.domain, host) }.map(\.value)
            MainActor.assumeIsolated {
                guard let self else { return }
                if values == [lang.cookieValue] { return }
                self.setLanguageCookie(lang, base: base) { [weak self] in self?.webView.reload() }
            }
        }
    }

    /// 先删掉这个主机上所有的 tsen_lang，再写一条（避免网页写的和外壳写的并存）；顺带写 tsen_shell=1（网页认出 app 窗口的兜底）。
    private func setLanguageCookie(_ lang: AppLanguage, base: URL, then: @escaping @MainActor () -> Void) {
        let store = webView.configuration.websiteDataStore.httpCookieStore
        let host = base.host ?? "127.0.0.1"
        store.getAllCookies { cookies in
            let old = cookies.filter { $0.name == Self.cookieName && Self.sameHost($0.domain, host) }
            let group = DispatchGroup()
            for c in old {
                group.enter()
                store.delete(c) { group.leave() }
            }
            group.notify(queue: .main) {
                var props: [HTTPCookiePropertyKey: Any] = [
                    .name: Self.cookieName, .value: lang.cookieValue, .domain: host, .path: "/",
                    .expires: Date().addingTimeInterval(400 * 86400),
                ]
                props[.sameSitePolicy] = HTTPCookieStringPolicy.sameSiteLax.rawValue
                var shell = props
                shell[.name] = Self.shellCookieName
                shell[.value] = "1"
                let cookies = [props, shell].compactMap { HTTPCookie(properties: $0) }
                let written = DispatchGroup()
                for c in cookies {
                    written.enter()
                    store.setCookie(c) { written.leave() }
                }
                written.notify(queue: .main) {
                    MainActor.assumeIsolated { then() }
                }
            }
        }
    }

    nonisolated static func sameHost(_ domain: String, _ host: String) -> Bool {
        let d = domain.hasPrefix(".") ? String(domain.dropFirst()) : domain
        return d.caseInsensitiveCompare(host) == .orderedSame
    }

    private func cookiesChanged() {
        guard let base = loadedURL, let host = base.host else { return }
        webView.configuration.websiteDataStore.httpCookieStore.getAllCookies { [weak self] cookies in
            let values = cookies.filter { $0.name == Self.cookieName && Self.sameHost($0.domain, host) }
                .compactMap { AppLanguage(cookieValue: $0.value) }
            MainActor.assumeIsolated {
                guard let self, let model = self.model else { return }
                // 有一条和外壳现在的语言不同：那是网页里刚点的
                if let changed = values.first(where: { $0 != model.language }) {
                    model.adoptLanguage(changed)
                }
            }
        }
    }

    // MARK: - 外部打开

    fileprivate func openExternally(_ url: URL) {
        Opener.openExternal(url)
    }
}

extension WebController: WKHTTPCookieStoreObserver {
    nonisolated func cookiesDidChange(in cookieStore: WKHTTPCookieStore) {
        DispatchQueue.main.async { [weak self] in
            MainActor.assumeIsolated { self?.cookiesChanged() }
        }
    }
}

extension WebController: WKNavigationDelegate {
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping @MainActor (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { decisionHandler(.cancel); return }
        if action.shouldPerformDownload {
            decisionHandler(.download)
            return
        }
        switch WebEndpoint.classify(url, allowedPorts: allowedPorts) {
        case .allow:
            decisionHandler(.allow)
        case .openExternally:
            // 只在用户点的、主框架或新窗口的导航时交给浏览器（iframe 里的外站内容直接拦掉，免得自动弹浏览器）
            if action.targetFrame == nil || action.targetFrame?.isMainFrame == true {
                openExternally(url)
            }
            decisionHandler(.cancel)
        case .ignore:
            decisionHandler(.cancel)
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping @MainActor (WKNavigationResponsePolicy) -> Void) {
        if !response.canShowMIMEType {
            decisionHandler(.download)  // 例如“导出 CSV”
        } else if let http = response.response as? HTTPURLResponse,
                  let disp = http.value(forHTTPHeaderField: "Content-Disposition"), disp.lowercased().hasPrefix("attachment") {
            decisionHandler(.download)
        } else {
            decisionHandler(.allow)
        }
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
        isLoading = true
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        isLoading = false
        loadError = nil
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        failed(error)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        failed(error)
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        isLoading = false
        switch crashGuard.recordCrash() {
        case .reload(let delay):
            DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
                MainActor.assumeIsolated {
                    // 这一秒里服务停了（reset）、或已经放弃（显示了占位页）就不再重载
                    guard let self, self.loadedURL != nil, self.loadError == nil else { return }
                    self.webView.reload()
                }
            }
        case .giveUp(let count):
            loadError = L("网页进程崩溃了（1 分钟内 {0} 次），不再自动重新加载", String(count))
        }
    }

    private func failed(_ error: Error) {
        isLoading = false
        let ns = error as NSError
        // 被取消（交给浏览器、转成下载）不算失败
        if ns.domain == NSURLErrorDomain && ns.code == NSURLErrorCancelled { return }
        if ns.domain == "WebKitErrorDomain" && (ns.code == 102 || ns.code == 101) { return }
        loadError = ns.localizedDescription
        model?.wake()
    }
}

extension WebController: WKUIDelegate {
    /// target=_blank、window.open：本机页面在当前窗口打开，外站交给默认浏览器；从不开新的 WKWebView。
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url {
            switch WebEndpoint.classify(url, allowedPorts: allowedPorts) {
            case .allow: webView.load(action.request)
            case .openExternally: openExternally(url)
            case .ignore: break
            }
        }
        return nil
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping @MainActor () -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: L("好"))
        alert.runModal()
        completionHandler()
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping @MainActor (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: L("确定"))
        alert.addButton(withTitle: L("取消"))
        completionHandler(alert.runModal() == .alertFirstButtonReturn)
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping @MainActor (String?) -> Void) {
        let alert = NSAlert()
        alert.messageText = prompt
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        field.stringValue = defaultText ?? ""
        alert.accessoryView = field
        alert.addButton(withTitle: L("确定"))
        alert.addButton(withTitle: L("取消"))
        completionHandler(alert.runModal() == .alertFirstButtonReturn ? field.stringValue : nil)
    }
}

extension WebController: WKDownloadDelegate {
    /// 下载（导出 CSV 等）存到“下载”文件夹，重名时加序号；完成后在 Finder 里选中。
    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String,
                  completionHandler: @escaping @MainActor (URL?) -> Void) {
        let fm = FileManager.default
        let dir = fm.urls(for: .downloadsDirectory, in: .userDomainMask).first ?? fm.homeDirectoryForCurrentUser
        let name = (suggestedFilename as NSString).lastPathComponent
        let safe = name.isEmpty ? "download" : name
        var url = dir.appendingPathComponent(safe)
        let base = (safe as NSString).deletingPathExtension, ext = (safe as NSString).pathExtension
        var n = 2
        while fm.fileExists(atPath: url.path) {
            url = dir.appendingPathComponent(ext.isEmpty ? "\(base) \(n)" : "\(base) \(n).\(ext)")
            n += 1
        }
        downloads[ObjectIdentifier(download)] = url
        completionHandler(url)
    }

    func downloadDidFinish(_ download: WKDownload) {
        if let url = downloads.removeValue(forKey: ObjectIdentifier(download)) {
            NSWorkspace.shared.activateFileViewerSelecting([url])
        }
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        downloads.removeValue(forKey: ObjectIdentifier(download))
        Notice.show(L("下载失败"), error.localizedDescription, style: .warning)
    }
}

/// 下载目标的记录（WKDownload 本身不带目的地）
@MainActor private var downloads: [ObjectIdentifier: URL] = [:]

/// WKScriptMessageHandler 的弱引用代理（WKUserContentController 强持有 handler）。
private final class ScriptMessageProxy: NSObject, WKScriptMessageHandler {
    /// WebController 的 init 里 super.init 之后补上
    weak var target: WebController?

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        MainActor.assumeIsolated { target?.receive(message) }
    }
}

/// 主窗口的 WKWebView：铺到标题栏下面，所以要自己管两件事——
/// 不让 WebKit 按安全区把页面往下推（网页的侧栏自己让出红黄绿按钮，见 WindowChrome）；记住最近一次按下鼠标的事件，网页说“这里是空白”时拿它拖窗口。
final class ShellWebView: WKWebView {
    private var lastMouseDown: NSEvent?

    override var safeAreaInsets: NSEdgeInsets { NSEdgeInsets() }

    override func mouseDown(with event: NSEvent) {
        lastMouseDown = event
        super.mouseDown(with: event)
    }

    /// 网页的消息晚一点才到：鼠标已经松开时不拖。连按两下照系统设置（桌面与程序坞 → 连按窗口标题栏）缩放 / 最小化 / 什么都不做
    func dragWindow() {
        guard let window, !window.styleMask.contains(.fullScreen), let event = lastMouseDown, event.window === window else { return }
        lastMouseDown = nil
        if event.clickCount == 2 {
            switch UserDefaults.standard.string(forKey: "AppleActionOnDoubleClick") {
            case "Minimize": window.performMiniaturize(nil)
            case "None": break
            default: window.performZoom(nil)
            }
            return
        }
        guard NSEvent.pressedMouseButtons & 1 == 1 else { return }
        window.performDrag(with: event)
    }
}

/// 网页左下角“⋯”弹出的原生菜单：原来窗口工具栏上的几个按钮。能不能点和菜单栏图标的菜单同一套判断。
@MainActor
final class ServiceMenu: NSObject {
    private let model: AppModel
    private var actions: [() -> Void] = []

    init(model: AppModel) { self.model = model }

    /// point：按钮左上角（webView 坐标，原点在左上）；菜单的左下角对着它
    func popUp(above point: NSPoint, in view: NSView) {
        let menu = build()
        menu.popUp(positioning: nil, at: NSPoint(x: point.x, y: point.y - menu.size.height - 6), in: view)
    }

    func build() -> NSMenu {
        let menu = NSMenu()
        menu.autoenablesItems = false
        info(menu, L("状态：{0}", L(model.state.title)))
        if let busy = model.busy { info(menu, busy) }
        menu.addItem(.separator())
        add(menu, L("启动盯盘"), "play.fill", enabled: model.canStartService) { [model] in model.start() }
        add(menu, L("停止盯盘"), "stop.fill", enabled: model.canStopService) { [model] in model.stop() }
        add(menu, L("重启盯盘"), "arrow.triangle.2.circlepath", enabled: model.canRestartService) { [model] in model.restart() }
        menu.addItem(.separator())
        add(menu, L("刷新"), "arrow.clockwise", key: "r") { [model] in model.reloadPage() }
        add(menu, L("在浏览器中打开"), "safari", enabled: model.canOpenInBrowser) { [model] in model.openInBrowser() }
        return menu
    }

    private func info(_ menu: NSMenu, _ title: String) {
        let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
        item.isEnabled = false
        menu.addItem(item)
    }

    private func add(_ menu: NSMenu, _ title: String, _ symbol: String, key: String = "", enabled: Bool = true,
                     _ run: @escaping () -> Void) {
        let item = NSMenuItem(title: title, action: #selector(pick(_:)), keyEquivalent: key)
        item.target = self
        item.tag = actions.count
        item.isEnabled = enabled
        item.image = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)
        actions.append(run)
        menu.addItem(item)
    }

    @objc private func pick(_ sender: NSMenuItem) { actions[sender.tag]() }
}

/// SwiftUI 包装：把 WebController 里的那个 WKWebView 放进视图树。
struct WebViewRepresentable: NSViewRepresentable {
    let controller: WebController

    func makeNSView(context: Context) -> WKWebView { controller.webView }
    func updateNSView(_ nsView: WKWebView, context: Context) {}
}
