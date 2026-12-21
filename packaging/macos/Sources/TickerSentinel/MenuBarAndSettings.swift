import AppKit
import SwiftUI
import TickerSentinelCore

/// 菜单栏图标的菜单（§4.2）。
struct MenuBarMenu: View {
    @ObservedObject var model: AppModel
    @Environment(\.openWindow) private var openWindow

    var body: some View {
        if model.installProblem != nil {
            Text(InstallLocation.moveToApplicationsTitle)
            Button(L("在 Finder 中显示")) { model.revealApp() }
            Divider()
        }
        Text(L("状态：{0}", L(model.state.title)))
        if let hb = model.heartbeatText {
            Text(L("最后一次心跳：{0}", hb))
        }
        if let busy = model.busy {
            Text(busy)
        }
        if model.serviceOutdated {
            Text(L("盯盘在跑旧版本，需要重启"))
        }
        if model.configWarning != nil {
            Text(L("配置有错（盯盘照旧在跑）"))
        }
        Divider()
        Button(L("打开主窗口")) {
            model.showMainWindow { openWindow(id: AppScene.mainWindowID) }
        }
        .keyboardShortcut("0", modifiers: .command)
        MonitorSettingsButton(model: model)
        Button(L("在浏览器中打开")) { model.openInBrowser() }
            .disabled(!model.canOpenInBrowser)
        Divider()
        ServiceButtons(model: model)
        Divider()
        Button(L("打开数据文件夹")) { model.openDataFolder() }
        Button(L("打开配置文件夹")) { model.openConfigFolder() }
        Button(L("查看日志")) { model.openLog() }
        Divider()
        Button(L("安装命令行工具…")) { model.installCLI() }
            .disabled(model.installProblem != nil)
        Button(L("检查更新…")) { model.checkForUpdates() }
        SettingsLink { Text(L("设置…")) }
            .keyboardShortcut(",", modifiers: .command)
        Divider()
        Button(L("退出（盯盘照常）")) { NSApp.terminate(nil) }
            .keyboardShortcut("q", modifiers: .command)
        Button(L("停止盯盘并退出")) { model.stopAndQuit() }
            .disabled(model.busy != nil)
    }
}

/// 启动 / 停止 / 重启盯盘：菜单栏图标的菜单和应用菜单“盯盘”共用。
struct ServiceButtons: View {
    @ObservedObject var model: AppModel

    var body: some View {
        Button(L("启动盯盘")) { model.start() }.disabled(!model.canStartService)
        Button(L("停止盯盘")) { model.stop() }.disabled(!model.canStopService)
        Button(L("重启盯盘")) { model.restart() }.disabled(!model.canRestartService)
    }
}

/// “盯盘设置…”：打开主窗口，装盯盘设置页（服务在跑时是正式网页的 /settings，停着时是设置模式网页）。
/// ⌘, 已给系统的“设置…”窗口，这里用 ⌘⇧,。菜单栏菜单和应用菜单共用。
struct MonitorSettingsButton: View {
    @ObservedObject var model: AppModel
    @Environment(\.openWindow) private var openWindow

    var body: some View {
        Button(L("盯盘设置…")) {
            model.openMonitorSettings()
            model.showMainWindow { openWindow(id: AppScene.mainWindowID) }
        }
        .keyboardShortcut(",", modifiers: [.command, .shift])
        .disabled(model.installProblem != nil)
    }
}

/// 菜单栏图标：运行中用实心，其余用描边。
struct MenuBarIcon: View {
    @ObservedObject var model: AppModel
    @Environment(\.openWindow) private var openWindow

    var body: some View {
        Image(systemName: model.state == .running ? "waveform.path.ecg.rectangle.fill" : "waveform.path.ecg.rectangle")
            .accessibilityLabel(Text("TickerSentinel: \(L(model.state.title))"))
            .onAppear {
                model.wake()
                // 菜单栏图标从启动到退出一直在：在这里登记“打开主窗口”，点程序坞图标时用（AppDelegate.applicationShouldHandleReopen）
                AppScene.reopenMainWindow = { [model, openWindow] in
                    model.showMainWindow { openWindow(id: AppScene.mainWindowID) }
                }
            }
    }
}

/// 设置窗口：通用（语言、数据文件夹、防止睡眠、登录时打开）与高级（Python、版本、label）。
struct SettingsView: View {
    @ObservedObject var model: AppModel

    var body: some View {
        TabView {
            GeneralSettings(model: model)
                .tabItem { Label(L("通用"), systemImage: "gearshape") }
            AdvancedSettings(model: model)
                .tabItem { Label(L("高级"), systemImage: "wrench.and.screwdriver") }
        }
        .frame(width: 600)
        .padding(.vertical, 8)
        .onAppear { model.windowAppeared() }
        .onDisappear { model.windowDisappeared() }
    }
}

struct GeneralSettings: View {
    @ObservedObject var model: AppModel
    @Environment(\.openWindow) private var openWindow

    var body: some View {
        Form {
            Section {
                HStack(alignment: .firstTextBaseline) {
                    Text(L("模型、推送、密钥、持仓都在“盯盘设置”里改；这里只是 app 自己的设置。"))
                        .fixedSize(horizontal: false, vertical: true)
                    Spacer()
                    Button(L("打开盯盘设置…")) {
                        model.openMonitorSettings()
                        model.showMainWindow { openWindow(id: AppScene.mainWindowID) }
                    }
                    .disabled(model.installProblem != nil)
                }
            }
            Section {
                Picker(L("语言"), selection: $model.languagePreference) {
                    ForEach(LanguagePreference.allCases, id: \.self) { p in
                        Text(p.displayName).tag(p)
                    }
                }
                Text(L("网页跟着切换；网页里点“中 / EN”，这里也跟着变。系统提供的菜单（应用菜单、编辑、窗口）和系统对话框的按钮，重新打开 app 后才换。"))
                    .font(.caption).foregroundStyle(.secondary)
            }

            Section(L("数据文件夹")) {
                Text(model.home)
                    .font(.system(.callout, design: .monospaced))
                    .textSelection(.enabled)
                    .lineLimit(2)
                HStack {
                    Button(L("更换…")) { model.chooseDataHome() }
                        .disabled(!model.canChangeHome)
                    Button(L("恢复默认")) { model.resetDataHome() }
                        .disabled(!model.canChangeHome || Preferences.savedDataHome == nil)
                    Button(L("在 Finder 中显示")) { Opener.revealInFinder(model.home) }
                }
                if model.homeOverride != nil {
                    Text(L("这次用 --home 指定了数据文件夹，不写进设置。")).font(.caption).foregroundStyle(.secondary)
                } else if model.state.serviceActive || model.observation?.launchd != nil {
                    Text(L("更换数据文件夹前要先停止盯盘。")).font(.caption).foregroundStyle(.secondary)
                }
            }

            Section(L("盯盘")) {
                Toggle(L("盯盘时防止空闲睡眠"), isOn: $model.preventSleep)
                Text(L("用 caffeinate 包住盯盘进程（接电源时连系统睡眠也阻止）。下次启动或重启盯盘时生效。"))
                    .font(.caption).foregroundStyle(.secondary)
                Toggle(L("登录时打开窗口"), isOn: Binding(get: { model.loginItemEnabled }, set: { model.setLoginItem($0) }))
                Text(L("盯盘本身不需要这一项：它是后台服务，登录后自动起来。现在：{0}", LoginItem.statusText))
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
        .formStyle(.grouped)
    }
}

struct AdvancedSettings: View {
    @ObservedObject var model: AppModel

    var body: some View {
        Form {
            Section(L("版本")) {
                LabeledContent(L("外壳版本"), value: model.env.shellVersion)
                LabeledContent(L("内核版本"), value: model.kernelVersion ?? L("未知"))
                if model.versionMismatch {
                    Label(L("外壳和内核的版本不一致：app 可能没装完整，重新下载安装一次。"), systemImage: "exclamationmark.triangle.fill")
                        .foregroundStyle(.orange)
                }
                if model.appInfo?.isNewerSchema == true {
                    Label(L("内核比外壳新，部分状态可能显示不全。"), systemImage: "info.circle")
                        .foregroundStyle(.secondary)
                }
                Button(L("检查更新…")) { model.checkForUpdates() }
            }
            Section(L("运行环境")) {
                LabeledContent("Python") {
                    Text(model.env.python?.path ?? L("找不到"))
                        .font(.system(.caption, design: .monospaced)).textSelection(.enabled)
                }
                if model.env.python?.isDevelopment == true {
                    Text(L("开发模式：用的是 TSEN_PYTHON 指定的 Python。")).font(.caption).foregroundStyle(.orange)
                }
                LabeledContent("LaunchAgent label") {
                    Text(model.env.label).font(.system(.caption, design: .monospaced)).textSelection(.enabled)
                }
                LabeledContent(L("服务文件")) {
                    Text(model.env.plistURL.path).font(.system(.caption, design: .monospaced)).textSelection(.enabled)
                }
                LabeledContent(L("网页")) {
                    Text(model.webBaseURL.absoluteString).font(.system(.caption, design: .monospaced)).textSelection(.enabled)
                }
            }
            Section(L("日志")) {
                HStack {
                    Button(L("查看日志")) { model.openLog() }
                    Button(L("查看 launchd.log")) { model.openLaunchdLog() }
                    Button(L("安装命令行工具…")) { model.installCLI() }
                        .disabled(model.installProblem != nil)
                }
            }
        }
        .formStyle(.grouped)
    }
}
