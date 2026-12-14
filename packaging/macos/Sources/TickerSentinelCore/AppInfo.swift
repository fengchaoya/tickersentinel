import Foundation

/// 首次向导走完没有（appinfo 的可选字段 `setup`："pending" | "done"；缺省、认不出都当 done——旧内核没有这个字段）。
/// pending 只在 `tsen init` 这一次从示例拷出配置时出现；向导点“完成 / 跳过”后变 done。
public enum SetupStatus: String, Equatable, Sendable {
    case pending
    case done

    public init(json: Any?) {
        self = (json as? String) == "pending" ? .pending : .done
    }
}

/// `python -m tickersentinel.appinfo` 打印的那一行 JSON（docs/macos-app.md §3.6，schema 1）。
///
/// 内核保证退出码恒为 0、只打印一行；但外壳要容错：字段缺了用默认值、类型不对当没有，
/// 前面混进了别的输出（警告）时取最后一个能解析的 JSON 对象。连 paths 都出错时内核只给 `{"schema": 1, "config_error": ...}`。
public struct AppInfo: Equatable, Sendable {
    public struct Web: Equatable, Sendable {
        public var enabled: Bool
        public var host: String
        public var port: Int

        public init(enabled: Bool = true, host: String = "127.0.0.1", port: Int = 8765) {
            self.enabled = enabled
            self.host = host
            self.port = port
        }
    }

    /// 外壳认得的 schema。更新的内核可能加字段，照样按认得的读。
    public static let supportedSchema = 1

    public var schema: Int?
    public var version: String?
    public var home: String?
    public var initialized: Bool
    public var settingsPath: String?
    public var configError: String?
    public var web: Web
    public var logsDir: String?
    public var logFile: String?
    public var running: Bool
    public var runLock: String?
    public var setup: SetupStatus

    public init(schema: Int? = AppInfo.supportedSchema, version: String? = nil, home: String? = nil, initialized: Bool = false,
                settingsPath: String? = nil, configError: String? = nil, web: Web = Web(), logsDir: String? = nil,
                logFile: String? = nil, running: Bool = false, runLock: String? = nil, setup: SetupStatus = .done) {
        self.schema = schema
        self.version = version
        self.home = home
        self.initialized = initialized
        self.settingsPath = settingsPath
        self.configError = configError
        self.web = web
        self.logsDir = logsDir
        self.logFile = logFile
        self.running = running
        self.runLock = runLock
        self.setup = setup
    }

    public enum DecodeError: Error, Equatable, CustomStringConvertible {
        case noJSON(String)

        public var description: String {
            switch self {
            case .noJSON(let text):
                let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
                return trimmed.isEmpty ? L("appinfo 没有输出") : L("appinfo 的输出不是 JSON：{0}", String(trimmed.prefix(300)))
            }
        }
    }

    /// 解析 appinfo 的标准输出。
    public static func decode(_ data: Data) throws -> AppInfo {
        let text = String(decoding: data, as: UTF8.self)
        guard let object = lastJSONObject(in: text) else { throw DecodeError.noJSON(text) }
        return AppInfo(dictionary: object)
    }

    public static func decode(_ text: String) throws -> AppInfo {
        try decode(Data(text.utf8))
    }

    /// 从字典取值（类型不对当没有）。
    public init(dictionary d: [String: Any]) {
        let webDict = d["web"] as? [String: Any] ?? [:]
        let defaults = Web()
        self.init(
            schema: AppInfo.int(d["schema"]),
            version: d["version"] as? String,
            home: d["home"] as? String,
            initialized: AppInfo.bool(d["initialized"]) ?? false,
            settingsPath: d["settings_path"] as? String,
            configError: AppInfo.nonEmpty(d["config_error"] as? String),
            web: Web(enabled: AppInfo.bool(webDict["enabled"]) ?? defaults.enabled,
                     host: AppInfo.nonEmpty(webDict["host"] as? String) ?? defaults.host,
                     port: AppInfo.int(webDict["port"]) ?? defaults.port),
            logsDir: d["logs_dir"] as? String,
            logFile: d["log_file"] as? String,
            running: AppInfo.bool(d["running"]) ?? false,
            runLock: d["run_lock"] as? String,
            setup: SetupStatus(json: d["setup"])
        )
    }

    /// “配置有错”：读配置失败，或 .env 的 TICKERSENTINEL_SETTINGS 指向不存在的文件（initialized 假 + config_error 非空，init 修不好）。
    public var hasConfigError: Bool { configError != nil }

    /// 内核报的 schema 比外壳认得的新（字段照样按认得的读，设置里提示更新外壳）。
    public var isNewerSchema: Bool { (schema ?? AppInfo.supportedSchema) > AppInfo.supportedSchema }

    // MARK: - 工具

    static func lastJSONObject(in text: String) -> [String: Any]? {
        let lines = text.split(whereSeparator: \.isNewline).map(String.init).reversed()
        for line in lines {
            let s = line.trimmingCharacters(in: .whitespaces)
            guard s.hasPrefix("{"), let data = s.data(using: .utf8),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { continue }
            return obj
        }
        // 整段是一个多行 JSON（内核不会这样打印，但别因此失败）
        if let data = text.trimmingCharacters(in: .whitespacesAndNewlines).data(using: .utf8),
           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            return obj
        }
        return nil
    }

    static func int(_ v: Any?) -> Int? {
        guard let n = v as? NSNumber, !AppInfo.isBool(n) else { return nil }
        let d = n.doubleValue
        guard d.isFinite, d == d.rounded(), abs(d) < 1e15 else { return nil }
        return Int(d)
    }

    static func bool(_ v: Any?) -> Bool? {
        guard let n = v as? NSNumber, AppInfo.isBool(n) else { return nil }
        return n.boolValue
    }

    static func isBool(_ n: NSNumber) -> Bool {
        CFGetTypeID(n) == CFBooleanGetTypeID()
    }

    static func nonEmpty(_ s: String?) -> String? {
        guard let s, !s.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
        return s
    }
}
