import AppKit
import SwiftUI
import TickerSentinelCore

/// 入口：`--cli <命令>` 不起界面（给测试和脚本用）；否则启动 SwiftUI 界面。
@main
enum Entry {
    static func main() {
        let options: LaunchOptions
        do {
            options = try LaunchOptions.parse(Array(CommandLine.arguments.dropFirst()))
        } catch {
            FileHandle.standardError.write(Data("TickerSentinel：\(error)\n\(LaunchOptions.usage)\n".utf8))
            exit(2)
        }
        do {
            _ = try LaunchAgent.label(environment: ProcessInfo.processInfo.environment)
        } catch {
            FileHandle.standardError.write(Data("TickerSentinel：\(error)\n".utf8))
            exit(2)
        }
        if options.help {
            print(LaunchOptions.usage)
            exit(0)
        }
        // 读者点过“仍要打开”、外壳能跑起来了：去掉 app 包上的隔离属性，免得 app 里的 python 被执行时再被 Gatekeeper 拦
        // （在调用任何 python 之前；路径随机化 / DMG 里不动；失败只记日志）
        QuarantineStripper.run(location: InstallProbe.current)
        if let command = options.cli {
            Task {
                let code = await CLIRunner.run(command, options: options)
                exit(code)
            }
            dispatchMain()
        }
        AppScene.options = options
        AppScene.main()
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    func applicationWillFinishLaunching(_ notification: Notification) {
        // 没打包直接运行二进制时也要有 Dock 图标和菜单
        NSApp.setActivationPolicy(.regular)
    }

    /// 关掉窗口不退出：菜单栏图标还在，盯盘本来就在后台
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    /// 点程序坞图标：和菜单“打开主窗口”一样（已有就拿到前面，没有就新开）。
    /// 不能交给 SwiftUI 的默认处理：菜单栏图标本身算一个可见窗口（hasVisibleWindows 恒为 true），
    /// ⌘W 关掉主窗口后默认处理什么都不做，点图标打不开窗口。
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        MainActor.assumeIsolated {
            guard let reopen = AppScene.reopenMainWindow else { return true }  // 还没登记（刚启动）：照默认处理
            reopen()
            return false
        }
    }

    /// 设置模式网页是外壳的子进程：app 退出时停掉（盯盘服务在 launchd 里，不受影响）
    func applicationWillTerminate(_ notification: Notification) {
        MainActor.assumeIsolated { SetupServerController.stopForTermination() }
    }
}

struct AppScene: App {
    static var options = LaunchOptions()
    static let mainWindowID = "main"
    /// 打开主窗口的动作（要 SwiftUI 环境里的 openWindow）：由一直在的菜单栏图标登记，给 AppDelegate 的“点程序坞图标”用
    @MainActor static var reopenMainWindow: (() -> Void)?

    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    @StateObject private var model = AppModel(options: AppScene.options)

    var body: some Scene {
        WindowGroup("TickerSentinel", id: AppScene.mainWindowID) {
            // 不加 .id(model.language)：那样换语言会重建 WKWebView、回到首页；界面文字靠观察 model 自己重画
            MainWindow(model: model)
        }
        // 没有标题栏和工具栏：网页铺到窗口最上面，红黄绿按钮落在侧栏上（MainWindow、WindowChrome）
        .windowStyle(.hiddenTitleBar)
        .defaultSize(width: 1280, height: 860)
        .commands {
            CommandGroup(replacing: .newItem) {}  // 只要一个主窗口
            CommandGroup(after: .appInfo) {
                Button(L("检查更新…")) { model.checkForUpdates() }
            }
            CommandGroup(after: .appSettings) {
                MonitorSettingsButton(model: model)
            }
            CommandGroup(before: .toolbar) {
                Button(L("刷新")) { model.reloadPage() }
                    .keyboardShortcut("r", modifiers: .command)
                Button(L("在浏览器中打开")) { model.openInBrowser() }
                    .disabled(!model.canOpenInBrowser)
                Divider()
            }
            CommandMenu(L("盯盘")) { ServiceButtons(model: model) }
        }

        MenuBarExtra {
            MenuBarMenu(model: model)
                .id(model.language)
        } label: {
            MenuBarIcon(model: model)
        }
        .menuBarExtraStyle(.menu)

        Settings {
            SettingsView(model: model)
                .id(model.language)
        }
    }
}
