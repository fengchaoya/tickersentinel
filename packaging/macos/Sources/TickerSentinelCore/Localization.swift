import Foundation

/// 界面语言：和网页一样，文案写中文原文、配英文表（`L("中文")`）。英文表在 Strings_en.swift。
public enum AppLanguage: String, CaseIterable, Sendable {
    case zh
    case en

    /// 网页的 cookie `tsen_lang` 用的值
    public var cookieValue: String { rawValue }

    public init?(cookieValue: String) {
        self.init(rawValue: cookieValue.trimmingCharacters(in: .whitespaces).lowercased())
    }

    /// 跟随系统：首选语言是中文（任何 zh 变体）就用中文，否则英文。
    public static func system(preferredLanguages: [String]) -> AppLanguage {
        guard let first = preferredLanguages.first else { return .zh }
        return first.lowercased().hasPrefix("zh") ? .zh : .en
    }
}

/// 设置里的语言选项：跟随系统（默认）/ 中文 / English。存进 UserDefaults 的是 rawValue。
public enum LanguagePreference: String, CaseIterable, Sendable {
    case system
    case zh
    case en

    public func resolve(preferredLanguages: [String]) -> AppLanguage {
        switch self {
        case .system: return AppLanguage.system(preferredLanguages: preferredLanguages)
        case .zh: return .zh
        case .en: return .en
        }
    }

    /// 在网页的“中 / EN”或欢迎页的切换里选了 language 之后该记成什么：一直跟随系统、选的又正好是系统那一种时仍是跟随系统，否则记住选的。
    public func choosing(_ language: AppLanguage, preferredLanguages: [String]) -> LanguagePreference {
        if self == .system && language == AppLanguage.system(preferredLanguages: preferredLanguages) { return .system }
        return language == .zh ? .zh : .en
    }

    /// 写进 app 自己的 UserDefaults 的 AppleLanguages：系统提供的菜单（应用菜单、编辑、窗口）、NSOpenPanel 的按钮、
    /// 网页的右键菜单跟着它走（Info.plist 声明了 zh_CN / en），重新打开 app 后生效。跟随系统时 nil（删掉这个键）。
    public var appleLanguages: [String]? {
        switch self {
        case .system: return nil
        case .zh: return ["zh-Hans"]
        case .en: return ["en"]
        }
    }

    /// 选项本身的名字（各用各的语言写，不翻译）
    public var displayName: String {
        switch self {
        case .system: return L("跟随系统")
        case .zh: return "中文"
        case .en: return "English"
        }
    }
}

public enum Localization {
    private static let lock = NSLock()
    private static var _language: AppLanguage = .zh

    /// 当前生效的语言（外壳启动时按设置定下，改设置或网页里点了“中 / EN”时更新）。
    public static var language: AppLanguage {
        get { lock.lock(); defer { lock.unlock() }; return _language }
        set { lock.lock(); _language = newValue; lock.unlock() }
    }

    /// 英文表：中文原文 → 英文。
    public static var english: [String: String] { StringsEN.table }

    /// 按语言取文案；`{0}`、`{1}`… 换成参数。没收进表的原样返回（测试保证都收了）。
    public static func text(_ zh: String, language: AppLanguage, _ args: [String]) -> String {
        var s = language == .en ? (english[zh] ?? zh) : zh
        for (i, a) in args.enumerated() {
            s = s.replacingOccurrences(of: "{\(i)}", with: a)
        }
        return s
    }
}

/// 界面文案：`L("运行中")`、`L("{0} 秒前", "12")`。
public func L(_ zh: String, _ args: String...) -> String {
    Localization.text(zh, language: Localization.language, args)
}
