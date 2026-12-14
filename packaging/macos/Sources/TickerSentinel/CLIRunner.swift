import Foundation
import TickerSentinelCore

/// `TickerSentinel --cli <命令> [--home DIR]`：不起界面（给测试和脚本用）。appinfo / status 输出 JSON，其余一行说明；退出码表示成败。
enum CLIRunner {
    static func run(_ command: CLICommand, options: LaunchOptions) async -> Int32 {
        let env = ShellEnvironment.current()
        Localization.language = Preferences.language.resolve(preferredLanguages: Preferences.systemPreferredLanguages)
        let home = Preferences.dataHome(override: options.home, userHome: env.userHome)
        let manager = ServiceManager(env: env, home: home, preventSleep: Preferences.preventSleep, homeOverridden: options.home != nil)

        switch command {
        case .appinfo:
            do {
                let (info, raw) = try await manager.kernel.appInfo()
                var obj = (try? JSONSerialization.jsonObject(with: lastLine(raw)) as? [String: Any]) ?? [:]
                obj["shell"] = shellInfo(env, home: home)
                printJSON(obj)
                return info.schema == nil ? 1 : 0
            } catch {
                printJSON(["error": String(describing: error), "shell": shellInfo(env, home: home)])
                return 1
            }

        case .initialize:
            do {
                let r = try await manager.kernel.initialize()
                FileHandle.standardOutput.write(r.stdout)
                FileHandle.standardError.write(r.stderr)
                if !r.ok { eprint(L("初始化失败：{0}", r.summary)) }
                return r.ok ? 0 : 1
            } catch {
                eprint(String(describing: error))
                return 1
            }

        case .status:
            let (state, obs) = await manager.observe()
            var obj: [String: Any] = [
                "state": state.key, "title": L(state.title), "label": env.label, "home": home,
                "loaded": obs.launchd != nil, "web_reachable": obs.web != nil,
            ]
            if let why = env.installLocation.refusal { obj["install_problem"] = why }
            if case .configError(let e) = state { obj["detail"] = e }
            if case .kernelUnavailable(let e) = state { obj["detail"] = e }
            if case .otherHome(let h) = state { obj["service_home"] = h }
            if manager.isServiceOutdated(obs) { obj["service_outdated"] = true }
            if let err = obs.appInfo?.configError, state.showsWeb || state.serviceActive { obj["config_warning"] = err }
            if let ld = obs.launchd {
                var d: [String: Any] = [:]
                if let v = ld.state { d["state"] = v }
                if let v = ld.pid { d["pid"] = v }
                if let v = ld.lastExitCode { d["last_exit_code"] = v }
                if let v = ld.runs { d["runs"] = v }
                obj["launchd"] = d
            }
            if let w = obs.web {
                var d: [String: Any] = ["running": w.running]
                if let v = w.mode { d["mode"] = v }
                if let v = w.home { d["home"] = v }
                if let v = w.serverPid { d["pid"] = v }
                if let v = w.version { d["version"] = v }
                if let v = w.ageSeconds { d["age_seconds"] = v }
                obj["web"] = d
            }
            if let i = obs.appInfo {
                obj["port"] = i.web.port
                obj["kernel_running"] = i.running
            }
            printJSON(obj)
            switch state {
            case .running: return 0
            case .kernelUnavailable: return 1
            default: return 3
            }

        case .start, .stop, .restart:
            do {
                let message: String
                switch command {
                case .start: message = try await manager.start()
                case .stop: message = try await manager.stop()
                default: message = try await manager.restart()
                }
                print(message)
                return 0
            } catch {
                eprint(String(describing: error))
                return 1
            }

        case .installCLI:
            // 和菜单里“安装命令行工具”同一套：已有同名文件而不是我们写的就不覆盖（退出码 1）
            do {
                switch try CLIInstaller.install(env, home: home) {
                case .written(let url), .unchanged(let url):
                    print(L("已写好 {0}。在终端里运行 tsen --help 试试。", url.path))
                    return 0
                case .foreign(let url):
                    eprint(L("{0} 已经存在，而且不是这个 app 写的，不覆盖。要换成 app 的版本，先把它挪走。", url.path))
                    return 1
                }
            } catch {
                eprint(String(describing: error))
                return 1
            }

        case .servicePlist:
            do {
                let data = try manager.spec().xmlData()
                FileHandle.standardOutput.write(data)
                return 0
            } catch {
                eprint(String(describing: error))
                return 1
            }
        }
    }

    static func shellInfo(_ env: ShellEnvironment, home: String) -> [String: Any] {
        ["version": env.shellVersion, "python": env.python?.path ?? NSNull(), "development": env.python?.isDevelopment ?? false,
         "label": env.label, "plist": env.plistURL.path, "home": home, "install_location": env.installLocation.key]
    }

    static func lastLine(_ data: Data) -> Data {
        let text = String(decoding: data, as: UTF8.self)
        let line = text.split(whereSeparator: \.isNewline).last { $0.hasPrefix("{") } ?? Substring(text)
        return Data(line.utf8)
    }

    static func printJSON(_ obj: [String: Any]) {
        let options: JSONSerialization.WritingOptions = [.sortedKeys, .withoutEscapingSlashes]
        if let data = try? JSONSerialization.data(withJSONObject: obj, options: options) {
            FileHandle.standardOutput.write(data)
            FileHandle.standardOutput.write(Data("\n".utf8))
        }
    }

    static func eprint(_ s: String) {
        FileHandle.standardError.write(Data((s + "\n").utf8))
    }
}
