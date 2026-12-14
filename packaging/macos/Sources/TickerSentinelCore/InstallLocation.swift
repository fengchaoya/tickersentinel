import Foundation

/// app 现在从哪里运行（真实安装场景：从 GitHub 下载没公证的 DMG，拖进“应用程序”，在“隐私与安全性”里点“仍要打开”）。
/// 只有装好的位置才许启动服务、写 LaunchAgent、装命令行工具：
/// - **路径随机化**（App Translocation）：带隔离属性、没被 Finder 挪过的 app，系统把它放到 `/private/var/folders/…/AppTranslocation/<UUID>/d/`
///   下的只读随机路径里运行；每次打开路径都不一样，写进 LaunchAgent / 命令行工具的 python 路径下次就失效了。
/// - **DMG 里直接运行**：挂载卷在 `/Volumes/` 下、只读，推出后服务和命令行工具都指向不存在的文件。
/// 这里只做判断（纯逻辑，可测）；文件系统的探测在外壳里（`InstallProbe`）。
public enum InstallLocation: Equatable, Sendable {
    /// 正常安装的位置（/Applications、~/Applications、可写的外接盘……）
    case installed
    /// 路径随机化（AppTranslocation）
    case translocated
    /// 挂载的磁盘映像（DMG）里
    case diskImage
    /// 别的只读卷上
    case readOnlyVolume

    /// - bundlePath：app 包的路径（Bundle.main.bundlePath，不解析软链接）
    /// - volumeReadOnly：app 所在的卷是只读的（URLResourceKey.volumeIsReadOnlyKey）
    /// - volumeIsDiskImage：app 所在的卷是挂载的磁盘映像（DiskArbitration 的设备型号是 “Disk Image”）
    /// - systemSaysTranslocated：系统接口（SecTranslocateIsTranslocatedURL）的结论；拿不到时 nil，只看路径
    public static func classify(bundlePath: String, volumeReadOnly: Bool, volumeIsDiskImage: Bool,
                                systemSaysTranslocated: Bool? = nil) -> InstallLocation {
        if systemSaysTranslocated == true || isTranslocatedPath(bundlePath) { return .translocated }
        if volumeIsDiskImage { return .diskImage }
        if volumeReadOnly { return isUnderVolumes(bundlePath) ? .diskImage : .readOnlyVolume }
        return .installed
    }

    /// `/private/var/folders/…/AppTranslocation/…`（或不带 /private 的写法）
    public static func isTranslocatedPath(_ path: String) -> Bool {
        let comps = (path as NSString).standardizingPath.split(separator: "/").map(String.init)
        guard comps.contains("AppTranslocation") else { return false }
        let start = comps.first == "private" ? Array(comps.dropFirst()) : comps
        return start.count >= 2 && start[0] == "var" && start[1] == "folders"
    }

    public static func isUnderVolumes(_ path: String) -> Bool {
        let comps = (path as NSString).standardizingPath.split(separator: "/")
        return comps.count >= 2 && comps[0] == "Volumes"
    }

    /// 能不能启动服务、写 LaunchAgent、装命令行工具
    public var isInstalled: Bool { self == .installed }

    /// 给 --cli status / appinfo 的 JSON 用
    public var key: String {
        switch self {
        case .installed: return "installed"
        case .translocated: return "translocated"
        case .diskImage: return "disk_image"
        case .readOnlyVolume: return "read_only_volume"
        }
    }

    /// 给读者看的标题（主窗口、菜单、命令行都用这一句）
    public static var moveToApplicationsTitle: String { moveToApplicationsTitle(Localization.language) }

    public static func moveToApplicationsTitle(_ language: AppLanguage) -> String {
        L("请先把 TickerSentinel 拖到“应用程序”文件夹再打开", in: language)
    }

    /// 为什么（一句说明）；installed 时 nil
    public var reason: String? { reason(Localization.language) }

    public func reason(_ language: AppLanguage) -> String? {
        switch self {
        case .installed: return nil
        case .translocated:
            return L("系统把这个 app 放在一个临时的随机位置运行（App Translocation，没从下载的地方挪走时会这样），每次打开路径都不一样，后台服务和命令行工具会找不到它。", in: language)
        case .diskImage:
            return L("这个 app 是直接从磁盘映像（DMG）里打开的；推出 DMG 后，后台服务和命令行工具就找不到它了。", in: language)
        case .readOnlyVolume:
            return L("这个 app 在只读的磁盘上，没法在这里安装后台服务。", in: language)
        }
    }

    /// 命令行（--cli start 之类）拒绝时的一行说明
    public var refusal: String? { refusal(Localization.language) }

    public func refusal(_ language: AppLanguage) -> String? {
        guard let reason = reason(language) else { return nil }
        return Self.moveToApplicationsTitle(language) + (language == .en ? ": " : "：") + reason
    }
}

/// 指定语言取文案（测试不用改全局的 Localization.language，免得和别的测试并发时互相干扰）。写成 L("…", in:)，文案表的测试照样扫得到。
func L(_ zh: String, in language: AppLanguage) -> String {
    Localization.text(zh, language: language, [])
}

/// 隔离属性（com.apple.quarantine）：浏览器下载的 DMG 里拷出来的每个文件都带着它。读者点过“仍要打开”之后，外壳就递归去掉它——
/// 否则 app 里的 python3、几千个 .so 每次被执行 / 加载时都要过一遍 Gatekeeper（实测：终端里直接跑带隔离属性的 python3，
/// 进程卡住等一个“无法验证开发者”的对话框，见 .work/notes-harden.md）。
/// 路径随机化、DMG 里、只读时不动（动不了，也不该动：那份不是装好的 app）；去不掉只记日志、不阻止运行。
public enum QuarantinePolicy {
    public static let attribute = "com.apple.quarantine"

    public enum Decision: Equatable, Sendable {
        /// 没有隔离属性：什么都不做
        case nothingToDo
        /// 递归去掉
        case strip
        /// 不在装好的位置（路径随机化 / DMG / 只读卷）：不动
        case skipNotInstalled(InstallLocation)
        /// app 包不可写（例如别的管理员装的）：不动
        case skipNotWritable
    }

    public static func decide(hasQuarantine: Bool, location: InstallLocation, bundleWritable: Bool) -> Decision {
        guard hasQuarantine else { return .nothingToDo }
        guard location.isInstalled else { return .skipNotInstalled(location) }
        guard bundleWritable else { return .skipNotWritable }
        return .strip
    }

    /// 隔离属性的值：`<标志>;<时间戳>;<来源 app>;<UUID>`，标志是十六进制。解析不了时 nil（只用于日志）。
    public static func flags(_ value: String) -> UInt32? {
        guard let first = value.split(separator: ";", omittingEmptySubsequences: false).first, !first.isEmpty else { return nil }
        return UInt32(first, radix: 16)
    }
}
