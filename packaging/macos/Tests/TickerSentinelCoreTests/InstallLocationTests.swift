import Foundation
import Testing
@testable import TickerSentinelCore

@Suite("安装位置（路径随机化 / DMG）")
struct InstallLocationTests {
    @Test func installedPlaces() {
        for p in ["/Applications/TickerSentinel.app", "/Users/u/Applications/TickerSentinel.app",
                  "/Users/u/Downloads/TickerSentinel.app", "/Volumes/External SSD/Apps/TickerSentinel.app"] {
            #expect(InstallLocation.classify(bundlePath: p, volumeReadOnly: false, volumeIsDiskImage: false) == .installed, "\(p)")
        }
    }

    @Test func translocatedByPath() {
        let paths = [
            "/private/var/folders/x1/abc_123/T/AppTranslocation/5D8E2F3A-1111-2222-3333-444455556666/d/TickerSentinel.app",
            "/var/folders/x1/abc_123/T/AppTranslocation/5D8E2F3A-1111-2222-3333-444455556666/d/TickerSentinel.app",
        ]
        for p in paths {
            #expect(InstallLocation.isTranslocatedPath(p))
            // 随机路径的卷本身也是只读的：仍然报“路径随机化”，不报 DMG
            #expect(InstallLocation.classify(bundlePath: p, volumeReadOnly: true, volumeIsDiskImage: false) == .translocated)
        }
        // 名字里带 AppTranslocation、但不在 /var/folders 下的不算
        #expect(!InstallLocation.isTranslocatedPath("/Users/u/AppTranslocation/TickerSentinel.app"))
        #expect(!InstallLocation.isTranslocatedPath("/private/var/folders/x1/T/TickerSentinel.app"))
    }

    @Test func translocatedBySystem() {
        // 系统接口说是就是（路径规则以后变了也不漏）
        #expect(InstallLocation.classify(bundlePath: "/somewhere/TickerSentinel.app", volumeReadOnly: false, volumeIsDiskImage: false,
                                         systemSaysTranslocated: true) == .translocated)
        // 系统接口说不是、但路径是：按路径
        let p = "/private/var/folders/x/T/AppTranslocation/U/d/TickerSentinel.app"
        #expect(InstallLocation.classify(bundlePath: p, volumeReadOnly: false, volumeIsDiskImage: false,
                                         systemSaysTranslocated: false) == .translocated)
    }

    @Test func diskImage() {
        // 挂载的 DMG（只读，或者可读写的 DMG 也算）
        #expect(InstallLocation.classify(bundlePath: "/Volumes/TickerSentinel/TickerSentinel.app", volumeReadOnly: true,
                                         volumeIsDiskImage: true) == .diskImage)
        #expect(InstallLocation.classify(bundlePath: "/Volumes/TickerSentinel/TickerSentinel.app", volumeReadOnly: false,
                                         volumeIsDiskImage: true) == .diskImage)
        // 认不出是不是磁盘映像，但 /Volumes 下只读：按 DMG
        #expect(InstallLocation.classify(bundlePath: "/Volumes/TickerSentinel 0.2.0/TickerSentinel.app", volumeReadOnly: true,
                                         volumeIsDiskImage: false) == .diskImage)
        // 别处的只读卷
        #expect(InstallLocation.classify(bundlePath: "/Network/Apps/TickerSentinel.app", volumeReadOnly: true,
                                         volumeIsDiskImage: false) == .readOnlyVolume)
        #expect(InstallLocation.isUnderVolumes("/Volumes/X/TickerSentinel.app"))
        #expect(!InstallLocation.isUnderVolumes("/Volumes"))
        #expect(!InstallLocation.isUnderVolumes("/Users/u/Volumes/X/TickerSentinel.app"))
    }

    @Test func messages() {
        #expect(InstallLocation.installed.isInstalled)
        #expect(InstallLocation.installed.reason == nil)
        #expect(InstallLocation.installed.refusal == nil)
        #expect(InstallLocation.installed.refusal(.en) == nil)
        for loc in [InstallLocation.translocated, .diskImage, .readOnlyVolume] {
            #expect(!loc.isInstalled)
            for lang in AppLanguage.allCases {
                let reason = try! #require(loc.reason(lang))
                #expect(loc.refusal(lang) == InstallLocation.moveToApplicationsTitle(lang) + (lang == .en ? ": " : "：") + reason)
            }
        }
        #expect(Set([InstallLocation.installed, .translocated, .diskImage, .readOnlyVolume].map(\.key)).count == 4)
        #expect(InstallLocation.moveToApplicationsTitle(.en).contains("Applications"))
        #expect(InstallLocation.moveToApplicationsTitle(.zh).contains("应用程序"))
        #expect(InstallLocation.diskImage.refusal(.en)?.contains("DMG") == true)
    }
}

@Suite("隔离属性")
struct QuarantinePolicyTests {
    @Test func decide() {
        #expect(QuarantinePolicy.decide(hasQuarantine: false, location: .installed, bundleWritable: true) == .nothingToDo)
        #expect(QuarantinePolicy.decide(hasQuarantine: false, location: .translocated, bundleWritable: false) == .nothingToDo)
        #expect(QuarantinePolicy.decide(hasQuarantine: true, location: .installed, bundleWritable: true) == .strip)
        #expect(QuarantinePolicy.decide(hasQuarantine: true, location: .installed, bundleWritable: false) == .skipNotWritable)
        // 路径随机化、DMG 里：不动（那份不是装好的 app），哪怕可写
        #expect(QuarantinePolicy.decide(hasQuarantine: true, location: .translocated, bundleWritable: true)
                == .skipNotInstalled(.translocated))
        #expect(QuarantinePolicy.decide(hasQuarantine: true, location: .diskImage, bundleWritable: true)
                == .skipNotInstalled(.diskImage))
        #expect(QuarantinePolicy.decide(hasQuarantine: true, location: .readOnlyVolume, bundleWritable: false)
                == .skipNotInstalled(.readOnlyVolume))
    }

    @Test func flags() {
        #expect(QuarantinePolicy.flags("0083;6b1d30a1;Safari;") == 0x83)
        #expect(QuarantinePolicy.flags("01c1;6b1d30a1;Google Chrome;9A1B") == 0x1c1)
        #expect(QuarantinePolicy.flags("") == nil)
        #expect(QuarantinePolicy.flags("zz;1;x") == nil)
    }
}
