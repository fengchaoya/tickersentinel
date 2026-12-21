import Foundation

// 设置模式网页（python -m tickersentinel.setup_server）与主窗口路由、网页 ↔ 外壳的桥：纯逻辑（docs/macos-app.md §4.1、§4.2）。
// 进程管理、WKWebView 在 TickerSentinel target（SetupServer.swift、WebView.swift、AppModel.swift）。

/// setup_server 起来以后 stdout 的第一行：
/// `{"event":"ready","port":54321,"pid":12345,"url":"http://127.0.0.1:54321/setup"}` 或 `{"event":"error","error":"…"}`。
public enum SetupReadyLine: Equatable, Sendable {
    case ready(port: Int, pid: Int, url: URL)
    case error(String)

    /// 认不出（不是 JSON、event 不认识、ready 行的字段不对）时 nil。ready 行的 url 必须是 http://127.0.0.1:<同一个端口>/…，
    /// 端口 1–65535、pid 为正，否则当无效（外壳绝不把窗口指向别处）。
    public static func parse(_ line: String) -> SetupReadyLine? {
        let s = line.trimmingCharacters(in: .whitespacesAndNewlines)
        guard s.hasPrefix("{"), let data = s.data(using: .utf8),
              let d = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let event = d["event"] as? String else { return nil }
        switch event {
        case "error":
            let msg = AppInfo.nonEmpty(d["error"] as? String) ?? L("设置模式网页没有说明原因")
            return .error(msg)
        case "ready":
            guard let port = AppInfo.int(d["port"]), (1...65535).contains(port),
                  let pid = AppInfo.int(d["pid"]), pid > 0,
                  let raw = d["url"] as? String, let url = URL(string: raw),
                  url.scheme?.lowercased() == "http", url.host == "127.0.0.1", url.port == port,
                  url.user == nil, url.password == nil else { return nil }
            return .ready(port: port, pid: pid, url: url)
        default:
            return nil
        }
    }
}

/// 主窗口里显示什么。
public enum WindowRoute: Equatable, Sendable {
    /// 从 DMG / 随机路径运行：只提示先拖进“应用程序”
    case installProblem
    /// 正式网页（tsen run 内嵌的）；path 为 nil = 首页（总览）
    case serviceWeb(path: String?)
    /// 设置模式网页（外壳起的 setup_server 子进程），path 含可选的 #锚点
    case setupWeb(path: String)
    /// 原生页（欢迎页、内核不可用、启动中、已停止……）
    case native(ServiceState)

    public static let setupPath = "/setup"
    public static let finishPath = "/setup#finish"
    public static let repairPath = "/setup/repair"
    public static let settingsPath = "/settings"
    public static let portPath = "/settings#advanced"

    /// - wantsSettings：用户点了“盯盘设置…”（或已经在设置模式网页里、服务没在跑，外壳替他保持在设置页）
    /// - wantsRepair：服务在跑、磁盘上的配置读不通（configWarning），用户点了“修复…”
    /// - pendingSetupPath：一次性的起始页（导入成功后 /setup#finish）；服务停着时优先
    /// - configBroken：appinfo 读配置失败（AppInfo.configError 不为空）。服务加载着、配置坏了时 launchd 的 KeepAlive 反复拉起：
    ///   summarize 在 configError（进程没在跑）和 crashing / starting（刚被拉起）之间来回切，这几种都落到修复页，窗口不来回换
    /// - holdServiceWeb：网页刚通过 JS 桥要求重启（ServiceWebHold）：服务重启的过渡状态（停止中、已停止、启动中、崩溃）
    ///   仍算正式网页，WKWebView 不换掉，网页自己的遮罩等 /api/status 换了进程再提示“盯盘已重启”
    public static func decide(state: ServiceState, setup: SetupStatus, wantsSettings: Bool, wantsRepair: Bool = false,
                              installProblem: Bool, pendingSetupPath: String? = nil, configBroken: Bool = false,
                              holdServiceWeb: Bool = false) -> WindowRoute {
        if installProblem { return .installProblem }
        switch state {
        case .kernelUnavailable, .notInitialized:
            return .native(state)
        case .running, .stale, .external:
            if wantsRepair { return .setupWeb(path: repairPath) }
            return .serviceWeb(path: wantsSettings ? settingsPath : nil)
        case .configError:
            return .setupWeb(path: repairPath)
        case .portConflict:
            return .setupWeb(path: portPath)
        case .crashing, .starting:
            if configBroken { return .setupWeb(path: repairPath) }
            return holdServiceWeb ? .serviceWeb(path: nil) : .native(state)
        case .stopping:
            return holdServiceWeb ? .serviceWeb(path: nil) : .native(state)
        case .stopped:
            if holdServiceWeb { return .serviceWeb(path: nil) }
            if let p = pendingSetupPath { return .setupWeb(path: p) }
            if setup == .pending { return .setupWeb(path: setupPath) }
            return wantsSettings ? .setupWeb(path: settingsPath) : .native(.stopped)
        case .otherHome:
            return .native(state)
        }
    }

    /// 刷新状态时，从设置模式网页落到“已停止”原生页该怎么办（AppModel.updateRoute 的 sticky）。
    public enum Stick: Equatable, Sendable {
        /// 照 decide 的结果
        case none
        /// 留在设置模式网页：当作用户要看盯盘设置（向导点了完成 / 跳过、端口改好了、配置修好了）
        case keepSettings
        /// 原样不动（网页刚通过 JS 桥要求启动盯盘、状态还没跟上）：不把 wantsSettings 置上，免得服务起来后落到 /settings 而不是总览
        case keepCurrent
    }

    public static func stick(current: WindowRoute, next: WindowRoute, sticky: Bool, webStartPending: Bool) -> Stick {
        guard sticky, current.isSetupWeb, next == .native(.stopped) else { return .none }
        return webStartPending ? .keepCurrent : .keepSettings
    }

    /// 同一个设置模式网页里 route 的 path 变了：要不要让窗口跳过去。一般不跳（用户在网页里自己点到别处了；向导点完成 / 跳过后留在原处），
    /// 只有从向导以外的页面（端口冲突的设置页、盯盘设置）变成“向导没走完”（/setup）时跳：端口改好了、还没走过向导的人该进向导。
    /// 修复页（/setup/repair）修好后自己会跳到下一页，这里不管。
    public static func shouldNavigate(fromPath old: String?, toPath new: String) -> Bool {
        guard new == setupPath else { return false }
        guard let old else { return true }
        return !(old == setupPath || old.hasPrefix(setupPath + "/") || old.hasPrefix(setupPath + "#"))
    }

    public var setupPagePath: String? {
        if case .setupWeb(let p) = self { return p }
        return nil
    }

    public var isSetupWeb: Bool {
        if case .setupWeb = self { return true }
        return false
    }

    public var isServiceWeb: Bool {
        if case .serviceWeb = self { return true }
        return false
    }

    /// 本机网页的完整地址：base（http://127.0.0.1:端口/）+ path（可带 ?查询 和 #锚点）。
    public static func url(base: URL, path: String?) -> URL {
        guard let p = path, !p.isEmpty else { return base }
        return URL(string: p, relativeTo: base)?.absoluteURL ?? base
    }
}

/// 网页通过 JS 桥要求重启盯盘后，窗口继续装着正式网页（WindowRoute.decide 的 holdServiceWeb）多久。
/// 重启动作进行中一直有效；成功后再保持到服务回来（网页的进程号换了）或 window 秒（和网页等服务回来的 2 分钟上限一致）；
/// 失败、用户在原生界面上启动 / 停止 / 重启时解除。
public struct ServiceWebHold: Equatable, Sendable {
    public static let window: TimeInterval = 120

    public private(set) var acting = false
    public private(set) var until: Date?
    public private(set) var pidBefore: Int?

    public init() {}

    public var isActive: Bool { acting || until != nil }

    /// 网页发起重启：记下重启前网页的进程号
    public mutating func begin(pid: Int?) {
        acting = true
        until = nil
        pidBefore = pid
    }

    /// 重启动作结束：成功时再保持 window 秒，失败时解除
    public mutating func finished(ok: Bool, now: Date) {
        acting = false
        until = ok ? now.addingTimeInterval(Self.window) : nil
        if !ok { pidBefore = nil }
    }

    public mutating func cancel() {
        self = ServiceWebHold()
    }

    /// 每次刷新状态后：动作已结束，服务回来了（running 且网页的进程号和重启前不同）或者超时 → 解除
    public mutating func update(state: ServiceState, webPid: Int?, now: Date) {
        guard !acting, let u = until else { return }
        if now >= u { cancel(); return }
        if state == .running, let p = webPid, let before = pidBefore, p != before { cancel() }
    }
}

/// 网页通过 `window.webkit.messageHandlers.tsen.postMessage({id, action, payload})` 请外壳做的事（app.js 的 tsen.native）。
public enum NativeAction: String, CaseIterable, Sendable {
    /// 启动盯盘（向导最后一步、修复页）
    case start
    /// 重启盯盘（“有设置要重启才生效”横幅）
    case restart
    /// 在 Finder 里打开数据文件夹（payload.sub == "config" 时打开 config/）
    case openDataFolder
    /// 选一个文件夹，回 {path} 或 {cancelled: true}
    case chooseFolder
    /// 侧栏左下角的“⋯”：在按钮旁弹出原生菜单（启动 / 停止 / 重启盯盘、刷新、在浏览器中打开）。payload 的 left / top 是按钮左上角（CSS 像素）。
    /// 网页只能请外壳弹菜单，停止盯盘这些由用户在菜单里点
    case showMenu
    /// 窗口没有标题栏：在侧栏空白处、页面顶上按下鼠标时拖动窗口（连按两下按系统设置缩放 / 最小化）
    case dragWindow
    /// 页面显示出来、或换了外观时对一下：payload 的 theme（light / dark，空 = 跟随系统）给外壳自己画的滚动条、菜单、提示条用；
    /// 外壳把 WindowChrome 重新写给页面（后退 / 前进从缓存里拿出来的页面不重跑 WKUserScript，留着离开时的尺寸）
    case syncWindow
}

/// 网页顶到窗口最上面（没有标题栏）时，红黄绿按钮占着左上角多大一块。高度 0 = 不用让（全屏，或者上面有原生提示条）。
/// 外壳把它写成 <html data-chrome="inline"> 上的 CSS 变量（app.css 的 --titlebar-h / --titlebar-w）。
public struct WindowChrome: Equatable, Sendable {
    public var height: Double
    public var width: Double

    public init(height: Double = 0, width: Double = 0) {
        let h = height.isFinite ? max(0, height) : 0
        self.height = h
        self.width = h > 0 && width.isFinite ? max(0, width) : 0
    }

    /// 页面开始加载时（WKUserScript）和尺寸变了时各执行一次
    public var script: String {
        """
        (function (h) {
          if (!h) return;
          h.dataset.chrome = "inline";
          h.style.setProperty("--titlebar-h", "\(Int(height.rounded(.up)))px");
          h.style.setProperty("--titlebar-w", "\(Int(width.rounded(.up)))px");
        })(document.documentElement);
        """
    }
}

public struct NativeRequest: Equatable, Sendable {
    public var id: String
    public var action: NativeAction
    /// payload 里的字符串值（别的类型丢掉；现在的动作只用到字符串）
    public var payload: [String: String]

    public init(id: String, action: NativeAction, payload: [String: String] = [:]) {
        self.id = id
        self.action = action
        self.payload = payload
    }
}

public enum NativeBridge {
    /// 注册到 WKUserContentController 的名字（app.js 的 window.webkit.messageHandlers.tsen）
    public static let handlerName = "tsen"

    static let idCharacters = Set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")

    public static func isValidID(_ id: String) -> Bool {
        (1...64).contains(id.count) && id.allSatisfy { idCharacters.contains($0) }
    }

    /// WKScriptMessage.body（JS 对象 → [String: Any]）。id 不合规、action 不认识、payload 既不是 null 也不是对象时 nil。
    public static func parse(_ body: Any) -> NativeRequest? {
        guard let d = body as? [String: Any],
              let id = d["id"] as? String, isValidID(id),
              let raw = d["action"] as? String, let action = NativeAction(rawValue: raw) else { return nil }
        var payload: [String: String] = [:]
        switch d["payload"] {
        case nil, is NSNull:
            break
        case let p as [String: Any]:
            for (k, v) in p {
                if let s = v as? String { payload[k] = s }
            }
        default:
            return nil
        }
        return NativeRequest(id: id, action: action, payload: payload)
    }

    /// 回复网页的脚本：`window.tsenNativeReply("<id>", {...})`。id 和 result 都用 JSONSerialization 编（不拼字符串），
    /// result 里只留字符串 / 布尔 / 有限的数字。
    public static func replyScript(id: String, result: [String: Any]) -> String {
        var clean: [String: Any] = [:]
        for (k, v) in result {
            switch v {
            case let s as String: clean[k] = s
            case let b as Bool: clean[k] = b
            case let i as Int: clean[k] = i
            case let x as Double where x.isFinite: clean[k] = x
            default: continue
            }
        }
        let idJSON = json(id) ?? "\"\""
        let resultJSON = json(clean) ?? "{}"
        return "typeof window.tsenNativeReply === \"function\" && window.tsenNativeReply(\(idJSON), \(resultJSON));"
    }

    static func json(_ value: Any) -> String? {
        guard let data = try? JSONSerialization.data(withJSONObject: value, options: [.fragmentsAllowed, .sortedKeys]) else {
            return nil
        }
        return String(decoding: data, as: UTF8.self)
    }

    /// 只接受主框架、而且页面来自窗口里现在装的那个本机网页（正式网页端口或这一次的设置模式端口）的消息。
    public static func accepts(isMainFrame: Bool, scheme: String, host: String, port: Int, allowedPorts: Set<Int>) -> Bool {
        isMainFrame && WebEndpoint.isLocal(scheme: scheme, host: host, port: port, allowedPorts: allowedPorts)
    }
}

/// 同一个动作同时只做一个：第二个直接回 {error: "正在进行"}。
public struct NativeInFlight: Sendable {
    private var running: Set<String> = []

    public init() {}

    /// 能开始时记下并返回 true；已经在做时 false。
    public mutating func begin(_ action: NativeAction) -> Bool {
        running.insert(action.rawValue).inserted
    }

    public mutating func end(_ action: NativeAction) {
        running.remove(action.rawValue)
    }

    public func isRunning(_ action: NativeAction) -> Bool { running.contains(action.rawValue) }
}
