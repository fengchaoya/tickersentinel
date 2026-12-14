import Foundation
import Testing
@testable import TickerSentinelCore

@Suite("版本比较与检查更新")
struct VersionTests {
    func v(_ s: String) -> AppVersion { AppVersion(s)! }

    @Test func numericNotLexical() {
        #expect(v("0.2.0") < v("0.10.0"))
        #expect(v("0.9.9") < v("0.10.0"))
        #expect(v("1.0.0") > v("0.99.99"))
    }

    @Test func prefixAndMissingParts() {
        #expect(v("v0.2.0") == v("0.2.0"))
        #expect(v("V1.2") == v("1.2.0"))
        #expect(v("1") == v("1.0.0"))
        #expect(v("1.0.0+build.5") == v("1.0.0"))
        #expect(v(" v0.3.0 ").description == "0.3.0")
    }

    @Test func prerelease() {
        #expect(v("1.0.0-rc.1") < v("1.0.0"))
        #expect(v("1.0.0-alpha") < v("1.0.0-alpha.1"))
        #expect(v("1.0.0-alpha.1") < v("1.0.0-alpha.beta"))
        #expect(v("1.0.0-beta.2") < v("1.0.0-beta.11"))
        #expect(v("1.0.0-rc.1") < v("1.0.0-rc.2"))
        #expect(v("0.9.0") < v("1.0.0-rc.1"))
        #expect(v("1.0.0-rc.1").isPrerelease)
        #expect(v("v1.0.0-rc.1").description == "1.0.0-rc.1")
    }

    @Test func pep440Prerelease() {
        // 内核的 __version__（Info.plist 的 TSKernelVersion）按 PEP 440 写
        #expect(v("0.3.0rc1") == v("0.3.0-rc.1"))
        #expect(v("0.3.0a1") < v("0.3.0b1"))
        #expect(v("0.3.0b2") < v("0.3.0rc1"))
        #expect(v("0.3.0rc1") < v("0.3.0rc2"))
        #expect(v("0.3.0rc2") < v("0.3.0"))
        #expect(v("v0.3.0rc1") > v("0.2.0"))
        #expect(v("0.3.0rc1").isPrerelease)
        for s in ["0.3.0.dev1", "0.3.0post1", "0.3.0rcx", "rc1"] {
            #expect(AppVersion(s) == nil, "\(s)")
        }
    }

    @Test func invalid() {
        for s in ["", "dev", "v", "1..2", "1.x", "1.2.3-", "1.2.3-a..b", "1.2.3.4.5", "１.０"] {
            #expect(AppVersion(s) == nil, "\(s)")
        }
    }

    static let releaseJSON = #"""
    {"url": "https://api.github.com/repos/fengchaoya/tickersentinel/releases/1", "tag_name": "v0.10.0", "name": "TickerSentinel 0.10.0",
     "html_url": "https://github.com/fengchaoya/tickersentinel/releases/tag/v0.10.0", "draft": false, "prerelease": false,
     "published_at": "2026-12-20T10:00:00Z", "assets": [{"name": "TickerSentinel-0.10.0-arm64.dmg"}]}
    """#

    @Test func parseRelease() throws {
        let r = try ReleaseInfo.parse(Data(Self.releaseJSON.utf8))
        #expect(r.tagName == "v0.10.0")
        #expect(r.name == "TickerSentinel 0.10.0")
        #expect(r.htmlURL == "https://github.com/fengchaoya/tickersentinel/releases/tag/v0.10.0")
        #expect(!r.draft)
        #expect(!r.prerelease)
        #expect(r.publishedAt == "2026-12-20T10:00:00Z")
        #expect(r.version == v("0.10.0"))
        #expect(throws: ReleaseInfo.ParseError.notJSON) { try ReleaseInfo.parse(Data("<html>".utf8)) }
        #expect(throws: ReleaseInfo.ParseError.missingTag) { try ReleaseInfo.parse(Data(#"{"message": "Not Found"}"#.utf8)) }
    }

    @Test func evaluate() throws {
        let r = try ReleaseInfo.parse(Data(Self.releaseJSON.utf8))
        #expect(UpdateCheck.evaluate(current: "0.2.0", release: r)
            == .available(current: "0.2.0", latest: "0.10.0", url: "https://github.com/fengchaoya/tickersentinel/releases/tag/v0.10.0"))
        #expect(UpdateCheck.evaluate(current: "0.10.0", release: r) == .upToDate(current: "0.10.0", latest: "0.10.0"))
        #expect(UpdateCheck.evaluate(current: "0.11.0", release: r) == .upToDate(current: "0.11.0", latest: "0.10.0"))
        #expect(UpdateCheck.evaluate(current: "dev", release: r)
            == .unknownCurrent(latest: "0.10.0", url: "https://github.com/fengchaoya/tickersentinel/releases/tag/v0.10.0"))
        var pre = r
        pre.prerelease = true
        #expect(UpdateCheck.evaluate(current: "0.2.0", release: pre) == .upToDate(current: "0.2.0", latest: "0.10.0"))
        var odd = r
        odd.tagName = "nightly"
        #expect(UpdateCheck.evaluate(current: "0.2.0", release: odd) == .unparsableRelease(tag: "nightly"))
        var noURL = r
        noURL.htmlURL = nil
        if case .available(_, _, let url) = UpdateCheck.evaluate(current: "0.1.0", release: noURL) {
            #expect(url == "https://github.com/fengchaoya/tickersentinel/releases")
        } else {
            Issue.record("应有新版本")
        }
        #expect(UpdateCheck.latestReleaseAPI.absoluteString == "https://api.github.com/repos/fengchaoya/tickersentinel/releases/latest")
    }
}
