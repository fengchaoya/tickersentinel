import AppKit
import Foundation
import ServiceManagement
import TickerSentinelCore

/// 弹一个原生提示框（菜单栏里点的操作也能看到，不依赖主窗口开着）。
@MainActor
enum Notice {
    static func show(_ title: String, _ message: String = "", style: NSAlert.Style = .informational) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = message
        alert.alertStyle = style
        alert.addButton(withTitle: L("好"))
        NSApp.activate(ignoringOtherApps: true)
        alert.runModal()
    }

    /// 两个按钮：返回是否点了第一个（默认）按钮。
    static func ask(_ title: String, _ message: String, confirm: String, cancel: String = L("取消"),
                    style: NSAlert.Style = .informational) -> Bool {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = message
        alert.alertStyle = style
        alert.addButton(withTitle: confirm)
        alert.addButton(withTitle: cancel)
        NSApp.activate(ignoringOtherApps: true)
        return alert.runModal() == .alertFirstButtonReturn
    }
}

/// 打开文件夹、日志、网页。
@MainActor
enum Opener {
    static func reveal(_ path: String) {
        let url = URL(fileURLWithPath: path)
        if FileManager.default.fileExists(atPath: path) {
            NSWorkspace.shared.open(url)
        } else {
            Notice.show(L("文件夹还不存在"), path)
        }
    }

    static func revealInFinder(_ path: String) {
        NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)])
    }

    /// 日志用“控制台”打开（能跟着看新写入的内容），没有就用默认的文本编辑器。
    static func openLog(_ path: String, fallbackDirectory: String) {
        let fm = FileManager.default
        guard fm.fileExists(atPath: path) else {
            if fm.fileExists(atPath: fallbackDirectory) {
                NSWorkspace.shared.open(URL(fileURLWithPath: fallbackDirectory))
            } else {
                Notice.show(L("还没有日志"), L("启动盯盘后日志写在 {0}", path))
            }
            return
        }
        let file = URL(fileURLWithPath: path)
        if let console = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.apple.Console") {
            let cfg = NSWorkspace.OpenConfiguration()
            NSWorkspace.shared.open([file], withApplicationAt: console, configuration: cfg) { _, error in
                if error != nil {
                    DispatchQueue.main.async { NSWorkspace.shared.open(file) }
                }
            }
        } else {
            NSWorkspace.shared.open(file)
        }
    }

    static func openExternal(_ url: URL) {
        NSWorkspace.shared.open(url)
    }
}

/// 安装命令行工具：~/.local/bin/tsen（§4.2）。
enum CLIInstaller {
    enum Outcome {
        case written(URL)
        case unchanged(URL)
        case foreign(URL)
    }

    static func target(_ env: ShellEnvironment) -> URL {
        CLIWrapper.installDirectory(environment: env.inherited, userHome: env.userHome)
            .appendingPathComponent(CLIWrapper.commandName)
    }

    static func desiredScript(_ env: ShellEnvironment, home: String) throws -> String {
        let python = try Kernel(env: env, home: home).pythonPath()
        let pp = env.python?.isDevelopment == true ? env.python?.pythonPath : nil
        return CLIWrapper.script(python: python, home: home, pythonPath: pp)
    }

    static func existing(_ url: URL) -> String? {
        let fm = FileManager.default
        // 软链接（哪怕指向不存在的文件）也算“已有同名文件”
        guard (try? fm.attributesOfItem(atPath: url.path)) != nil else { return nil }
        if (try? fm.destinationOfSymbolicLink(atPath: url.path)) != nil { return "" }
        guard let data = try? Data(contentsOf: url) else { return "" }
        return String(data: data, encoding: .utf8) ?? ""
    }

    struct NotInstalled: Error, CustomStringConvertible {
        let description: String
    }

    static func install(_ env: ShellEnvironment, home: String) throws -> Outcome {
        // 路径随机化 / DMG 里：脚本会指向一个过后就不存在的 python
        if let why = env.installLocation.refusal { throw NotInstalled(description: why) }
        let url = target(env)
        let desired = try desiredScript(env, home: home)
        switch CLIWrapper.decide(existing: existing(url), desired: desired) {
        case .foreign: return .foreign(url)
        case .unchanged: return .unchanged(url)
        case .create, .update:
            try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try Data(desired.utf8).write(to: url, options: .atomic)
            try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: url.path)
            return .written(url)
        }
    }

    /// app 启动时：已经装过（是我们写的）就按现在的位置重写；没装过不动。
    static func refreshIfInstalled(_ env: ShellEnvironment, home: String) {
        guard env.installLocation.isInstalled else { return }  // 从 DMG 里打开时不把已装的脚本改成指向 DMG
        let url = target(env)
        guard let current = existing(url), CLIWrapper.isOurs(current) else { return }
        _ = try? install(env, home: home)
    }
}

/// 检查更新：GitHub releases/latest，比版本号，有新版就提示并打开 Releases 页面。不自动下载。
enum Updater {
    enum Outcome {
        case result(UpdateCheck.Result)
        case noRelease
        case failed(String)
    }

    static func check(currentVersion: String) async -> Outcome {
        var req = URLRequest(url: UpdateCheck.latestReleaseAPI, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 15)
        req.setValue("TickerSentinel/\(currentVersion) (macOS)", forHTTPHeaderField: "User-Agent")
        req.setValue("application/vnd.github+json", forHTTPHeaderField: "Accept")
        req.setValue("2022-11-28", forHTTPHeaderField: "X-GitHub-Api-Version")
        do {
            let (data, resp) = try await URLSession.shared.data(for: req)
            guard let http = resp as? HTTPURLResponse else { return .failed(L("没有收到回答")) }
            if http.statusCode == 404 { return .noRelease }
            guard http.statusCode == 200 else { return .failed("HTTP \(http.statusCode)") }
            let release = try ReleaseInfo.parse(data)
            return .result(UpdateCheck.evaluate(current: currentVersion, release: release))
        } catch {
            return .failed(error.localizedDescription)
        }
    }
}

/// 登录时打开（SMAppService.mainApp）。临时签名、没打包时可能失败：说明原因，不崩。
enum LoginItem {
    static var isEnabled: Bool { SMAppService.mainApp.status == .enabled }

    static var statusText: String {
        switch SMAppService.mainApp.status {
        case .enabled: return L("已开启")
        case .notRegistered: return L("未开启")
        case .requiresApproval: return L("需要在“系统设置 → 通用 → 登录项”里允许")
        case .notFound: return L("系统找不到这个 app（没打包运行时用不了）")
        @unknown default: return L("未知")
        }
    }

    /// 返回出错说明（成功时 nil）
    static func set(_ enabled: Bool) -> String? {
        do {
            if enabled { try SMAppService.mainApp.register() } else { try SMAppService.mainApp.unregister() }
            return nil
        } catch {
            return error.localizedDescription
        }
    }
}
