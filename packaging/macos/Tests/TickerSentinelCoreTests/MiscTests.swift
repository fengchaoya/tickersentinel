import Foundation
import Testing
@testable import TickerSentinelCore

@Suite("命令行工具脚本")
struct CLIWrapperTests {
    @Test func scriptContent() {
        let s = CLIWrapper.script(python: "/Applications/TickerSentinel.app/Contents/Resources/python/bin/python3",
                                  home: "/Users/u/Library/Application Support/TickerSentinel")
        let lines = s.split(separator: "\n").map(String.init)
        #expect(lines[0] == "#!/bin/sh")
        #expect(lines[1] == CLIWrapper.marker)
        #expect(lines.contains("export TICKERSENTINEL_HOME='/Users/u/Library/Application Support/TickerSentinel'"))
        #expect(lines.last == "exec '/Applications/TickerSentinel.app/Contents/Resources/python/bin/python3' -m tickersentinel \"$@\"")
        #expect(lines.contains("export PYTHONDONTWRITEBYTECODE='1'"))
        #expect(lines.contains("export PYTHONNOUSERSITE='1'"))
        #expect(lines.contains("export PYTHONSAFEPATH='1'"))
        #expect(!s.contains("export PYTHONPATH"))
        #expect(lines.contains { $0.hasPrefix("unset ") && $0.contains(" PYTHONPATH ") && $0.contains("PYTHONHOME") })
        #expect(s.hasSuffix("\n"))
        #expect(CLIWrapper.isOurs(s))
    }

    @Test func devPythonPath() {
        let s = CLIWrapper.script(python: "/v/bin/python", home: "/h", pythonPath: "/w/src")
        #expect(s.contains("export PYTHONPATH='/w/src'\n"))
    }

    /// 用真正的 sh 跑：终端里 export 过的变量不带进内核，固定的那几个都设上
    @Test func scriptCleansInheritedEnvironment() throws {
        let script = CLIWrapper.script(python: "/usr/bin/env", home: "/h")
            .replacingOccurrences(of: "exec '/usr/bin/env' -m tickersentinel \"$@\"", with: "exec /usr/bin/env")
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/sh")
        p.arguments = ["-c", script]
        p.environment = ["PATH": "/usr/bin:/bin", "PYTHONPATH": "/evil/src", "PYTHONHOME": "/x", "PYTHONSTARTUP": "/s.py",
                         "PYTHONUSERBASE": "/ub", "VIRTUAL_ENV": "/venv", "TICKERSENTINEL_SETTINGS": "config.local/settings.yaml",
                         "TICKERSENTINEL_ALLOW_FEISHU": "1", "TICKERSENTINEL_HOME": "/other", "KEEP_ME": "yes"]
        let pipe = Pipe()
        p.standardOutput = pipe
        try p.run()
        p.waitUntilExit()
        let out = String(decoding: pipe.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
        var env: [String: String] = [:]
        for line in out.split(separator: "\n") {
            let parts = line.split(separator: "=", maxSplits: 1).map(String.init)
            if parts.count == 2 { env[parts[0]] = parts[1] }
        }
        for k in ["PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE", "VIRTUAL_ENV", "TICKERSENTINEL_SETTINGS",
                  "TICKERSENTINEL_ALLOW_FEISHU"] {
            #expect(env[k] == nil, "\(k) 不该带进来")
        }
        #expect(env["TICKERSENTINEL_HOME"] == "/h")
        #expect(env["KEEP_ME"] == "yes")
        for (k, v) in KernelEnvironment.fixed(home: "/h") { #expect(env[k] == v, "\(k)") }
    }

    @Test func quoting() {
        #expect(CLIWrapper.shellQuote("it's") == "'it'\\''s'")
        #expect(CLIWrapper.shellQuote("$HOME `x`") == "'$HOME `x`'")
        // 用真正的 sh 跑一遍，确认引号没写坏
        let home = "/tmp/a b/it's $HOME"
        let script = CLIWrapper.script(python: "/bin/echo", home: home)
            .replacingOccurrences(of: "exec '/bin/echo' -m tickersentinel \"$@\"", with: "printf '%s' \"$TICKERSENTINEL_HOME\"")
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/sh")
        p.arguments = ["-c", script]
        let pipe = Pipe()
        p.standardOutput = pipe
        try? p.run()
        p.waitUntilExit()
        let out = String(decoding: pipe.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
        #expect(out == home)
    }

    @Test func decide() {
        let desired = CLIWrapper.script(python: "/p", home: "/h")
        #expect(CLIWrapper.decide(existing: nil, desired: desired) == .create)
        #expect(CLIWrapper.decide(existing: desired, desired: desired) == .unchanged)
        #expect(CLIWrapper.decide(existing: CLIWrapper.script(python: "/old", home: "/h"), desired: desired) == .update)
        #expect(CLIWrapper.decide(existing: "#!/bin/sh\nexec uv run tsen \"$@\"\n", desired: desired) == .foreign)
        #expect(CLIWrapper.decide(existing: "", desired: desired) == .foreign)
        // 标记写在很后面（例如用户自己的脚本里提到它）不算
        let late = "#!/bin/sh\n1\n2\n3\n4\n5\n6\n" + CLIWrapper.marker + "\n"
        #expect(CLIWrapper.decide(existing: late, desired: desired) == .foreign)
    }

    @Test func installDirectory() {
        let home = URL(fileURLWithPath: "/Users/u")
        #expect(CLIWrapper.installDirectory(environment: [:], userHome: home).path == "/Users/u/.local/bin")
        #expect(CLIWrapper.installDirectory(environment: ["TSEN_CLI_DIR": "/tmp/x"], userHome: home).path == "/tmp/x")
    }

    @Test func pathContains() {
        let dir = URL(fileURLWithPath: "/Users/u/.local/bin")
        #expect(CLIWrapper.pathContains(dir, path: "/usr/bin:/Users/u/.local/bin/"))
        #expect(!CLIWrapper.pathContains(dir, path: "/usr/bin:/bin"))
        #expect(!CLIWrapper.pathContains(dir, path: nil))
    }
}

@Suite("命令行参数、Python、数据目录")
struct LaunchOptionsTests {
    @Test func parse() throws {
        #expect(try LaunchOptions.parse([]) == LaunchOptions())
        #expect(try LaunchOptions.parse(["--home", "/tmp/h"]) == LaunchOptions(home: "/tmp/h"))
        #expect(try LaunchOptions.parse(["--cli", "status", "--home", "/tmp/h"]) == LaunchOptions(home: "/tmp/h", cli: .status))
        #expect(try LaunchOptions.parse(["--home=/x", "--cli=service-plist"]) == LaunchOptions(home: "/x", cli: .servicePlist))
        #expect(try LaunchOptions.parse(["--cli", "init"]).cli == .initialize)
        // 系统 / Xcode 传的参数忽略
        #expect(try LaunchOptions.parse(["-NSDocumentRevisionsDebugMode", "YES", "-psn_0_12345"]) == LaunchOptions())
        #expect(try LaunchOptions.parse(["--help"]).help)
    }

    @Test func parseErrors() {
        #expect(throws: LaunchOptions.ParseError.missingValue("--home")) { try LaunchOptions.parse(["--home"]) }
        #expect(throws: LaunchOptions.ParseError.missingValue("--home")) { try LaunchOptions.parse(["--home", "--cli", "status"]) }
        #expect(throws: LaunchOptions.ParseError.missingValue("--cli")) { try LaunchOptions.parse(["--cli"]) }
        #expect(throws: LaunchOptions.ParseError.unknownCommand("launch")) { try LaunchOptions.parse(["--cli", "launch"]) }
        #expect(throws: LaunchOptions.ParseError.missingValue("--home")) { try LaunchOptions.parse(["--home="]) }
    }

    @Test func allCommandsListed() {
        #expect(CLICommand.allCases.map(\.rawValue) == ["appinfo", "init", "status", "start", "stop", "restart", "service-plist", "install-cli"])
        for c in CLICommand.allCases { #expect(LaunchOptions.usage.contains(c.rawValue)) }
    }

    @Test func python() {
        let res = URL(fileURLWithPath: "/Applications/TickerSentinel.app/Contents/Resources")
        let bundled = PythonLocation.resolve(environment: ["PYTHONPATH": "/ignored"], resourceURL: res)
        #expect(bundled == PythonLocation(path: "/Applications/TickerSentinel.app/Contents/Resources/python/bin/python3",
                                          isDevelopment: false, pythonPath: nil))
        let dev = PythonLocation.resolve(environment: ["TSEN_PYTHON": "/v/bin/python", "PYTHONPATH": "/w/src"], resourceURL: res)
        #expect(dev == PythonLocation(path: "/v/bin/python", isDevelopment: true, pythonPath: "/w/src"))
        let devNoPath = PythonLocation.resolve(environment: ["TSEN_PYTHON": "/v/bin/python", "PYTHONPATH": ""], resourceURL: res)
        #expect(devNoPath?.pythonPath == nil)
        #expect(PythonLocation.resolve(environment: [:], resourceURL: nil) == nil)
    }

    @Test func sameDirectory() throws {
        let fm = FileManager.default
        let dir = fm.temporaryDirectory.appendingPathComponent("tsen-same-\(UUID().uuidString)")
        let real = dir.appendingPathComponent("Real Home")
        try fm.createDirectory(at: real, withIntermediateDirectories: true)
        defer { try? fm.removeItem(at: dir) }
        let link = dir.appendingPathComponent("link")
        try fm.createSymbolicLink(at: link, withDestinationURL: real)
        #expect(DataHome.sameDirectory(real.path, link.path))  // 软链接按文件身份认
        #expect(DataHome.sameDirectory(real.path, real.path + "/"))
        #expect(DataHome.sameDirectory(real.path, dir.appendingPathComponent("real home").path))  // APFS 默认不区分大小写
        #expect(!DataHome.sameDirectory(real.path, dir.path))
        // 不存在的路径：按规范化的路径比
        #expect(DataHome.sameDirectory("/nope/a/../b", "/nope/b"))
        #expect(!DataHome.sameDirectory("/nope/a", "/nope/b"))
    }

    @Test func protectedLocations() {
        let user = URL(fileURLWithPath: "/Users/u")
        #expect(DataHome.protectedLocation("/Users/u/Documents/tickersentinel", userHome: user) == "文稿")
        #expect(DataHome.protectedLocation("/Users/u/documents", userHome: user) == "文稿")
        #expect(DataHome.protectedLocation("/Users/u/Desktop/ts", userHome: user) == "桌面")
        #expect(DataHome.protectedLocation("/Users/u/Downloads/ts", userHome: user) == "下载")
        #expect(DataHome.protectedLocation("/Users/u/Library/Mobile Documents/com~apple~CloudDocs/ts", userHome: user) == "iCloud 云盘")
        #expect(DataHome.protectedLocation("/Users/u/Library/CloudStorage/Dropbox/ts", userHome: user) == "网盘（CloudStorage）")
        #expect(DataHome.protectedLocation("/Volumes/USB/ts", userHome: user) == "外接或网络卷")
        #expect(DataHome.protectedLocation("/Users/u/Library/Application Support/TickerSentinel", userHome: user) == nil)
        #expect(DataHome.protectedLocation("/Users/u/DocumentsArchive/ts", userHome: user) == nil)
        #expect(DataHome.protectedLocation("/Users/u/ts-data", userHome: user) == nil)
    }

    @Test func dataHome() {
        let user = URL(fileURLWithPath: "/Users/u")
        #expect(DataHome.resolve(override: nil, saved: nil, userHome: user, currentDirectory: "/")
            == "/Users/u/Library/Application Support/TickerSentinel")
        #expect(DataHome.resolve(override: nil, saved: "/data/ts", userHome: user, currentDirectory: "/") == "/data/ts")
        #expect(DataHome.resolve(override: "/tmp/h/", saved: "/data/ts", userHome: user, currentDirectory: "/") == "/tmp/h")
        #expect(DataHome.resolve(override: "rel/h", saved: nil, userHome: user, currentDirectory: "/work") == "/work/rel/h")
        #expect(DataHome.resolve(override: "/a/../b", saved: nil, userHome: user, currentDirectory: "/") == "/b")
    }
}

@Suite("网页地址与导航")
struct WebEndpointTests {
    @Test func baseURL() {
        #expect(WebEndpoint.baseURL(host: "127.0.0.1", port: 8765).absoluteString == "http://127.0.0.1:8765/")
        #expect(WebEndpoint.baseURL(host: "localhost", port: 8791).absoluteString == "http://localhost:8791/")
        #expect(WebEndpoint.baseURL(host: "0.0.0.0", port: 8765).absoluteString == "http://127.0.0.1:8765/")
        #expect(WebEndpoint.baseURL(host: "::1", port: 8765).absoluteString == "http://[::1]:8765/")
        #expect(WebEndpoint.statusURL(host: "127.0.0.1", port: 8791).absoluteString == "http://127.0.0.1:8791/api/status")
    }

    @Test func classify() {
        func c(_ s: String) -> WebEndpoint.Navigation { WebEndpoint.classify(URL(string: s)!, port: 8791) }
        #expect(c("http://127.0.0.1:8791/alerts?x=1") == .allow)
        #expect(c("http://localhost:8791/") == .allow)
        #expect(c("http://[::1]:8791/") == .allow)
        #expect(c("about:blank") == .allow)
        #expect(c("http://127.0.0.1:8765/") == .openExternally)  // 别的端口（例如另一份 tsen web）
        #expect(c("http://127.0.0.1/") == .openExternally)
        #expect(c("https://127.0.0.1:8791/") == .openExternally)
        #expect(c("https://www.sec.gov/Archives/x.htm") == .openExternally)
        #expect(c("http://example.com:8791/") == .openExternally)
        #expect(c("mailto:a@b.c") == .openExternally)
        #expect(c("javascript:alert(1)") == .ignore)
        #expect(c("file:///etc/passwd") == .ignore)
        #expect(c("data:text/html,hi") == .ignore)
        #expect(c("about:config") == .ignore)
    }
}

@Suite("数据目录不解析软链接")
struct DataHomeSymlinkTests {
    @Test func keepsTmpSpelling() {
        // /tmp 是 /private/tmp 的软链接：用户写的是哪个就用哪个，前后一致
        #expect(DataHome.resolve(override: "/tmp", saved: nil, userHome: URL(fileURLWithPath: "/Users/u"), currentDirectory: "/") == "/tmp")
        #expect(DataHome.resolve(override: "/tmp/does-not-exist-xyz", saved: nil, userHome: URL(fileURLWithPath: "/Users/u"),
                                 currentDirectory: "/") == "/tmp/does-not-exist-xyz")
    }
}
