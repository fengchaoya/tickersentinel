import DiskArbitration
import Foundation
import os
import TickerSentinelCore

/// 探测 app 现在从哪里运行（路径随机化 / DMG / 只读卷），判断逻辑在 Core 的 `InstallLocation`。
enum InstallProbe {
    static let log = Logger(subsystem: "io.github.fengchaoya.tickersentinel", category: "install")

    /// 这次运行的结论（启动时算一次）
    static let current: InstallLocation = location()

    static func location(bundleURL: URL = Bundle.main.bundleURL) -> InstallLocation {
        let values = try? bundleURL.resourceValues(forKeys: [.volumeIsReadOnlyKey, .volumeURLKey])
        let readOnly = values?.volumeIsReadOnly ?? false
        let diskImage = values?.volume.map(isDiskImage(volume:)) ?? false
        return InstallLocation.classify(bundlePath: bundleURL.path, volumeReadOnly: readOnly, volumeIsDiskImage: diskImage,
                                        systemSaysTranslocated: Translocation.isTranslocated(bundleURL))
    }

    /// 卷是不是挂载的磁盘映像（hdiutil / 双击 DMG 挂上的：DiskArbitration 的设备型号是 “Disk Image”）
    static func isDiskImage(volume: URL) -> Bool {
        guard let session = DASessionCreate(kCFAllocatorDefault),
              let disk = DADiskCreateFromVolumePath(kCFAllocatorDefault, session, volume as CFURL),
              let desc = DADiskCopyDescription(disk) as? [String: Any] else { return false }
        let model = (desc[kDADiskDescriptionDeviceModelKey as String] as? String ?? "").trimmingCharacters(in: .whitespaces)
        return model == "Disk Image"
    }

    /// 在 Finder 里该显示哪一份：路径随机化时是原来的位置（下载文件夹里那份），否则就是现在这份。
    static func revealTarget(bundleURL: URL = Bundle.main.bundleURL) -> URL {
        Translocation.originalURL(bundleURL) ?? bundleURL
    }
}

/// 路径随机化的系统接口（Security.framework 里的 SecTranslocate*；头文件不公开，按名字取，取不到就只看路径）。
enum Translocation {
    private typealias IsTranslocatedFn = @convention(c) (CFURL, UnsafeMutablePointer<Bool>, UnsafeMutablePointer<Unmanaged<CFError>?>?) -> Bool
    private typealias OriginalPathFn = @convention(c) (CFURL, UnsafeMutablePointer<Unmanaged<CFError>?>?) -> Unmanaged<CFURL>?

    private static let security: UnsafeMutableRawPointer? =
        dlopen("/System/Library/Frameworks/Security.framework/Security", RTLD_LAZY)

    static func isTranslocated(_ url: URL) -> Bool? {
        guard let h = security, let sym = dlsym(h, "SecTranslocateIsTranslocatedURL") else { return nil }
        let fn = unsafeBitCast(sym, to: IsTranslocatedFn.self)
        var result = false
        guard fn(url as CFURL, &result, nil) else { return nil }
        return result
    }

    static func originalURL(_ url: URL) -> URL? {
        guard isTranslocated(url) == true, let h = security, let sym = dlsym(h, "SecTranslocateCreateOriginalPathForURL") else {
            return nil
        }
        let fn = unsafeBitCast(sym, to: OriginalPathFn.self)
        return fn(url as CFURL, nil)?.takeRetainedValue() as URL?
    }
}

/// 启动时去掉自己 app 包上的隔离属性（`QuarantinePolicy`）。用 removexattr，不调用 shell；失败只记日志。
enum QuarantineStripper {
    struct Report {
        var decision: QuarantinePolicy.Decision
        var removed = 0
        var failed = 0
        var seconds: Double = 0
    }

    static func hasQuarantine(_ path: String) -> Bool {
        getxattr(path, QuarantinePolicy.attribute, nil, 0, 0, XATTR_NOFOLLOW) >= 0
    }

    static func quarantineValue(_ path: String) -> String? {
        var buf = [CChar](repeating: 0, count: 256)
        let n = getxattr(path, QuarantinePolicy.attribute, &buf, buf.count - 1, 0, XATTR_NOFOLLOW)
        guard n >= 0 else { return nil }
        return String(decoding: buf.prefix(n).map { UInt8(bitPattern: $0) }, as: UTF8.self)
    }

    /// 外壳启动时调用一次（界面和 --cli 都调）。
    @discardableResult
    static func run(bundleURL: URL = Bundle.main.bundleURL, location: InstallLocation) -> Report {
        let root = bundleURL.path
        // 没打包运行（swift run，Bundle.main 是可执行文件所在目录）时不碰：那不是 app 包
        guard bundleURL.pathExtension == "app" else { return Report(decision: .nothingToDo) }
        let has = hasQuarantine(root)
        let decision = QuarantinePolicy.decide(hasQuarantine: has, location: location, bundleWritable: access(root, W_OK) == 0)
        var report = Report(decision: decision)
        switch decision {
        case .nothingToDo:
            return report
        case .skipNotInstalled(let loc):
            InstallProbe.log.notice("app 包带隔离属性，但不在装好的位置（\(String(describing: loc), privacy: .public)），不去掉")
            return report
        case .skipNotWritable:
            InstallProbe.log.error("app 包带隔离属性，但不可写，去不掉：\(root, privacy: .public)")
            return report
        case .strip:
            break
        }
        let value = quarantineValue(root) ?? ""
        let start = Date()
        // 先去里面的，最后去包本身：中途失败时包上还留着标记，下次启动会再试
        if let e = FileManager.default.enumerator(at: bundleURL, includingPropertiesForKeys: nil, options: [],
                                                  errorHandler: { _, _ in true }) {
            for case let url as URL in e {
                strip(url.path, &report)
            }
        }
        strip(root, &report)
        report.seconds = Date().timeIntervalSince(start)
        let summary = "去掉 app 包的隔离属性（\(value)）：\(report.removed) 个文件，失败 \(report.failed) 个，用时 \(String(format: "%.2f", report.seconds)) 秒"
        if report.failed > 0 {
            InstallProbe.log.error("\(summary, privacy: .public)")
        } else {
            InstallProbe.log.notice("\(summary, privacy: .public)")
        }
        return report
    }

    private static func strip(_ path: String, _ report: inout Report) {
        if removexattr(path, QuarantinePolicy.attribute, XATTR_NOFOLLOW) == 0 {
            report.removed += 1
        } else if errno != ENOATTR {
            report.failed += 1
            if report.failed <= 5 {
                let why = String(cString: strerror(errno))
                InstallProbe.log.error("去不掉隔离属性：\(path, privacy: .public)：\(why, privacy: .public)")
            }
        }
    }
}
