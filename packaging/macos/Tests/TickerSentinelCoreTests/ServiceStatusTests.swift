import Foundation
import Testing
@testable import TickerSentinelCore

@Suite("正在运行的服务监听的端口")
struct ServicePortMemoryTests {
    let ld42 = LaunchdServiceInfo(state: "running", pid: 42, lastExitCode: nil, runs: 1)
    let ld43 = LaunchdServiceInfo(state: "running", pid: 43, lastExitCode: nil, runs: 2)
    let stopped = LaunchdServiceInfo(state: "not running", pid: nil, lastExitCode: 0, runs: 2)

    @Test func keepsTheRunningPortUntilTheServiceRestarts() {
        var mem = ServicePortMemory()
        #expect(mem.port(configured: 8765, launchd: ld42) == 8765)  // 什么都没记：用配置里的
        mem.record(port: 8765, web: WebStatus(running: true, serverPid: 42), launchd: ld42)
        // 设置页把网页端口改成 8766（要重启才生效）：同一个服务进程还在跑，接着探测 8765
        #expect(mem.port(configured: 8766, launchd: ld42) == 8765)
        // 重启过（pid 换了）：用新端口
        #expect(mem.port(configured: 8766, launchd: ld43) == 8766)
        #expect(mem.port(configured: 8766, launchd: nil) == 8766)
        #expect(mem.port(configured: 8766, launchd: stopped) == 8766)
        // 新端口上回答的是新进程：记下新的
        mem.record(port: 8766, web: WebStatus(running: true, serverPid: 43), launchd: ld43)
        #expect(mem.pid == 43 && mem.port == 8766)
        #expect(mem.port(configured: 8766, launchd: ld43) == 8766)
    }

    @Test func recordsOnlyTheServicesOwnWebAndForgetsWhenStopped() {
        var mem = ServicePortMemory()
        // 端口上是单独运行的 tsen web（pid 不是服务的）、或者没回答：不记
        mem.record(port: 8765, web: WebStatus(running: true, serverPid: 99), launchd: ld42)
        mem.record(port: 8765, web: nil, launchd: ld42)
        #expect(mem.pid == nil && mem.port == nil)
        mem.record(port: 8765, web: WebStatus(running: true, serverPid: 42), launchd: ld42)
        #expect(mem.pid == 42)
        // 服务这一轮没回答（重启中）：记住的不动
        mem.record(port: 8766, web: nil, launchd: ld42)
        #expect(mem.port == 8765)
        // 服务停了：清掉
        mem.record(port: 8766, web: nil, launchd: stopped)
        #expect(mem.pid == nil && mem.port == nil)
    }
}

@Suite("服务状态归纳")
struct ServiceStatusTests {
    let ready = AppInfo(version: "0.2.0", home: "/h", initialized: true, web: .init(enabled: true, host: "127.0.0.1", port: 8791))
    let runningLD = LaunchdServiceInfo(state: "running", pid: 42, lastExitCode: nil, runs: 1)

    func state(_ info: AppInfo?, _ ld: LaunchdServiceInfo?, _ web: WebStatus?, since: TimeInterval? = nil, error: String? = nil)
        -> ServiceState {
        ServiceStatus.summarize(ServiceObservation(appInfo: info, appInfoError: error, launchd: ld, web: web, secondsSinceStart: since))
    }

    @Test func kernelUnavailable() {
        #expect(state(nil, nil, nil, error: "找不到 python") == .kernelUnavailable("找不到 python"))
        if case .kernelUnavailable = state(nil, runningLD, nil) {} else { Issue.record("没有 appinfo 时应是内核不可用") }
    }

    @Test func notInitializedAndConfigError() {
        #expect(state(AppInfo(initialized: false), nil, nil) == .notInitialized)
        // 服务没在跑：整页“配置有错”
        #expect(state(AppInfo(home: "/h", initialized: true, configError: "yaml 错"), nil, nil) == .configError("yaml 错"))
        #expect(state(AppInfo(home: "/h", initialized: true, configError: "yaml 错"), LaunchdServiceInfo(state: "not running", lastExitCode: 1),
                      nil) == .configError("yaml 错"))
        #expect(state(AppInfo(home: "/h", initialized: false), LaunchdServiceInfo(state: "not running", lastExitCode: 0), nil)
            == .notInitialized)
    }

    @Test func configErrorWhileRunningKeepsRunningState() {
        // 盯盘在跑时手改配置写错了：tsen run 照旧用旧配置在盯，状态以运行为准（主窗口照常显示网页，只加一条提示）
        let broken = AppInfo(home: "/h", initialized: true, configError: "yaml 错")
        #expect(state(broken, runningLD, WebStatus(running: true)) == .running)
        #expect(state(broken, runningLD, nil, since: 5) == .starting)
        #expect(state(broken, LaunchdServiceInfo(state: "SIGTERMed", pid: 42), nil) == .stopping)
        var external = broken
        external.running = true
        #expect(state(external, nil, nil) == .external)
        // .env 的 TICKERSENTINEL_SETTINGS 指向不存在的文件（initialized 假）但服务在跑：同样以运行为准
        let missing = AppInfo(home: "/h", initialized: false, configError: "找不到配置文件")
        #expect(state(missing, runningLD, WebStatus(running: true)) == .running)
    }

    @Test func stopped() {
        #expect(state(ready, nil, nil) == .stopped)
        // 加载了、正常退出过
        #expect(state(ready, LaunchdServiceInfo(state: "not running", lastExitCode: 0), nil) == .stopped)
    }

    @Test func startingThenStale() {
        #expect(state(ready, runningLD, nil, since: 5) == .starting)
        #expect(state(ready, runningLD, nil, since: nil) == .starting)
        #expect(state(ready, runningLD, nil, since: 89) == .starting)
        #expect(state(ready, runningLD, nil, since: 91) == .stale)  // 等了 90 秒网页还不响应
    }

    @Test func stopping() {
        // launchctl bootout 是异步的：进程收尾时 launchd 显示 SIGTERMed，pid 还在
        let ld = LaunchdServiceInfo(state: "SIGTERMed", pid: 42, runs: 1)
        #expect(ld.isStopping)
        #expect(!ld.isRunning)
        #expect(state(ready, ld, nil) == .stopping)
        #expect(state(ready, ld, WebStatus(running: true)) == .stopping)
        #expect(ServiceState.stopping.serviceActive)
        #expect(!ServiceState.stopping.showsWeb)
    }

    @Test func running() {
        #expect(state(ready, runningLD, WebStatus(mode: "embedded", running: true)) == .running)
    }

    @Test func staleHeartbeat() {
        #expect(state(ready, runningLD, WebStatus(mode: "standalone", running: false)) == .stale)
    }

    @Test func crashing() {
        let crashed = LaunchdServiceInfo(state: "not running", lastExitCode: 1, runs: 3)
        #expect(state(ready, crashed, nil) == .crashing(exitCode: 1))
        // 崩溃后被重新拉起、网页还没起来：仍显示反复崩溃
        let relaunched = LaunchdServiceInfo(state: "running", pid: 7, lastExitCode: 1, runs: 4)
        #expect(state(ready, relaunched, nil, since: 3) == .crashing(exitCode: 1))
        // 拉起来之后网页正常：运行中
        #expect(state(ready, relaunched, WebStatus(running: true)) == .running)
    }

    @Test func externalRunner() {
        var info = ready
        info.running = true
        // 没加载这个 app 的服务，但 run.lock 被持着
        #expect(state(info, nil, WebStatus(running: true)) == .external)
        #expect(state(info, nil, nil) == .external)
        // 加载了，但我们的进程拿不到锁退出了（退出码 1）：是别处在跑，不是崩溃
        #expect(state(info, LaunchdServiceInfo(state: "not running", lastExitCode: 1), nil) == .external)
    }

    @Test func standaloneWebWithoutService() {
        // 这个数据文件夹单独运行的 tsen web（没有 tsen run）：盯盘没在跑，可以启动（以前判成“心跳过期”，三个按钮全灰）
        #expect(state(ready, nil, WebStatus(mode: "standalone", running: false)) == .stopped)
        #expect(state(ready, nil, WebStatus(mode: "standalone", running: false, home: "/h")) == .stopped)
        #expect(ServiceState.stopped.canStart)
    }

    @Test func portTakenByAnotherDataFolder() {
        let foreign = WebStatus(mode: "embedded", running: true, serverPid: 777, home: "/src/tickersentinel")
        // 服务没加载、本 HOME 的 run.lock 也没被持着：端口上是别的数据文件夹的 tsen run（以前判成“在别处运行”，还把它的网页嵌进窗口）
        let s = state(ready, nil, foreign)
        #expect(s == .portConflict(port: 8791, serviceLoaded: false))
        #expect(!s.showsWeb)
        #expect(!s.serviceActive)
        #expect(!s.canStart)
        // 别的数据文件夹单独运行的 tsen web 也一样
        #expect(state(ready, nil, WebStatus(mode: "standalone", running: false, home: "/other")) == .portConflict(port: 8791, serviceLoaded: false))
        // 服务已加载且在跑（它的网页绑不上端口，照样在盯）：不当成自己的网页
        let loaded = state(ready, runningLD, foreign)
        #expect(loaded == .portConflict(port: 8791, serviceLoaded: true))
        #expect(loaded.serviceActive)
        #expect(!loaded.showsWeb)
        // 加载了但没在跑
        #expect(state(ready, LaunchdServiceInfo(state: "not running", lastExitCode: 0), foreign) == .portConflict(port: 8791, serviceLoaded: true))
        // 这个 HOME 的 run.lock 被持着（同一 HOME 的别的 tsen run），端口上却是别的数据文件夹的：也不嵌进窗口
        var held = ready
        held.running = true
        #expect(state(held, nil, foreign) == .portConflict(port: 8791, serviceLoaded: false))
        // 自己的网页照常
        #expect(state(ready, runningLD, WebStatus(running: true, serverPid: 42, home: "/h")) == .running)
    }

    @Test func oldKernelWithoutHomeFallsBackToPid() {
        // 没报 home 的旧内核：服务在跑时比网页进程的 pid 和 launchd 的 pid
        #expect(state(ready, runningLD, WebStatus(running: true, serverPid: 42)) == .running)
        #expect(state(ready, runningLD, WebStatus(running: true, serverPid: 99)) == .portConflict(port: 8791, serviceLoaded: true))
        // 都比不了：当作自己的
        #expect(state(ready, runningLD, WebStatus(running: true)) == .running)
        #expect(ServiceStatus.webIsService(WebStatus(serverPid: 42), launchd: runningLD))
        #expect(!ServiceStatus.webIsService(WebStatus(serverPid: 43), launchd: runningLD))
        #expect(!ServiceStatus.webIsService(WebStatus(), launchd: runningLD))
        #expect(!ServiceStatus.webIsService(WebStatus(serverPid: 42), launchd: nil))
    }

    @Test func serviceForAnotherHome() {
        // 这个 label 的服务指向别的数据文件夹（例如用 --home 打开、正式服务在跑设置里那个）：不显示它的状态和网页
        let other = LaunchdServiceInfo(state: "running", pid: 42, runs: 1, environment: ["TICKERSENTINEL_HOME": "/elsewhere"])
        let s = state(ready, other, WebStatus(running: true, home: "/elsewhere"))
        #expect(s == .otherHome("/elsewhere"))
        #expect(!s.showsWeb)
        #expect(s.serviceActive)
        #expect(!s.canStart)
        // 同一个文件夹：照常
        let same = LaunchdServiceInfo(state: "running", pid: 42, runs: 1, environment: ["TICKERSENTINEL_HOME": "/h"])
        #expect(state(ready, same, WebStatus(running: true, serverPid: 42, home: "/h")) == .running)
    }

    @Test func webDisabledUsesLock() {
        var info = ready
        info.web.enabled = false
        #expect(state(info, runningLD, nil) == .starting)
        info.running = true
        #expect(state(info, runningLD, nil) == .running)
    }

    @Test func flags() {
        #expect(ServiceState.running.showsWeb)
        #expect(ServiceState.stale.showsWeb)
        #expect(!ServiceState.starting.showsWeb)
        #expect(ServiceState.crashing(exitCode: 1).serviceActive)
        #expect(!ServiceState.stopped.serviceActive)
        #expect(ServiceState.running.tone == .green)
        #expect(ServiceState.configError("x").tone == .red)
        let keys = ServiceState.allExamples.map(\.key)
        #expect(Set(keys).count == keys.count)
        #expect(Set(ServiceState.allExamples.map(\.title)).count == keys.count)
        #expect(ServiceState.crashing(exitCode: 1).canStart)
        #expect(!ServiceState.running.canStart)
    }

    @Test func webStatusDecode() throws {
        let json = #"""
        {"mode": "embedded", "mode_name": "tsen run", "running": true, "age_seconds": 12.5,
         "heartbeat": {"at": "2026-12-12T15:04:05.123456+00:00", "pid": 4321}, "segments": []}
        """#
        let s = try #require(WebStatus.decode(Data(json.utf8)))
        #expect(s.serverPid == nil && s.home == nil && s.version == nil && s.executable == nil)  // 旧内核没有这几项
        #expect(s.mode == "embedded")
        #expect(s.running)
        #expect(s.ageSeconds == 12.5)
        #expect(s.pid == 4321)
        let at = try #require(s.heartbeatAt)
        #expect(abs(at.timeIntervalSince1970 - 1797087845.123) < 0.01)
        let none = try #require(WebStatus.decode(Data(#"{"running": false, "heartbeat": null, "age_seconds": null}"#.utf8)))
        #expect(!none.running)
        #expect(none.heartbeatAt == nil)
        #expect(WebStatus.decode(Data("not json".utf8)) == nil)
        let full = try #require(WebStatus.decode(Data(#"""
        {"mode": "embedded", "running": true, "pid": 4321, "home": "/Users/u/Library/Application Support/TickerSentinel",
         "version": "0.2.0", "executable": "16777234:123456", "heartbeat": {"pid": 4321}}
        """#.utf8)))
        #expect(full.serverPid == 4321)
        #expect(full.home == "/Users/u/Library/Application Support/TickerSentinel")
        #expect(full.version == "0.2.0")
        #expect(full.executable == "16777234:123456")
    }

    @Test func serviceFreshness() throws {
        #expect(!ServiceFreshness.isOutdated(serviceExecutable: "1:2", appExecutable: "1:2", serviceVersion: "0.2.0", appVersion: "0.2.0"))
        // app 被换成新版（同一路径上的 python3 换了一个文件），服务还在跑旧的
        #expect(ServiceFreshness.isOutdated(serviceExecutable: "1:2", appExecutable: "1:9", serviceVersion: "0.2.0", appVersion: "0.2.0"))
        #expect(ServiceFreshness.isOutdated(serviceExecutable: nil, appExecutable: nil, serviceVersion: "0.2.0", appVersion: "0.3.0"))
        // 比不了时不报
        #expect(!ServiceFreshness.isOutdated(serviceExecutable: nil, appExecutable: "1:2", serviceVersion: nil, appVersion: "0.3.0"))
        // fileIdentity 跟随软链接，和 web/factory.py 的 executable_id 同一个写法
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("tsen-fresh-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let file = dir.appendingPathComponent("python3.12")
        try Data("x".utf8).write(to: file)
        let link = dir.appendingPathComponent("python3")
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: file)
        let id = try #require(ServiceFreshness.fileIdentity(file.path))
        #expect(ServiceFreshness.fileIdentity(link.path) == id)
        #expect(id.split(separator: ":").count == 2)
        // 换成新文件（拖进新版 app）：身份变了
        try FileManager.default.removeItem(at: file)
        try Data("y".utf8).write(to: file)
        #expect(ServiceFreshness.fileIdentity(link.path) != nil)
        #expect(ServiceFreshness.fileIdentity(dir.appendingPathComponent("nope").path) == nil)
    }

    @Test func crashLoopGuard() {
        var g = CrashLoopGuard()
        let t0 = Date(timeIntervalSince1970: 1_000_000)
        #expect(g.recordCrash(at: t0) == .reload(after: 1))
        #expect(g.recordCrash(at: t0.addingTimeInterval(5)) == .reload(after: 1))
        // 一分钟内第 3 次：不再自动重载，显示占位页
        #expect(g.recordCrash(at: t0.addingTimeInterval(10)) == .giveUp(count: 3))
        #expect(g.recordCrash(at: t0.addingTimeInterval(11)) == .giveUp(count: 4))
        // 用户点了重试：重新计数
        g.reset()
        #expect(g.recordCrash(at: t0.addingTimeInterval(12)) == .reload(after: 1))
        // 隔得够久的崩溃不累计
        var h = CrashLoopGuard()
        _ = h.recordCrash(at: t0)
        _ = h.recordCrash(at: t0.addingTimeInterval(30))
        #expect(h.recordCrash(at: t0.addingTimeInterval(95)) == .reload(after: 1))
    }

    @Test func isoDates() {
        #expect(WebStatus.parseISODate("2026-12-12T15:04:05+00:00") != nil)
        #expect(WebStatus.parseISODate("2026-12-12T15:04:05.5Z") != nil)
        #expect(WebStatus.parseISODate("nope") == nil)
    }

    @Test func relativeTime() {
        let saved = Localization.language
        defer { Localization.language = saved }
        Localization.language = .zh
        #expect(RelativeTime.describe(seconds: 12) == "12 秒前")
        #expect(RelativeTime.describe(seconds: 125) == "2 分钟前")
        #expect(RelativeTime.describe(seconds: 7300) == "2 小时前")
        #expect(RelativeTime.describe(seconds: -3) == "0 秒前")
        Localization.language = .en
        #expect(RelativeTime.describe(seconds: 12) == "12 s ago")
        #expect(RelativeTime.describe(seconds: 90000) == "1 d ago")
    }
}
