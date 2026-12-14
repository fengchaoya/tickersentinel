import Foundation

/// 网页内容进程崩溃后要不要自动重新加载（WebView.swift 的 webViewWebContentProcessDidTerminate）。
/// 某个页面一加载就把内容进程撑爆时（宏观页的图表遇到很大的数据量、WebKit 的 bug），无条件立刻重载会无限循环：
/// CPU 和内存一直被占着、窗口一直闪白。这里限次数：window 秒内前 maxAutoReloads 次延迟 delay 秒再重载，再多就放弃，
/// 让窗口显示“网页打不开”的占位页（有重试、在浏览器中打开、查看日志）。用户点了重试（或刷新）才清零。
public struct CrashLoopGuard: Equatable, Sendable {
    public enum Action: Equatable, Sendable {
        case reload(after: TimeInterval)
        case giveUp(count: Int)
    }

    public var window: TimeInterval
    public var maxAutoReloads: Int
    public var delay: TimeInterval
    public private(set) var crashes: [Date] = []

    public init(window: TimeInterval = 60, maxAutoReloads: Int = 2, delay: TimeInterval = 1) {
        self.window = window
        self.maxAutoReloads = maxAutoReloads
        self.delay = delay
    }

    /// 记下一次崩溃，返回该怎么办。
    public mutating func recordCrash(at now: Date = Date()) -> Action {
        crashes = crashes.filter { now.timeIntervalSince($0) < window } + [now]
        return crashes.count <= maxAutoReloads ? .reload(after: delay) : .giveUp(count: crashes.count)
    }

    /// 用户手动重试 / 刷新：重新开始计数
    public mutating func reset() {
        crashes = []
    }
}
