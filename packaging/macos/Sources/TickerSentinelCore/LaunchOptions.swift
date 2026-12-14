import Foundation

/// 无界面子命令（给测试和脚本用）：`TickerSentinel --cli <命令> [--home DIR]`。
public enum CLICommand: String, CaseIterable, Sendable {
    case appinfo
    case initialize = "init"
    case status
    case start
    case stop
    case restart
    case servicePlist = "service-plist"
    /// 写 ~/.local/bin/tsen（或 TSEN_CLI_DIR）：和菜单里“安装命令行工具”同一套逻辑
    case installCLI = "install-cli"
}

/// 外壳的命令行参数。
/// - `--home DIR`（或 `--home=DIR`）：本次运行用这个数据目录，不写进设置。
/// - `--cli <命令>`：不起界面，输出 JSON 或一行说明，退出码表示成败。
/// - 其余参数（例如 Xcode / 系统传的 `-NSDocumentRevisionsDebugMode YES`、旧系统的 `-psn_…`）一律忽略。
public struct LaunchOptions: Equatable, Sendable {
    public var home: String?
    public var cli: CLICommand?
    public var help: Bool

    public init(home: String? = nil, cli: CLICommand? = nil, help: Bool = false) {
        self.home = home
        self.cli = cli
        self.help = help
    }

    public enum ParseError: Error, Equatable, CustomStringConvertible {
        case missingValue(String)
        case unknownCommand(String)

        public var description: String {
            switch self {
            case .missingValue(let flag): return "\(flag) 后面要跟一个值"
            case .unknownCommand(let c):
                return "不认识的命令 \(c)；可用：\(CLICommand.allCases.map(\.rawValue).joined(separator: " | "))"
            }
        }
    }

    /// arguments 不含程序名（CommandLine.arguments.dropFirst()）。
    public static func parse(_ arguments: [String]) throws -> LaunchOptions {
        var opts = LaunchOptions()
        var i = 0
        func value(_ flag: String) throws -> String {
            guard i + 1 < arguments.count, !arguments[i + 1].hasPrefix("--") else { throw ParseError.missingValue(flag) }
            i += 1
            return arguments[i]
        }
        while i < arguments.count {
            let a = arguments[i]
            if a == "--home" {
                opts.home = try value(a)
            } else if a.hasPrefix("--home=") {
                let v = String(a.dropFirst("--home=".count))
                guard !v.isEmpty else { throw ParseError.missingValue("--home") }
                opts.home = v
            } else if a == "--cli" {
                let c = try value(a)
                guard let cmd = CLICommand(rawValue: c) else { throw ParseError.unknownCommand(c) }
                opts.cli = cmd
            } else if a.hasPrefix("--cli=") {
                let c = String(a.dropFirst("--cli=".count))
                guard let cmd = CLICommand(rawValue: c) else { throw ParseError.unknownCommand(c) }
                opts.cli = cmd
            } else if a == "--help" || a == "-h" {
                opts.help = true
            }
            i += 1
        }
        return opts
    }

    public static let usage = """
    用法：TickerSentinel [--home DIR] [--cli <appinfo|init|status|start|stop|restart|service-plist|install-cli>]
      --home DIR   本次运行用这个数据目录（不写进设置）
      --cli 命令   不起界面：appinfo / status 输出 JSON，其余输出一行说明；退出码 0 = 成功
                   （status：0 = 运行中，3 = 没在运行，1 = 查不出来）
    环境变量：TSEN_PYTHON（开发用的 python）、TSEN_LAUNCHD_LABEL（换 LaunchAgent label）、TSEN_CLI_DIR（命令行工具的安装目录）
    """
}

/// 内核的 Python 在哪（§4.1）。
public struct PythonLocation: Equatable, Sendable {
    public var path: String
    /// 开发 / 测试模式（TSEN_PYTHON）：这时把外壳自己的 PYTHONPATH 原样传给子进程（包括 LaunchAgent）
    public var isDevelopment: Bool
    public var pythonPath: String?

    public static let pythonEnv = "TSEN_PYTHON"

    public init(path: String, isDevelopment: Bool, pythonPath: String? = nil) {
        self.path = path
        self.isDevelopment = isDevelopment
        self.pythonPath = pythonPath
    }

    /// TSEN_PYTHON 优先；否则 app 包里的 Resources/python/bin/python3。
    public static func resolve(environment: [String: String], resourceURL: URL?) -> PythonLocation? {
        if let p = environment[pythonEnv], !p.isEmpty {
            let pp = environment["PYTHONPATH"].flatMap { $0.isEmpty ? nil : $0 }
            return PythonLocation(path: (p as NSString).expandingTildeInPath, isDevelopment: true, pythonPath: pp)
        }
        guard let res = resourceURL else { return nil }
        return PythonLocation(path: res.appendingPathComponent("python/bin/python3").path, isDevelopment: false)
    }
}

/// 数据目录（HOME）怎么定：--home > 设置里存的 > 平台默认。
public enum DataHome {
    public static let defaultsKey = "dataHome"

    public static func defaultPath(userHome: URL) -> String {
        userHome.appendingPathComponent("Library/Application Support/TickerSentinel", isDirectory: true).path
    }

    public static func resolve(override: String?, saved: String?, userHome: URL, currentDirectory: String) -> String {
        if let o = override, !o.isEmpty { return absolute(o, currentDirectory: currentDirectory) }
        if let s = saved, !s.isEmpty { return absolute(s, currentDirectory: currentDirectory) }
        return defaultPath(userHome: userHome)
    }

    static func absolute(_ p: String, currentDirectory: String) -> String {
        let expanded = (p as NSString).expandingTildeInPath
        let url = expanded.hasPrefix("/") ? URL(fileURLWithPath: expanded)
            : URL(fileURLWithPath: currentDirectory, isDirectory: true).appendingPathComponent(expanded)
        return url.standardized.path  // 只去掉 . 和 ..，不解析软链接（/tmp 不会变成 /private/tmp）
    }

    /// 两个路径是不是同一个文件夹。都存在时按文件身份（st_dev, st_ino）比：软链接、/tmp 与 /private/tmp、APFS 不区分大小写、
    /// /System/Volumes/Data 的 firmlink 都认得（和内核的 paths.is_within 一个思路）；有一个不存在时退回按规范化的路径、不区分大小写比。
    public static func sameDirectory(_ a: String, _ b: String) -> Bool {
        if let x = ServiceFreshness.fileIdentity(a), let y = ServiceFreshness.fileIdentity(b) { return x == y }
        func norm(_ p: String) -> String {
            URL(fileURLWithPath: (p as NSString).expandingTildeInPath).standardizedFileURL.resolvingSymlinksInPath().path
        }
        return norm(a).caseInsensitiveCompare(norm(b)) == .orderedSame
    }

    /// 受 TCC 保护、或不适合放数据文件夹的位置：launchd 拉起的盯盘服务（caffeinate + 临时签名的 python3）读写“文稿”“桌面”“下载”、
    /// iCloud 云盘、第三方网盘、外接 / 网络卷要单独授权；临时签名按 cdhash 记身份，每次更新 app 都要重新授权，授权之前服务一启动就
    /// 因为 PermissionError 退出、反复崩溃。返回这个位置的名字（中文原文，显示时过 L）；不在这些位置时 nil。
    public static func protectedLocation(_ path: String, userHome: URL) -> String? {
        func norm(_ p: String) -> String {
            URL(fileURLWithPath: (p as NSString).expandingTildeInPath).standardizedFileURL.resolvingSymlinksInPath().path.lowercased()
        }
        let target = norm(path)
        let home = norm(userHome.path)
        let places: [(String, String)] = [
            (home + "/documents", "文稿"), (home + "/desktop", "桌面"), (home + "/downloads", "下载"),
            (home + "/library/mobile documents", "iCloud 云盘"), (home + "/library/cloudstorage", "网盘（CloudStorage）"),
            ("/volumes", "外接或网络卷"),
        ]
        for (prefix, name) in places where target == prefix || target.hasPrefix(prefix + "/") { return name }
        return nil
    }
}

/// 网页地址与窗口里的导航规则（§4.2：窗口里只留本机这个端口的页面，外站一律交给默认浏览器）。
public enum WebEndpoint {
    static let loopbackHosts: Set<String> = ["127.0.0.1", "localhost", "::1"]

    /// 内核网页只听回环地址；配置里的 host 是别的（例如 0.0.0.0）时仍用 127.0.0.1 访问。
    public static func baseURL(host: String, port: Int) -> URL {
        let h: String
        switch host.lowercased() {
        case "localhost": h = "localhost"
        case "::1", "[::1]": h = "[::1]"
        default: h = "127.0.0.1"
        }
        return URL(string: "http://\(h):\(port)/")!
    }

    public static func statusURL(host: String, port: Int) -> URL {
        baseURL(host: host, port: port).appendingPathComponent("api/status")
    }

    public enum Navigation: Equatable, Sendable {
        /// 留在窗口里
        case allow
        /// 交给默认浏览器（或别的 app：mailto）
        case openExternally
        /// 什么都不做（javascript:、file: 之类）
        case ignore
    }

    public static func classify(_ url: URL, port: Int) -> Navigation {
        classify(url, allowedPorts: [port])
    }

    /// allowedPorts：窗口里现在装的那个本机网页的端口（正式网页的 web.port，或设置模式网页这一次的随机端口）。
    /// 设置模式进程换了端口后旧端口不在集合里，就和别的端口一样交给默认浏览器。
    public static func classify(_ url: URL, allowedPorts: Set<Int>) -> Navigation {
        let scheme = url.scheme?.lowercased() ?? ""
        switch scheme {
        case "about":
            return url.absoluteString == "about:blank" || url.absoluteString == "about:srcdoc" ? .allow : .ignore
        case "http":
            let host = (url.host ?? "").lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
            if isLocal(scheme: scheme, host: host, port: url.port ?? 80, allowedPorts: allowedPorts) { return .allow }
            return .openExternally
        case "https", "mailto":
            return .openExternally
        case "blob":
            return .allow  // 页面自己生成的内容，只在当前页面里
        default:
            return .ignore
        }
    }

    /// http + 回环地址 + 允许的端口（端口 0 = 没写，按 http 的 80 算；WKSecurityOrigin.port 没写端口时就是 0）。
    public static func isLocal(scheme: String, host: String, port: Int, allowedPorts: Set<Int>) -> Bool {
        guard scheme.lowercased() == "http" else { return false }
        let h = host.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
        return loopbackHosts.contains(h) && allowedPorts.contains(port == 0 ? 80 : port)
    }
}
