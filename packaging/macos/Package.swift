// swift-tools-version:5.9
// TickerSentinel 的 macOS 外壳（docs/macos-app.md §4）。只用命令行工具就能编译：swift build / swift test。
// TickerSentinelCore 是纯逻辑（不 import AppKit / SwiftUI / WebKit），全部有测试；TickerSentinel 只做界面和系统调用。
// 不依赖任何第三方包，不带 SwiftPM 资源（文案表在代码里）。
import PackageDescription

let package = Package(
    name: "TickerSentinel",
    platforms: [.macOS(.v14)],
    products: [
        .executable(name: "TickerSentinel", targets: ["TickerSentinel"]),
    ],
    targets: [
        .target(
            name: "TickerSentinelCore",
            path: "Sources/TickerSentinelCore"
        ),
        .executableTarget(
            name: "TickerSentinel",
            dependencies: ["TickerSentinelCore"],
            path: "Sources/TickerSentinel"
        ),
        .testTarget(
            name: "TickerSentinelCoreTests",
            dependencies: ["TickerSentinelCore"],
            path: "Tests/TickerSentinelCoreTests"
        ),
    ],
    swiftLanguageVersions: [.v5]
)
