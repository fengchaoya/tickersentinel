import Foundation
import Testing
@testable import TickerSentinelCore

@Suite("LaunchAgent plist")
struct LaunchAgentTests {
    let spec = LaunchAgentSpec(label: "io.github.fengchaoya.tickersentinel.test", python: "/Apps/T.app/Contents/Resources/python/bin/python3",
                               home: "/Users/u/Library/Application Support/TickerSentinel")

    @Test func everyKeyOfSection41() throws {
        let d = spec.dictionary
        #expect(Set(d.keys) == ["Label", "ProgramArguments", "EnvironmentVariables", "WorkingDirectory", "RunAtLoad", "KeepAlive",
                                "ThrottleInterval", "ExitTimeOut", "StandardOutPath", "StandardErrorPath", "ProcessType"])
        #expect(d["Label"] as? String == "io.github.fengchaoya.tickersentinel.test")
        #expect(d["ProgramArguments"] as? [String] == [
            "/usr/bin/caffeinate", "-is", "/Apps/T.app/Contents/Resources/python/bin/python3", "-m", "tickersentinel", "run",
            "--log-file", "/Users/u/Library/Application Support/TickerSentinel/logs/tsen.log",
        ])
        let env = try #require(d["EnvironmentVariables"] as? [String: String])
        #expect(env == [
            "TICKERSENTINEL_HOME": "/Users/u/Library/Application Support/TickerSentinel",
            "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1", "TICKERSENTINEL_LAUNCHED_BY": "app",
            // 不加载用户 site-packages（pip install --user 的包会遮住 app 锁定的依赖）、数据文件夹（工作目录）不进 sys.path
            "PYTHONNOUSERSITE": "1", "PYTHONSAFEPATH": "1",
        ])
        #expect(d["WorkingDirectory"] as? String == "/Users/u/Library/Application Support/TickerSentinel")
        #expect(d["RunAtLoad"] as? Bool == true)
        #expect(d["KeepAlive"] as? [String: Bool] == ["SuccessfulExit": false])
        #expect(d["ThrottleInterval"] as? Int == 30)
        #expect(d["ExitTimeOut"] as? Int == 90)
        #expect(d["StandardOutPath"] as? String == "/Users/u/Library/Application Support/TickerSentinel/logs/launchd.log")
        #expect(d["StandardErrorPath"] as? String == d["StandardOutPath"] as? String)
        #expect(d["ProcessType"] as? String == "Interactive")
    }

    @Test func withoutCaffeinate() {
        var s = spec
        s.preventSleep = false
        #expect(s.programArguments.first == "/Apps/T.app/Contents/Resources/python/bin/python3")
        #expect(!s.programArguments.contains("/usr/bin/caffeinate"))
    }

    @Test func devPythonPathGoesIntoEnvironment() {
        var s = spec
        s.extraEnvironment = ["PYTHONPATH": "/w/src", "TICKERSENTINEL_HOME": "/should/be/overridden"]
        #expect(s.environment["PYTHONPATH"] == "/w/src")
        #expect(s.environment["TICKERSENTINEL_HOME"] == spec.home)
    }

    @Test func xmlRoundTripAndMatches() throws {
        let data = try spec.xmlData()
        let text = String(decoding: data, as: UTF8.self)
        #expect(text.contains("<key>KeepAlive</key>"))
        #expect(text.contains("<string>Interactive</string>"))
        let back = try PropertyListSerialization.propertyList(from: data, options: [], format: nil) as? [String: Any]
        #expect(back?["ExitTimeOut"] as? Int == 90)
        #expect(spec.matches(plistData: data))
        var other = spec
        other.preventSleep = false
        #expect(!other.matches(plistData: data))
        var moved = spec
        moved.python = "/Applications/TickerSentinel.app/Contents/Resources/python/bin/python3"
        #expect(!moved.matches(plistData: data))
        #expect(!spec.matches(plistData: Data("garbage".utf8)))
    }

    @Test func labels() throws {
        #expect(try LaunchAgent.label(environment: [:]) == "io.github.fengchaoya.tickersentinel.monitor")
        #expect(try LaunchAgent.label(environment: ["TSEN_LAUNCHD_LABEL": "io.github.fengchaoya.tickersentinel.test"])
            == "io.github.fengchaoya.tickersentinel.test")
        // 设了但不合法（会拼进文件名 / 服务路径）：报错，绝不悄悄退回正式 label
        #expect(throws: LaunchAgent.InvalidLabel.self) { try LaunchAgent.label(environment: ["TSEN_LAUNCHD_LABEL": "../evil"]) }
        #expect(throws: LaunchAgent.InvalidLabel.self) { try LaunchAgent.label(environment: ["TSEN_LAUNCHD_LABEL": ""]) }
        #expect(!LaunchAgent.isValidLabel("a/b"))
        #expect(!LaunchAgent.isValidLabel(""))
        #expect(!LaunchAgent.isValidLabel(".hidden"))
        #expect(!LaunchAgent.isValidLabel("中文"))
        #expect(LaunchAgent.isValidLabel("a.b-c_d9"))
        #expect(LaunchAgent.serviceTarget(uid: 501, label: "x.y") == "gui/501/x.y")
        #expect(LaunchAgent.domain(uid: 501) == "gui/501")
        #expect(LaunchAgent.plistURL(label: "x.y", userHome: URL(fileURLWithPath: "/Users/u")).path
            == "/Users/u/Library/LaunchAgents/x.y.plist")
    }

    @Test func homeOverrideNeverTouchesOfficialLabel() {
        // --home 只管这一次：用正式 label 时拒绝启动 / 停止 / 重启（会把常驻服务改成指向临时目录，或停掉正式那个）
        #expect(LaunchAgent.overrideRefusal(homeOverridden: true, label: LaunchAgent.defaultLabel) != nil)
        #expect(LaunchAgent.overrideRefusal(homeOverridden: true, label: "io.github.fengchaoya.tickersentinel.test") == nil)
        #expect(LaunchAgent.overrideRefusal(homeOverridden: false, label: LaunchAgent.defaultLabel) == nil)
    }

    @Test func processEnvironmentStripsInterference() {
        let inherited = ["PATH": "/usr/bin", "PYTHONPATH": "/evil", "PYTHONHOME": "/x", "TICKERSENTINEL_SETTINGS": "a.yaml",
                         "TICKERSENTINEL_HOME": "/other", "TSEN_LAUNCHD_LABEL": "keep", "PYTHONUSERBASE": "/ub", "PYTHONSTARTUP": "/s.py",
                         "VIRTUAL_ENV": "/venv", "PYTHONNOUSERSITE": "", "PYTHONSAFEPATH": ""]
        let env = KernelEnvironment.forProcess(inherited: inherited, home: "/h", devPythonPath: nil)
        #expect(env["PATH"] == "/usr/bin")
        #expect(env["PYTHONPATH"] == nil)
        #expect(env["PYTHONHOME"] == nil)
        #expect(env["TICKERSENTINEL_SETTINGS"] == nil)
        #expect(env["TICKERSENTINEL_HOME"] == "/h")
        #expect(env["PYTHONIOENCODING"] == "utf-8")
        #expect(env["PYTHONUNBUFFERED"] == "1")
        #expect(env["PYTHONDONTWRITEBYTECODE"] == "1")
        #expect(env["TSEN_LAUNCHD_LABEL"] == "keep")
        for k in ["PYTHONUSERBASE", "PYTHONSTARTUP", "VIRTUAL_ENV"] { #expect(env[k] == nil, "\(k)") }
        #expect(env["PYTHONNOUSERSITE"] == "1")
        #expect(env["PYTHONSAFEPATH"] == "1")
        let dev = KernelEnvironment.forProcess(inherited: inherited, home: "/h", devPythonPath: "/w/src")
        #expect(dev["PYTHONPATH"] == "/w/src")
    }
}

@Suite("launchctl print")
struct LaunchctlPrintTests {
    static let running = """
    gui/501/io.github.fengchaoya.tickersentinel.test = {
    \tactive count = 1
    \tpath = /Users/u/Library/LaunchAgents/io.github.fengchaoya.tickersentinel.test.plist
    \ttype = LaunchAgent
    \tstate = running

    \tprogram = /usr/bin/caffeinate
    \targuments = {
    \t\t/usr/bin/caffeinate
    \t\t-is
    \t}

    \tenvironment = {
    \t\tstate = bogus
    \t\tPYTHONUNBUFFERED => 1
    \t\tTICKERSENTINEL_HOME => /Users/u/Library/Application Support/TickerSentinel
    \t}

    \tinherited environment = {
    \t\tTICKERSENTINEL_HOME => /inherited
    \t}

    \tendpoints = {
    \t\t"x" = {
    \t\t\tport = 0x1
    \t\t\tstate = inner
    \t\t}
    \t}

    \truns = 2
    \tpid = 12345
    \timmediate reason = speculative
    \tforks = 0
    \texecs = 1
    \tinitialized = 1
    \ttrampolined = 1
    \tstarted suspended = 0
    \tproxy started suspended = 0
    \tlast exit code = 1
    \tlast terminating signal = Terminated: 15
    }
    """

    @Test func parsesTopLevelOnly() {
        let info = LaunchdServiceInfo.parse(Self.running)
        #expect(info.state == "running")
        #expect(info.pid == 12345)
        #expect(info.runs == 2)
        #expect(info.lastExitCode == 1)
        #expect(info.lastTerminatingSignal == "Terminated: 15")
        #expect(info.path == "/Users/u/Library/LaunchAgents/io.github.fengchaoya.tickersentinel.test.plist")
        #expect(info.isRunning)
        #expect(info.lastExitFailed)
        // 第一层的 environment 块（plist 的 EnvironmentVariables）：服务用的数据文件夹
        #expect(info.environment["PYTHONUNBUFFERED"] == "1")
        #expect(info.home == "/Users/u/Library/Application Support/TickerSentinel")
        #expect(info.environment["state"] == nil)
    }

    @Test func neverExited() {
        let text = "gui/501/x = {\n\tstate = not running\n\truns = 0\n\tlast exit code = (never exited)\n}\n"
        let info = LaunchdServiceInfo.parse(text)
        #expect(info.state == "not running")
        #expect(info.pid == nil)
        #expect(info.lastExitCode == nil)
        #expect(!info.isRunning)
        #expect(!info.lastExitFailed)
    }

    @Test func exitCodeWithDescription() {
        let info = LaunchdServiceInfo.parse("gui/501/x = {\n\tstate = not running\n\tlast exit code = 78: EX_CONFIG\n}\n")
        #expect(info.lastExitCode == 78)
        #expect(info.lastExitFailed)
    }

    @Test func signalAloneIsNotACrash() {
        let info = LaunchdServiceInfo.parse("gui/501/x = {\n\tstate = not running\n\tlast exit code = 0\n\tlast terminating signal = Terminated: 15\n}\n")
        #expect(info.lastExitCode == 0)
        #expect(!info.lastExitFailed)
    }

    @Test func sigtermed() {
        let info = LaunchdServiceInfo.parse("gui/501/x = {\n\tstate = SIGTERMed\n\tpid = 45928\n\truns = 1\n}\n")
        #expect(info.state == "SIGTERMed")
        #expect(info.pid == 45928)
        #expect(info.isStopping)
        #expect(!info.isRunning)
    }

    @Test func garbage() {
        let info = LaunchdServiceInfo.parse("Could not find service \"x\" in domain for user gui: 501")
        #expect(info == LaunchdServiceInfo())
    }
}
