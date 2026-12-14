import Foundation
import Testing
@testable import TickerSentinelCore

@Suite("appinfo JSON")
struct AppInfoTests {
    static let full = """
    {"schema": 1, "version": "0.2.0", "home": "/tmp/h", "initialized": true, "settings_path": "/tmp/h/config/settings.yaml", \
    "config_error": null, "web": {"enabled": true, "host": "127.0.0.1", "port": 8791}, "logs_dir": "/tmp/h/logs", \
    "log_file": "/tmp/h/logs/tsen.log", "running": false, "run_lock": "/tmp/h/data/tickersentinel.sqlite3.run.lock"}
    """

    @Test func decodesAllFields() throws {
        let info = try AppInfo.decode(Self.full)
        #expect(info.schema == 1)
        #expect(info.version == "0.2.0")
        #expect(info.home == "/tmp/h")
        #expect(info.initialized)
        #expect(info.settingsPath == "/tmp/h/config/settings.yaml")
        #expect(info.configError == nil)
        #expect(info.web == AppInfo.Web(enabled: true, host: "127.0.0.1", port: 8791))
        #expect(info.logsDir == "/tmp/h/logs")
        #expect(info.logFile == "/tmp/h/logs/tsen.log")
        #expect(info.running == false)
        #expect(info.runLock == "/tmp/h/data/tickersentinel.sqlite3.run.lock")
        #expect(!info.hasConfigError)
        #expect(!info.isNewerSchema)
    }

    @Test func minimalErrorOutput() throws {
        // 连 paths 都出错时内核只给这两项
        let info = try AppInfo.decode(#"{"schema": 1, "config_error": "boom"}"#)
        #expect(info.configError == "boom")
        #expect(info.initialized == false)
        #expect(info.running == false)
        #expect(info.web == AppInfo.Web())
        #expect(info.hasConfigError)
    }

    @Test func toleratesWrongTypesAndMissingWeb() throws {
        let info = try AppInfo.decode(#"{"schema": "x", "initialized": 1, "running": "yes", "web": {"port": "8765", "host": ""}}"#)
        #expect(info.schema == nil)
        #expect(info.initialized == false)  // 1 不是布尔
        #expect(info.running == false)
        #expect(info.web.port == 8765)  // 字符串端口当没有，用默认
        #expect(info.web.host == "127.0.0.1")
    }

    @Test func numericBoolIsNotInt() throws {
        let info = try AppInfo.decode(#"{"schema": true, "web": {"port": true, "enabled": false}}"#)
        #expect(info.schema == nil)
        #expect(info.web.port == 8765)
        #expect(info.web.enabled == false)
    }

    @Test func emptyConfigErrorIsNone() throws {
        let info = try AppInfo.decode(#"{"schema": 1, "config_error": "  "}"#)
        #expect(info.configError == nil)
    }

    @Test func picksLastJSONLineAfterWarnings() throws {
        let text = "WARNING something\n{\"not\": \"this\"}\n" + Self.full + "\n"
        let info = try AppInfo.decode(text)
        #expect(info.version == "0.2.0")
    }

    @Test func newerSchemaFlagged() throws {
        let info = try AppInfo.decode(#"{"schema": 2, "version": "1.0.0", "initialized": true, "extra": [1, 2]}"#)
        #expect(info.isNewerSchema)
        #expect(info.initialized)
    }

    @Test func rejectsNonJSON() {
        #expect(throws: AppInfo.DecodeError.self) { try AppInfo.decode("Traceback (most recent call last):\n  boom") }
        #expect(throws: AppInfo.DecodeError.self) { try AppInfo.decode("") }
        #expect(throws: AppInfo.DecodeError.self) { try AppInfo.decode("[1, 2]") }
    }

    @Test func notInitializedWithConfigErrorIsConfigError() throws {
        let info = try AppInfo.decode(#"{"schema": 1, "initialized": false, "config_error": "找不到配置文件"}"#)
        let state = ServiceStatus.summarize(ServiceObservation(appInfo: info, launchd: nil, web: nil))
        #expect(state == .configError("找不到配置文件"))
    }
}
