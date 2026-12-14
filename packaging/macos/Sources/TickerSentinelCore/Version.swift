import Foundation

/// 版本号（语义化版本的子集）：`0.2.0`、`v0.10.0`、`1.0.0-rc.1`、`1.0.0+build`。
/// 数字段逐段按数值比（缺的段当 0：`1.0` == `1.0.0`）；有预发布标记的排在正式版前面（`1.0.0-rc.1` < `1.0.0`）；
/// 预发布标记按 semver 规则逐段比（纯数字按数值、比字母段小）；`+` 后面的构建信息不参与比较。
public struct AppVersion: Comparable, CustomStringConvertible, Sendable {
    public let numbers: [Int]
    public let prerelease: [String]
    public let original: String

    public init?(_ string: String) {
        var s = string.trimmingCharacters(in: .whitespacesAndNewlines)
        original = s
        if s.hasPrefix("v") || s.hasPrefix("V") { s.removeFirst() }
        if let plus = s.firstIndex(of: "+") { s = String(s[..<plus]) }
        var pre: [String] = []
        if let dash = s.firstIndex(of: "-") {
            pre = s[s.index(after: dash)...].split(separator: ".", omittingEmptySubsequences: false).map(String.init)
            s = String(s[..<dash])
            if pre.contains(where: \.isEmpty) { return nil }
        } else if let (core, tag, n) = AppVersion.pep440Prerelease(s) {
            // 内核的 __version__ 按 PEP 440 写（0.3.0rc1、0.3.0b2）：当成 semver 的 0.3.0-rc.1、0.3.0-b.2（a < b < rc 按字母序正好对）
            s = core
            pre = [tag, String(n)]
        }
        let parts = s.split(separator: ".", omittingEmptySubsequences: false)
        guard !parts.isEmpty, parts.count <= 4 else { return nil }
        var nums: [Int] = []
        for p in parts {
            guard !p.isEmpty, p.allSatisfy(\.isASCII), p.allSatisfy(\.isNumber), let n = Int(p) else { return nil }
            nums.append(n)
        }
        numbers = nums
        prerelease = pre
    }

    /// "0.3.0rc1" → ("0.3.0", "rc", 1)；"1.0a" → ("1.0", "a", 0)。只认 a / b / rc（dev、post 不认，整个版本号当认不出）。
    static func pep440Prerelease(_ s: String) -> (String, String, Int)? {
        guard let i = s.firstIndex(where: { $0.isLetter }), i > s.startIndex else { return nil }
        let core = String(s[..<i])
        let rest = s[i...]
        let tag = String(rest.prefix { $0.isLetter }).lowercased()
        guard ["a", "b", "rc"].contains(tag) else { return nil }
        var digits = rest.dropFirst(tag.count)
        if digits.first == "." { digits = digits.dropFirst() }
        guard digits.allSatisfy({ $0.isASCII && $0.isNumber }) else { return nil }
        return (core, tag, digits.isEmpty ? 0 : Int(digits) ?? 0)
    }

    public var isPrerelease: Bool { !prerelease.isEmpty }

    public var description: String {
        let core = numbers.map(String.init).joined(separator: ".")
        return prerelease.isEmpty ? core : core + "-" + prerelease.joined(separator: ".")
    }

    public static func == (a: AppVersion, b: AppVersion) -> Bool {
        compare(a, b) == 0
    }

    public static func < (a: AppVersion, b: AppVersion) -> Bool {
        compare(a, b) < 0
    }

    static func compare(_ a: AppVersion, _ b: AppVersion) -> Int {
        let n = max(a.numbers.count, b.numbers.count, 3)
        for i in 0..<n {
            let x = i < a.numbers.count ? a.numbers[i] : 0
            let y = i < b.numbers.count ? b.numbers[i] : 0
            if x != y { return x < y ? -1 : 1 }
        }
        switch (a.prerelease.isEmpty, b.prerelease.isEmpty) {
        case (true, true): return 0
        case (true, false): return 1
        case (false, true): return -1
        case (false, false): break
        }
        for i in 0..<max(a.prerelease.count, b.prerelease.count) {
            guard i < a.prerelease.count else { return -1 }  // 段少的小（semver）
            guard i < b.prerelease.count else { return 1 }
            let x = a.prerelease[i], y = b.prerelease[i]
            let xn = x.allSatisfy(\.isNumber) ? Int(x) : nil
            let yn = y.allSatisfy(\.isNumber) ? Int(y) : nil
            switch (xn, yn) {
            case let (p?, q?): if p != q { return p < q ? -1 : 1 }
            case (.some, nil): return -1  // 纯数字段比字母段小
            case (nil, .some): return 1
            case (nil, nil): if x != y { return x < y ? -1 : 1 }
            }
        }
        return 0
    }
}

/// GitHub `repos/<owner>/<repo>/releases/latest` 的回答里外壳用到的几项。
public struct ReleaseInfo: Equatable, Sendable {
    public var tagName: String
    public var name: String?
    public var htmlURL: String?
    public var draft: Bool
    public var prerelease: Bool
    public var publishedAt: String?

    public init(tagName: String, name: String? = nil, htmlURL: String? = nil, draft: Bool = false, prerelease: Bool = false,
                publishedAt: String? = nil) {
        self.tagName = tagName
        self.name = name
        self.htmlURL = htmlURL
        self.draft = draft
        self.prerelease = prerelease
        self.publishedAt = publishedAt
    }

    public enum ParseError: Error, Equatable {
        case notJSON
        case missingTag
    }

    public static func parse(_ data: Data) throws -> ReleaseInfo {
        guard let d = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { throw ParseError.notJSON }
        guard let tag = AppInfo.nonEmpty(d["tag_name"] as? String) else { throw ParseError.missingTag }
        return ReleaseInfo(tagName: tag, name: d["name"] as? String, htmlURL: d["html_url"] as? String,
                           draft: AppInfo.bool(d["draft"]) ?? false, prerelease: AppInfo.bool(d["prerelease"]) ?? false,
                           publishedAt: d["published_at"] as? String)
    }

    public var version: AppVersion? { AppVersion(tagName) }
}

public enum UpdateCheck {
    public static let owner = "fengchaoya"
    public static let repo = "tickersentinel"
    public static var latestReleaseAPI: URL { URL(string: "https://api.github.com/repos/\(owner)/\(repo)/releases/latest")! }
    public static var releasesPage: URL { URL(string: "https://github.com/\(owner)/\(repo)/releases")! }

    public enum Result: Equatable, Sendable {
        case upToDate(current: String, latest: String)
        case available(current: String, latest: String, url: String)
        /// 现在的版本认不出来（例如没打包时的 "dev"），只报最新版
        case unknownCurrent(latest: String, url: String)
        /// 最新的发布里的版本号认不出来
        case unparsableRelease(tag: String)
    }

    /// 比较当前版本和最新发布。草稿、预发布不当作“新版本”（/releases/latest 本来也不返回它们）。
    public static func evaluate(current: String, release: ReleaseInfo) -> Result {
        let url = release.htmlURL ?? releasesPage.absoluteString
        guard let latest = release.version else { return .unparsableRelease(tag: release.tagName) }
        guard let cur = AppVersion(current) else { return .unknownCurrent(latest: latest.description, url: url) }
        if !release.draft, !release.prerelease, cur < latest {
            return .available(current: cur.description, latest: latest.description, url: url)
        }
        return .upToDate(current: cur.description, latest: latest.description)
    }
}
