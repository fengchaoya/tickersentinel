import Foundation
import Testing
@testable import TickerSentinelCore

/// 文案表齐不齐：扫一遍 Sources/ 里所有 `L("…")` 的字面量，每条都要有英文；英文里不能再有中文；`{0}` 这类占位符要对得上。
@Suite("文案表")
struct LocalizationTests {
    static var sourcesDir: URL {
        URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("Sources")
    }

    static func swiftFiles() -> [URL] {
        let fm = FileManager.default
        guard let e = fm.enumerator(at: sourcesDir, includingPropertiesForKeys: nil) else { return [] }
        return e.compactMap { $0 as? URL }.filter { $0.pathExtension == "swift" }
    }

    /// 源码里 L("…") 的字面量（按 Swift 的转义还原成真正的字符串）
    static func literals() -> [(String, String)] {
        let regex = try! NSRegularExpression(pattern: #"(?<![A-Za-z0-9_])L\("((?:[^"\\]|\\.)*)""#)
        var out: [(String, String)] = []
        for file in swiftFiles() {
            guard let raw = try? String(contentsOf: file, encoding: .utf8) else { continue }
            // 注释里举例的 L("…") 不算
            let text = raw.split(separator: "\n", omittingEmptySubsequences: false)
                .filter { !$0.trimmingCharacters(in: .whitespaces).hasPrefix("//") }.joined(separator: "\n")
            let ns = text as NSString
            for m in regex.matches(in: text, range: NSRange(location: 0, length: ns.length)) {
                out.append((unescape(ns.substring(with: m.range(at: 1))), file.lastPathComponent))
            }
        }
        return out
    }

    static func unescape(_ s: String) -> String {
        var out = ""
        var it = s.makeIterator()
        while let c = it.next() {
            guard c == "\\", let n = it.next() else { out.append(c); continue }
            switch n {
            case "n": out.append("\n")
            case "t": out.append("\t")
            case "\"": out.append("\"")
            case "\\": out.append("\\")
            case "'": out.append("'")
            default: out.append("\\"); out.append(n)
            }
        }
        return out
    }

    static func hasCJK(_ s: String) -> Bool {
        s.unicodeScalars.contains { (0x4E00...0x9FFF).contains($0.value) || (0x3000...0x303F).contains($0.value)
            || (0xFF00...0xFFEF).contains($0.value) }
    }

    static func placeholders(_ s: String) -> Set<String> {
        let regex = try! NSRegularExpression(pattern: #"\{\d\}"#)
        let ns = s as NSString
        return Set(regex.matches(in: s, range: NSRange(location: 0, length: ns.length)).map { ns.substring(with: $0.range) })
    }

    /// 不经 L 字面量、而是先存成中文原文再交给 L 的（状态标签、受保护位置的名字）
    static var indirect: [String] {
        let home = URL(fileURLWithPath: "/Users/u")
        let places = ["~/Documents", "~/Desktop", "~/Downloads", "~/Library/Mobile Documents", "~/Library/CloudStorage", "/Volumes/x"]
            .compactMap { DataHome.protectedLocation($0.replacingOccurrences(of: "~", with: home.path), userHome: home) }
        return ServiceState.allExamples.map(\.title) + places
    }

    @Test func scannerFindsSources() {
        #expect(Self.swiftFiles().count >= 10)
        #expect(Self.literals().count >= 100)
    }

    @Test func everyChineseStringHasEnglish() {
        let table = Localization.english
        var missing: [String] = []
        for (s, file) in Self.literals() where table[s] == nil {
            missing.append("\(file): \(s)")
        }
        for s in Self.indirect where table[s] == nil { missing.append("ServiceState: \(s)") }
        #expect(missing.isEmpty, "缺英文：\n\(missing.joined(separator: "\n"))")
    }

    @Test func literalsAreChinese() {
        // 不是中文的不该过 L（英文表的键是中文原文）
        let odd = Self.literals().filter { !Self.hasCJK($0.0) }.map { "\($0.1): \($0.0)" }
        #expect(odd.isEmpty, "\(odd)")
    }

    @Test func englishIsEnglishAndPlaceholdersMatch() {
        for (zh, en) in Localization.english {
            // 网页按钮本身就叫“中 / EN”，引用它不算
            #expect(!Self.hasCJK(en.replacingOccurrences(of: "中 / EN", with: "")), "英文里有中文：\(zh) → \(en)")
            #expect(!en.isEmpty, "\(zh)")
            #expect(Self.placeholders(zh) == Self.placeholders(en), "占位符对不上：\(zh) → \(en)")
        }
    }

    @Test func noUnusedEntries() {
        let used = Set(Self.literals().map(\.0) + Self.indirect)
        let unused = Set(Localization.english.keys).subtracting(used).sorted()
        #expect(unused.isEmpty, "表里有用不到的：\(unused)")
    }

    @Test func lookupAndPlaceholders() {
        #expect(Localization.text("运行中", language: .zh, []) == "运行中")
        #expect(Localization.text("运行中", language: .en, []) == "Running")
        #expect(Localization.text("{0} 秒前", language: .zh, ["5"]) == "5 秒前")
        #expect(Localization.text("{0} 秒前", language: .en, ["5"]) == "5 s ago")
        #expect(Localization.text("没有收进表的", language: .en, []) == "没有收进表的")
        // Core 里报给界面的错误也过 L（不改全局语言：别的测试并行在读它）
        #expect(Localization.text("appinfo 没有输出", language: .en, []) == "appinfo printed nothing")
        #expect(Localization.text("appinfo 的输出不是 JSON：{0}", language: .en, ["x"]) == "appinfo did not print JSON: x")
    }

    @Test func languages() {
        #expect(AppLanguage.system(preferredLanguages: ["zh-Hans-US", "en-US"]) == .zh)
        #expect(AppLanguage.system(preferredLanguages: ["zh-Hant-TW"]) == .zh)
        #expect(AppLanguage.system(preferredLanguages: ["en-US", "zh-Hans"]) == .en)
        #expect(AppLanguage.system(preferredLanguages: ["ja-JP"]) == .en)
        #expect(AppLanguage.system(preferredLanguages: []) == .zh)
        #expect(LanguagePreference.system.resolve(preferredLanguages: ["fr"]) == .en)
        #expect(LanguagePreference.zh.resolve(preferredLanguages: ["fr"]) == .zh)
        #expect(LanguagePreference.en.resolve(preferredLanguages: ["zh-Hans"]) == .en)
        // 欢迎页、网页里选了语言：跟随系统时选回系统那一种仍是跟随系统，其余记住选的
        #expect(LanguagePreference.system.choosing(.en, preferredLanguages: ["zh-Hans"]) == .en)
        #expect(LanguagePreference.system.choosing(.zh, preferredLanguages: ["zh-Hans"]) == .system)
        #expect(LanguagePreference.en.choosing(.zh, preferredLanguages: ["zh-Hans"]) == .zh)
        #expect(AppLanguage(cookieValue: " EN ") == .en)
        #expect(AppLanguage(cookieValue: "zh") == .zh)
        #expect(AppLanguage(cookieValue: "fr") == nil)
        #expect(AppLanguage.en.cookieValue == "en")
        // 系统菜单跟着设置走（写 app 自己的 AppleLanguages；跟随系统时删掉）
        #expect(LanguagePreference.system.appleLanguages == nil)
        #expect(LanguagePreference.zh.appleLanguages == ["zh-Hans"])
        #expect(LanguagePreference.en.appleLanguages == ["en"])
    }
}

@Suite("工程约束")
struct ConstraintTests {
    /// Core 是纯逻辑：不 import AppKit / SwiftUI / WebKit（docs/macos-app.md §4.3）
    @Test func coreHasNoUIImports() throws {
        let core = LocalizationTests.sourcesDir.appendingPathComponent("TickerSentinelCore")
        let files = try FileManager.default.contentsOfDirectory(at: core, includingPropertiesForKeys: nil).filter { $0.pathExtension == "swift" }
        #expect(!files.isEmpty)
        for f in files {
            let text = try String(contentsOf: f, encoding: .utf8)
            for m in ["AppKit", "SwiftUI", "WebKit", "ServiceManagement"] {
                #expect(!text.contains("import \(m)"), "\(f.lastPathComponent) import 了 \(m)")
            }
        }
    }
}
