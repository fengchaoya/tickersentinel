import Foundation
import Testing
@testable import TickerSentinelCore

@Suite("设置模式网页的 ready 行")
struct SetupReadyLineTests {
    @Test func parsesReady() {
        let line = #"{"event":"ready","port":54321,"pid":12345,"url":"http://127.0.0.1:54321/setup"}"#
        #expect(SetupReadyLine.parse(line) == .ready(port: 54321, pid: 12345, url: URL(string: "http://127.0.0.1:54321/setup")!))
        // 前后有空白、换行也认
        #expect(SetupReadyLine.parse("  " + line + "\n") != nil)
    }

    @Test func parsesError() {
        #expect(SetupReadyLine.parse(#"{"event":"error","error":"port in use"}"#) == .error("port in use"))
        // 没写原因：给一句通用的
        if case .error(let msg)? = SetupReadyLine.parse(#"{"event":"error"}"#) {
            #expect(!msg.isEmpty)
        } else {
            Issue.record("error 行没写原因时也应是 .error")
        }
    }

    @Test func rejectsBadReadyLines() {
        let bad = [
            #"{"event":"ready","port":54321,"pid":12345,"url":"http://evil.example:54321/setup"}"#,  // 别的主机
            #"{"event":"ready","port":54321,"pid":12345,"url":"http://localhost:54321/setup"}"#,  // 只认 127.0.0.1
            #"{"event":"ready","port":54321,"pid":12345,"url":"https://127.0.0.1:54321/setup"}"#,  // 不是 http
            #"{"event":"ready","port":54321,"pid":12345,"url":"http://127.0.0.1:8765/setup"}"#,  // 端口对不上
            #"{"event":"ready","port":54321,"pid":12345,"url":"http://127.0.0.1/setup"}"#,  // 没写端口
            #"{"event":"ready","port":54321,"pid":12345,"url":"http://u:p@127.0.0.1:54321/setup"}"#,  // 带用户名
            #"{"event":"ready","port":0,"pid":12345,"url":"http://127.0.0.1:0/setup"}"#,
            #"{"event":"ready","port":70000,"pid":12345,"url":"http://127.0.0.1:70000/setup"}"#,
            #"{"event":"ready","port":"54321","pid":12345,"url":"http://127.0.0.1:54321/setup"}"#,  // 端口是字符串
            #"{"event":"ready","port":54321,"url":"http://127.0.0.1:54321/setup"}"#,  // 没有 pid
            #"{"event":"ready","port":54321,"pid":0,"url":"http://127.0.0.1:54321/setup"}"#,
            #"{"event":"ready","port":54321,"pid":true,"url":"http://127.0.0.1:54321/setup"}"#,
            #"{"event":"ready","port":54321,"pid":12345}"#,  // 没有 url
        ]
        for line in bad { #expect(SetupReadyLine.parse(line) == nil, "\(line)") }
    }

    @Test func rejectsGarbage() {
        for line in ["", "hello", "Traceback (most recent call last):", "[1,2]", #"{"event":"started"}"#, #"{"port":1}"#,
                     #"{"event":"ready""#] {
            #expect(SetupReadyLine.parse(line) == nil, "\(line)")
        }
    }
}

@Suite("主窗口显示什么")
struct WindowRouteTests {
    func d(_ state: ServiceState, setup: SetupStatus = .done, settings: Bool = false, repair: Bool = false, install: Bool = false,
           pending: String? = nil, broken: Bool = false, hold: Bool = false) -> WindowRoute {
        WindowRoute.decide(state: state, setup: setup, wantsSettings: settings, wantsRepair: repair, installProblem: install,
                           pendingSetupPath: pending, configBroken: broken, holdServiceWeb: hold)
    }

    @Test func installProblemWins() {
        for s in ServiceState.allExamples {
            #expect(d(s, setup: .pending, settings: true, repair: true, install: true) == .installProblem)
        }
    }

    @Test func kernelUnavailableAndNotInitializedAreNative() {
        for s: ServiceState in [.kernelUnavailable("x"), .notInitialized] {
            #expect(d(s) == .native(s))
            #expect(d(s, setup: .pending, settings: true, repair: true) == .native(s))
        }
    }

    @Test func webStatesShowServiceWeb() {
        for s: ServiceState in [.running, .stale, .external] {
            #expect(d(s) == .serviceWeb(path: nil))
            #expect(d(s, settings: true) == .serviceWeb(path: "/settings"))
            // 向导没走完也照样显示正式网页（服务已经在跑）
            #expect(d(s, setup: .pending) == .serviceWeb(path: nil))
            // 修复…：临时装设置模式网页的修复页（比“盯盘设置”优先）
            #expect(d(s, settings: true, repair: true) == .setupWeb(path: "/setup/repair"))
        }
    }

    @Test func configErrorGoesToRepair() {
        #expect(d(.configError("bad yaml")) == .setupWeb(path: "/setup/repair"))
        #expect(d(.configError("bad yaml"), setup: .pending, settings: true) == .setupWeb(path: "/setup/repair"))
    }

    @Test func portConflictGoesToAdvancedSettings() {
        #expect(d(.portConflict(port: 8765, serviceLoaded: false)) == .setupWeb(path: "/settings#advanced"))
        #expect(d(.portConflict(port: 8765, serviceLoaded: true), settings: true) == .setupWeb(path: "/settings#advanced"))
    }

    @Test func stoppedDependsOnSetup() {
        #expect(d(.stopped, setup: .pending) == .setupWeb(path: "/setup"))
        #expect(d(.stopped, setup: .done) == .native(.stopped))
        #expect(d(.stopped, setup: .done, settings: true) == .setupWeb(path: "/settings"))
        // 导入之后的一次性起始页
        #expect(d(.stopped, setup: .done, pending: "/setup#finish") == .setupWeb(path: "/setup#finish"))
        #expect(d(.stopped, setup: .pending, pending: "/setup#finish") == .setupWeb(path: "/setup#finish"))
        // 修复只在服务跑着时有意义
        #expect(d(.stopped, repair: true) == .native(.stopped))
    }

    @Test func transitionalStatesStayNative() {
        for s: ServiceState in [.starting, .stopping, .crashing(exitCode: 1), .otherHome("/x")] {
            #expect(d(s) == .native(s))
            #expect(d(s, setup: .pending, settings: true, repair: true, pending: "/setup#finish") == .native(s))
        }
    }

    @Test func brokenConfigWhileKeepAliveRelaunchesStaysOnRepair() {
        // 服务加载着、配置坏了：KeepAlive 反复拉起，状态在 configError / crashing / starting 之间切，窗口一直是修复页（不来回换、不重起设置模式进程）
        let repair = WindowRoute.setupWeb(path: "/setup/repair")
        for s: ServiceState in [.configError("bad"), .crashing(exitCode: 1), .crashing(exitCode: nil), .starting] {
            #expect(d(s, broken: true) == repair, "\(s)")
            #expect(d(s, settings: true, broken: true) == repair, "\(s)")
        }
        // 正在停止、在别的数据文件夹运行：照旧原生页
        #expect(d(.stopping, broken: true) == .native(.stopping))
        #expect(d(.otherHome("/x"), broken: true) == .native(.otherHome("/x")))
        // 服务真在跑（旧配置）：照常正式网页，点了“修复…”才是修复页
        #expect(d(.running, broken: true) == .serviceWeb(path: nil))
        #expect(d(.running, repair: true, broken: true) == repair)
        // 配置读得通时崩溃：原生的“反复崩溃”页
        #expect(d(.crashing(exitCode: 1)) == .native(.crashing(exitCode: 1)))
    }

    @Test func webRestartHoldsServiceWeb() {
        // 网页发起的重启进行中 / 刚成功：过渡状态仍装正式网页（不 reset WKWebView），path 为 nil（不强制导航）
        for s: ServiceState in [.stopping, .stopped, .starting, .crashing(exitCode: 1), .crashing(exitCode: nil)] {
            #expect(d(s, hold: true) == .serviceWeb(path: nil), "\(s)")
            #expect(d(s, setup: .pending, settings: true, hold: true) == .serviceWeb(path: nil), "\(s)")
        }
        #expect(d(.running, hold: true) == .serviceWeb(path: nil))
        // 配置坏了导致崩溃：修复页优先
        #expect(d(.crashing(exitCode: 1), broken: true, hold: true) == .setupWeb(path: "/setup/repair"))
        // 和服务无关的状态不受影响
        #expect(d(.configError("x"), hold: true) == .setupWeb(path: "/setup/repair"))
        #expect(d(.notInitialized, hold: true) == .native(.notInitialized))
        #expect(d(.otherHome("/x"), hold: true) == .native(.otherHome("/x")))
        #expect(d(.portConflict(port: 8765, serviceLoaded: true), hold: true) == .setupWeb(path: "/settings#advanced"))
        #expect(d(.running, install: true, hold: true) == .installProblem)
    }

    @Test func stickyKeepsSetupWebButNotDuringWebStart() {
        let setup = WindowRoute.setupWeb(path: "/setup")
        let stopped = WindowRoute.native(.stopped)
        // 平时：向导点了完成 / 跳过后落到“已停止”→ 留在设置模式网页（当作 wantsSettings）
        #expect(WindowRoute.stick(current: setup, next: stopped, sticky: true, webStartPending: false) == .keepSettings)
        // 网页刚要求启动、轮询看到的还是“已停止”：原样不动，不置 wantsSettings（否则服务起来后落到 /settings 而不是总览）
        #expect(WindowRoute.stick(current: setup, next: stopped, sticky: true, webStartPending: true) == .keepCurrent)
        #expect(WindowRoute.stick(current: .setupWeb(path: "/setup#finish"), next: stopped, sticky: true, webStartPending: true)
            == .keepCurrent)
        // 用户自己的操作（sticky = false）、不是从设置模式网页来、下一步不是“已停止”：照 decide
        #expect(WindowRoute.stick(current: setup, next: stopped, sticky: false, webStartPending: false) == .none)
        #expect(WindowRoute.stick(current: .serviceWeb(path: nil), next: stopped, sticky: true, webStartPending: false) == .none)
        #expect(WindowRoute.stick(current: setup, next: .native(.starting), sticky: true, webStartPending: true) == .none)
        #expect(WindowRoute.stick(current: setup, next: .serviceWeb(path: nil), sticky: true, webStartPending: false) == .none)
    }

    @Test func webStartThenRefreshLandsOnOverview() {
        // 复现：向导最后一步网页发起启动，wantsSettings 已清掉；m.start() 进行中一轮轮询刷新出“已停止”
        var route = WindowRoute.setupWeb(path: "/setup")
        var wantsSettings = false
        func refresh(_ state: ServiceState, webStartPending: Bool) {
            var next = d(state, settings: wantsSettings)
            switch WindowRoute.stick(current: route, next: next, sticky: true, webStartPending: webStartPending) {
            case .none: break
            case .keepSettings: wantsSettings = true; next = d(state, settings: wantsSettings)
            case .keepCurrent: next = route
            }
            route = next
        }
        refresh(.stopped, webStartPending: true)
        #expect(route == .setupWeb(path: "/setup"))
        #expect(!wantsSettings)
        refresh(.starting, webStartPending: true)
        #expect(route == .native(.starting))
        refresh(.running, webStartPending: false)
        #expect(route == .serviceWeb(path: nil))  // 总览，不是 /settings
    }

    @Test func everyStateHasARoute() {
        // 每个状态都有落点，而且只在服务没在跑时才起设置模式网页（running 的修复页除外）
        for s in ServiceState.allExamples {
            let r = d(s)
            if r.isSetupWeb { #expect(!s.showsWeb) }
            if r.isServiceWeb { #expect(s.showsWeb) }
        }
    }

    @Test func navigatesOnlyIntoThePendingWizard() {
        // 端口改好了 / 从盯盘设置变成向导没走完：跳进向导
        #expect(WindowRoute.shouldNavigate(fromPath: "/settings#advanced", toPath: "/setup"))
        #expect(WindowRoute.shouldNavigate(fromPath: "/settings", toPath: "/setup"))
        #expect(WindowRoute.shouldNavigate(fromPath: nil, toPath: "/setup"))
        // 已经在向导 / 修复页里：不跳（修复页自己跳）
        #expect(!WindowRoute.shouldNavigate(fromPath: "/setup/repair", toPath: "/setup"))
        #expect(!WindowRoute.shouldNavigate(fromPath: "/setup#finish", toPath: "/setup"))
        #expect(!WindowRoute.shouldNavigate(fromPath: "/setup", toPath: "/setup"))
        // 向导点了完成 / 跳过（setup 变成 done，外壳留在设置页）、导入后的起始页用过了：不跳
        #expect(!WindowRoute.shouldNavigate(fromPath: "/setup", toPath: "/settings"))
        #expect(!WindowRoute.shouldNavigate(fromPath: "/setup#finish", toPath: "/settings"))
        #expect(!WindowRoute.shouldNavigate(fromPath: "/settings#advanced", toPath: "/settings"))
        #expect(!WindowRoute.shouldNavigate(fromPath: "/setup/repair", toPath: "/settings"))
        // “/setupx” 不算向导里的页面
        #expect(WindowRoute.shouldNavigate(fromPath: "/setupx", toPath: "/setup"))
        #expect(WindowRoute.setupWeb(path: "/setup").setupPagePath == "/setup")
        #expect(WindowRoute.serviceWeb(path: nil).setupPagePath == nil)
    }

    @Test func urlJoinsPathAndFragment() {
        let base = URL(string: "http://127.0.0.1:54321/")!
        #expect(WindowRoute.url(base: base, path: nil).absoluteString == "http://127.0.0.1:54321/")
        #expect(WindowRoute.url(base: base, path: "/setup").absoluteString == "http://127.0.0.1:54321/setup")
        #expect(WindowRoute.url(base: base, path: "/settings#advanced").absoluteString == "http://127.0.0.1:54321/settings#advanced")
        #expect(WindowRoute.url(base: base, path: "/setup#finish").fragment == "finish")
        #expect(WindowRoute.url(base: base, path: "").absoluteString == "http://127.0.0.1:54321/")
    }
}

@Suite("网页 ↔ 外壳的桥")
struct NativeBridgeTests {
    @Test func parsesValidRequests() {
        #expect(NativeBridge.parse(["id": "n1", "action": "start", "payload": [String: Any]()])
                == NativeRequest(id: "n1", action: .start))
        #expect(NativeBridge.parse(["id": "n2", "action": "restart"]) == NativeRequest(id: "n2", action: .restart))
        #expect(NativeBridge.parse(["id": "n3", "action": "openDataFolder", "payload": NSNull()])
                == NativeRequest(id: "n3", action: .openDataFolder))
        #expect(NativeBridge.parse(["id": "a_B-9", "action": "openDataFolder", "payload": ["sub": "config", "n": 1]])
                == NativeRequest(id: "a_B-9", action: .openDataFolder, payload: ["sub": "config"]))
        #expect(NativeBridge.parse(["id": "x", "action": "chooseFolder"])?.action == .chooseFolder)
        #expect(NativeBridge.parse(["id": "x", "action": "dragWindow", "payload": NSNull()])?.action == .dragWindow)
        #expect(NativeBridge.parse(["id": "x", "action": "syncWindow", "payload": ["theme": "dark"]])?.payload == ["theme": "dark"])
        let menu = NativeBridge.parse(["id": "x", "action": "showMenu", "payload": ["left": "12.5", "top": "700"]])
        #expect(menu == NativeRequest(id: "x", action: .showMenu, payload: ["left": "12.5", "top": "700"]))
        // 停止盯盘不开给网页：只能由用户在弹出的原生菜单里点
        #expect(NativeBridge.parse(["id": "x", "action": "stop"]) == nil)
    }

    @Test func rejectsMalformedBodies() {
        let bad: [Any] = [
            "start", 42, NSNull(), ["start"],
            [String: Any](),
            ["action": "start"],  // 没有 id
            ["id": "n1"],  // 没有 action
            ["id": 1, "action": "start"],
            ["id": "n1", "action": 1],
            ["id": "n1", "action": "start", "payload": "x"],  // payload 不是对象
            ["id": "n1", "action": "start", "payload": [1, 2]],
        ]
        for b in bad { #expect(NativeBridge.parse(b) == nil, "\(b)") }
    }

    @Test func rejectsUnknownActions() {
        for a in ["stop", "Start", "eval", "", "openDataFolder ", "quit"] {
            #expect(NativeBridge.parse(["id": "n1", "action": a]) == nil, "\(a)")
        }
    }

    @Test func rejectsInjectedIDs() {
        let ids = ["", "n\"1", "n1\"); alert(1); (\"", "n\n1", "</script>", "n 1", "n'1", "n\\1", "ñ1", "n1;",
                   String(repeating: "a", count: 65)]
        for id in ids { #expect(NativeBridge.parse(["id": id, "action": "start"]) == nil, "\(id)") }
        #expect(NativeBridge.isValidID(String(repeating: "a", count: 64)))
    }

    @Test func replyScriptEncodesJSON() {
        let js = NativeBridge.replyScript(id: "n7", result: ["ok": true])
        #expect(js == #"typeof window.tsenNativeReply === "function" && window.tsenNativeReply("n7", {"ok":true});"#)
        let err = NativeBridge.replyScript(id: "n8", result: ["error": "配置有错：\"x\"\n</script>"])
        #expect(err.contains(#"\"x\""#))
        #expect(err.contains(#"\n"#))
        #expect(!err.contains("</script>"))  // JSONSerialization 把 / 转义成 \/
        #expect(!err.contains("\n"))  // 真正的换行一个都没有
    }

    @Test func replyScriptEscapesHostileIDs() {
        // id 在 parse 时就挡掉了；replyScript 本身也不拼字符串
        let js = NativeBridge.replyScript(id: "a\");alert(1);//", result: [:])
        #expect(js.contains(#""a\");alert(1);\/\/""#))
        #expect(js.hasSuffix(", {});"))
    }

    @Test func replyScriptKeepsOnlySimpleValues() {
        let js = NativeBridge.replyScript(id: "n1", result: ["path": "/tmp/x", "cancelled": false, "n": 3, "x": 1.5,
                                                             "inf": Double.infinity, "obj": ["a": 1], "arr": [1], "date": Date()])
        #expect(js.contains(#""path":"\/tmp\/x""#))
        #expect(js.contains(#""cancelled":false"#))
        #expect(js.contains(#""n":3"#))
        #expect(js.contains(#""x":1.5"#))
        for k in ["inf", "obj", "arr", "date"] { #expect(!js.contains("\"\(k)\""), "\(k)") }
    }

    @Test func acceptsOnlyMainFrameOnCurrentEndpoint() {
        let ports: Set<Int> = [54321]
        #expect(NativeBridge.accepts(isMainFrame: true, scheme: "http", host: "127.0.0.1", port: 54321, allowedPorts: ports))
        #expect(NativeBridge.accepts(isMainFrame: true, scheme: "http", host: "localhost", port: 54321, allowedPorts: ports))
        #expect(!NativeBridge.accepts(isMainFrame: false, scheme: "http", host: "127.0.0.1", port: 54321, allowedPorts: ports))
        #expect(!NativeBridge.accepts(isMainFrame: true, scheme: "https", host: "127.0.0.1", port: 54321, allowedPorts: ports))
        #expect(!NativeBridge.accepts(isMainFrame: true, scheme: "http", host: "evil.example", port: 54321, allowedPorts: ports))
        #expect(!NativeBridge.accepts(isMainFrame: true, scheme: "http", host: "127.0.0.1", port: 8765, allowedPorts: ports))
        #expect(!NativeBridge.accepts(isMainFrame: true, scheme: "http", host: "127.0.0.1", port: 54321, allowedPorts: []))
        // WKSecurityOrigin 没写端口时是 0 = http 的 80
        #expect(NativeBridge.accepts(isMainFrame: true, scheme: "http", host: "127.0.0.1", port: 0, allowedPorts: [80]))
    }

    @Test func inFlightBlocksSameAction() {
        var f = NativeInFlight()
        let first = f.begin(.start), second = f.begin(.start), other = f.begin(.restart)
        #expect(first)
        #expect(!second)
        #expect(other)  // 别的动作不受影响
        #expect(f.isRunning(.start))
        f.end(.start)
        #expect(!f.isRunning(.start))
        let again = f.begin(.start)
        #expect(again)
    }
}

@Suite("网页端点：允许的端口集合")
struct WebEndpointPortSetTests {
    @Test func allowsOnlyCurrentPorts() {
        func c(_ s: String, _ ports: Set<Int>) -> WebEndpoint.Navigation { WebEndpoint.classify(URL(string: s)!, allowedPorts: ports) }
        #expect(c("http://127.0.0.1:54321/setup", [54321]) == .allow)
        #expect(c("http://localhost:54321/settings#advanced", [54321]) == .allow)
        #expect(c("http://[::1]:54321/", [54321]) == .allow)
        // 设置模式进程换了端口：旧端口交给浏览器
        #expect(c("http://127.0.0.1:54321/setup", [60000]) == .openExternally)
        #expect(c("http://127.0.0.1:8765/", [54321]) == .openExternally)
        #expect(c("http://127.0.0.1:8765/", [8765, 54321]) == .allow)
        // 什么都没装：本机也不放
        #expect(c("http://127.0.0.1:8765/", []) == .openExternally)
        #expect(c("https://example.com/", [54321]) == .openExternally)
        #expect(c("javascript:alert(1)", [54321]) == .ignore)
        // 单端口的旧接口和集合版一致
        #expect(WebEndpoint.classify(URL(string: "http://127.0.0.1:8791/")!, port: 8791) == .allow)
    }
}

@Suite("appinfo 的 setup 字段")
struct AppInfoSetupTests {
    @Test func parsesSetup() throws {
        #expect(try AppInfo.decode(#"{"schema":1,"initialized":true,"setup":"pending"}"#).setup == .pending)
        #expect(try AppInfo.decode(#"{"schema":1,"initialized":true,"setup":"done"}"#).setup == .done)
        // 缺省、认不出、类型不对：当 done（旧内核没有这个字段）
        #expect(try AppInfo.decode(#"{"schema":1,"initialized":true}"#).setup == .done)
        #expect(try AppInfo.decode(#"{"schema":1,"setup":"weird"}"#).setup == .done)
        #expect(try AppInfo.decode(#"{"schema":1,"setup":true}"#).setup == .done)
        #expect(try AppInfo.decode(#"{"schema":1,"setup":null}"#).setup == .done)
        #expect(AppInfo().setup == .done)
    }
}

@Suite("网页发起重启时稳住正式网页")
struct ServiceWebHoldTests {
    let t0 = Date(timeIntervalSince1970: 1_000_000)

    @Test func activeWhileActingAndUntilServiceReturns() {
        var h = ServiceWebHold()
        #expect(!h.isActive)
        h.begin(pid: 100)
        #expect(h.isActive)
        // 动作进行中：怎么刷新都不解除（旧进程还在跑、超时都不算）
        h.update(state: .running, webPid: 200, now: t0.addingTimeInterval(1000))
        #expect(h.isActive)
        h.finished(ok: true, now: t0)
        #expect(h.isActive)
        // 还是旧进程在回答：继续
        h.update(state: .running, webPid: 100, now: t0.addingTimeInterval(1))
        #expect(h.isActive)
        h.update(state: .starting, webPid: nil, now: t0.addingTimeInterval(2))
        #expect(h.isActive)
        // 新进程回来了：解除
        h.update(state: .running, webPid: 200, now: t0.addingTimeInterval(3))
        #expect(!h.isActive)
    }

    @Test func expiresAfterWindow() {
        var h = ServiceWebHold()
        h.begin(pid: nil)  // 旧内核没报 pid：只能靠超时
        h.finished(ok: true, now: t0)
        h.update(state: .running, webPid: 300, now: t0.addingTimeInterval(10))
        #expect(h.isActive)
        h.update(state: .crashing(exitCode: 1), webPid: nil, now: t0.addingTimeInterval(ServiceWebHold.window))
        #expect(!h.isActive)
    }

    @Test func failureAndCancelRelease() {
        var h = ServiceWebHold()
        h.begin(pid: 1)
        h.finished(ok: false, now: t0)
        #expect(!h.isActive)
        h.begin(pid: 1)
        h.cancel()
        #expect(!h.isActive)
        #expect(h == ServiceWebHold())
    }
}

@Suite struct WindowChromeTests {
    @Test func scriptSetsVariables() {
        let s = WindowChrome(height: 27.5, width: 78).script
        #expect(s.contains(#"h.dataset.chrome = "inline""#))
        #expect(s.contains(#""--titlebar-h", "28px""#))
        #expect(s.contains(#""--titlebar-w", "78px""#))
    }

    @Test func noTitlebarNeedsNoRoom() {
        // 全屏、或者上面有原生提示条：高度 0，宽度也不用让
        #expect(WindowChrome(height: 0, width: 78) == WindowChrome())
        #expect(WindowChrome(height: -3, width: 78) == WindowChrome())
        #expect(WindowChrome(height: .nan, width: .infinity) == WindowChrome())
        #expect(WindowChrome(height: 28, width: -1).width == 0)
    }
}
