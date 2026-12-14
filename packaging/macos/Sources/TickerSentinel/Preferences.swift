import Foundation
import TickerSentinelCore

/// 外壳的设置（UserDefaults）：语言、数据文件夹、盯盘时防止空闲睡眠。
enum Preferences {
    static let languageKey = "language"
    static let preventSleepKey = "preventSleep"

    static var defaults: UserDefaults { .standard }

    static var language: LanguagePreference {
        get { LanguagePreference(rawValue: defaults.string(forKey: languageKey) ?? "") ?? .system }
        set { defaults.set(newValue.rawValue, forKey: languageKey) }
    }

    /// 默认开
    static var preventSleep: Bool {
        get { defaults.object(forKey: preventSleepKey) == nil ? true : defaults.bool(forKey: preventSleepKey) }
        set { defaults.set(newValue, forKey: preventSleepKey) }
    }

    /// 设置里存的数据文件夹（nil = 默认）
    static var savedDataHome: String? {
        get { defaults.string(forKey: DataHome.defaultsKey).flatMap { $0.isEmpty ? nil : $0 } }
        set {
            if let v = newValue, !v.isEmpty { defaults.set(v, forKey: DataHome.defaultsKey) } else {
                defaults.removeObject(forKey: DataHome.defaultsKey)
            }
        }
    }

    static let appleLanguagesKey = "AppleLanguages"

    /// 系统菜单、系统对话框的语言跟着设置走（下次打开 app 时生效）：写 app 自己的 AppleLanguages，跟随系统时删掉
    static func applySystemMenuLanguage(_ pref: LanguagePreference) {
        if let langs = pref.appleLanguages {
            if defaults.stringArray(forKey: appleLanguagesKey) != langs { defaults.set(langs, forKey: appleLanguagesKey) }
        } else if defaults.persistentDomain(forName: Bundle.main.bundleIdentifier ?? "")?[appleLanguagesKey] != nil {
            defaults.removeObject(forKey: appleLanguagesKey)
        }
    }

    /// 系统的首选语言（全局设置）。不用 Locale.preferredLanguages：app 自己写了 AppleLanguages 之后它读到的是 app 的那一份
    static var systemPreferredLanguages: [String] {
        if let langs = defaults.persistentDomain(forName: UserDefaults.globalDomain)?[appleLanguagesKey] as? [String], !langs.isEmpty {
            return langs
        }
        return Locale.preferredLanguages
    }

    static func dataHome(override: String?, userHome: URL) -> String {
        DataHome.resolve(override: override, saved: savedDataHome, userHome: userHome,
                         currentDirectory: FileManager.default.currentDirectoryPath)
    }
}
