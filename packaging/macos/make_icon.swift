// 画 TickerSentinel 的 app 图标（1024×1024 PNG）：深色圆角方块 + 渐变底 + 一条带急涨的走势线 + 线头的“哨兵”雷达波纹。
// 用法：swift packaging/macos/make_icon.swift <输出.png>
// build.py 调用它，再用 sips 缩放、iconutil 打成 AppIcon.icns；生成物缓存在 packaging/macos/.build-app/，PNG 不进 git。
// 只用 CoreGraphics / ImageIO（不需要窗口服务，CI 上也能跑）。
import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

let size = 1024
let canvas = CGFloat(size)

func rgb(_ hex: UInt32, _ alpha: CGFloat = 1) -> CGColor {
    CGColor(srgbRed: CGFloat((hex >> 16) & 0xFF) / 255, green: CGFloat((hex >> 8) & 0xFF) / 255,
            blue: CGFloat(hex & 0xFF) / 255, alpha: alpha)
}

func gradient(_ colors: [CGColor], _ locations: [CGFloat]) -> CGGradient {
    CGGradient(colorsSpace: CGColorSpace(name: CGColorSpace.sRGB), colors: colors as CFArray, locations: locations)!
}

guard CommandLine.arguments.count == 2 else {
    FileHandle.standardError.write("用法：swift make_icon.swift <输出.png>\n".data(using: .utf8)!)
    exit(2)
}
let output = URL(fileURLWithPath: CommandLine.arguments[1])

let space = CGColorSpace(name: CGColorSpace.sRGB)!
guard let ctx = CGContext(data: nil, width: size, height: size, bitsPerComponent: 8, bytesPerRow: 0, space: space,
                          bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else {
    fatalError("建不了位图")
}
ctx.setAllowsAntialiasing(true)
ctx.setShouldAntialias(true)
ctx.interpolationQuality = .high
// CoreGraphics 的原点在左下：下面的 y 都是“从底边往上”

// ── 1. 底板：macOS 图标网格（1024 画布里 824 见方、圆角 185），带一层柔和的投影 ──
let inset: CGFloat = 100
let body = CGRect(x: inset, y: inset, width: canvas - 2 * inset, height: canvas - 2 * inset)
let radius: CGFloat = 185
let bodyPath = CGPath(roundedRect: body, cornerWidth: radius, cornerHeight: radius, transform: nil)

ctx.saveGState()
ctx.setShadow(offset: CGSize(width: 0, height: -14), blur: 36, color: rgb(0x000000, 0.45))
ctx.addPath(bodyPath)
ctx.setFillColor(rgb(0x0B1220))
ctx.fillPath()
ctx.restoreGState()

ctx.saveGState()
ctx.addPath(bodyPath)
ctx.clip()
// 竖向渐变：上方偏蓝、下方近黑
ctx.drawLinearGradient(gradient([rgb(0x1B2A4A), rgb(0x0E1729), rgb(0x070B14)], [0, 0.55, 1]),
                       start: CGPoint(x: body.midX, y: body.maxY), end: CGPoint(x: body.midX, y: body.minY), options: [])
// 右上角一团冷色的光
ctx.drawRadialGradient(gradient([rgb(0x2DD4BF, 0.20), rgb(0x2DD4BF, 0)], [0, 1]),
                       startCenter: CGPoint(x: body.maxX - 170, y: body.maxY - 190), startRadius: 0,
                       endCenter: CGPoint(x: body.maxX - 170, y: body.maxY - 190), endRadius: 520, options: [])

// ── 2. 淡淡的网格 ──
ctx.setStrokeColor(rgb(0xFFFFFF, 0.055))
ctx.setLineWidth(3)
for i in 1...4 {
    let y = body.minY + body.height * CGFloat(i) / 5
    ctx.move(to: CGPoint(x: body.minX, y: y))
    ctx.addLine(to: CGPoint(x: body.maxX, y: y))
}
for i in 1...4 {
    let x = body.minX + body.width * CGFloat(i) / 5
    ctx.move(to: CGPoint(x: x, y: body.minY))
    ctx.addLine(to: CGPoint(x: x, y: body.maxY))
}
ctx.strokePath()

// ── 3. 走势线：先横盘、小幅起伏，最后一段急涨（异动），停在右上 ──
let raw: [(CGFloat, CGFloat)] = [
    (-0.16, 0.30), (0.00, 0.35), (0.08, 0.31), (0.17, 0.38), (0.26, 0.32), (0.34, 0.36), (0.43, 0.27),
    (0.52, 0.33), (0.60, 0.31), (0.67, 0.41), (0.73, 0.37), (0.80, 0.53), (0.84, 0.49), (0.90, 0.70),
]
let plot = CGRect(x: body.minX + 70, y: body.minY + 150, width: body.width - 210, height: body.height - 300)
let points = raw.map { CGPoint(x: plot.minX + $0.0 * plot.width, y: plot.minY + $0.1 * plot.height) }
let line = CGMutablePath()
line.move(to: points[0])
for p in points.dropFirst() { line.addLine(to: p) }
let tip = points.last!

// 线下面积：半透明青色渐变
let area = CGMutablePath()
area.addPath(line)
area.addLine(to: CGPoint(x: tip.x, y: body.minY))
area.addLine(to: CGPoint(x: points[0].x, y: body.minY))
area.closeSubpath()
ctx.saveGState()
ctx.addPath(area)
ctx.clip()
ctx.drawLinearGradient(gradient([rgb(0x2DD4BF, 0.24), rgb(0x2DD4BF, 0.0)], [0, 1]),
                       start: CGPoint(x: 0, y: tip.y), end: CGPoint(x: 0, y: body.minY + 40), options: [])
ctx.restoreGState()

// 线的光晕
ctx.saveGState()
ctx.setShadow(offset: .zero, blur: 28, color: rgb(0x34F5C5, 0.65))
ctx.addPath(line)
ctx.setLineWidth(26)
ctx.setLineJoin(.round)
ctx.setLineCap(.round)
ctx.setStrokeColor(rgb(0x34F5C5, 0.9))
ctx.strokePath()
ctx.restoreGState()

// 线本身：从青到亮绿的横向渐变
ctx.saveGState()
ctx.addPath(line)
ctx.setLineWidth(26)
ctx.setLineJoin(.round)
ctx.setLineCap(.round)
ctx.replacePathWithStrokedPath()
ctx.clip()
ctx.drawLinearGradient(gradient([rgb(0x22D3EE), rgb(0x34F5C5), rgb(0xB8FF6A)], [0, 0.6, 1]),
                       start: CGPoint(x: body.minX, y: 0), end: CGPoint(x: tip.x, y: 0),
                       options: [.drawsBeforeStartLocation, .drawsAfterEndLocation])
ctx.restoreGState()

// ── 4. 哨兵：线头的雷达波纹（两圈渐淡的环 + 一道扫描弧）和一个亮点 ──
ctx.saveGState()
ctx.setLineCap(.round)
for (r, a, w) in [(CGFloat(78), CGFloat(0.55), CGFloat(9)), (CGFloat(132), CGFloat(0.28), CGFloat(7)), (CGFloat(188), CGFloat(0.12), CGFloat(5))] {
    ctx.setStrokeColor(rgb(0xB8FF6A, a))
    ctx.setLineWidth(w)
    ctx.addEllipse(in: CGRect(x: tip.x - r, y: tip.y - r, width: 2 * r, height: 2 * r))
    ctx.strokePath()
}
// 扫描弧（右上方向一段较亮的弧）
ctx.setStrokeColor(rgb(0xFFFFFF, 0.55))
ctx.setLineWidth(9)
ctx.addArc(center: tip, radius: 132, startAngle: .pi * 0.08, endAngle: .pi * 0.42, clockwise: false)
ctx.strokePath()
ctx.restoreGState()

ctx.saveGState()
ctx.setShadow(offset: .zero, blur: 40, color: rgb(0xB8FF6A, 0.95))
ctx.setFillColor(rgb(0xEFFFD6))
ctx.addEllipse(in: CGRect(x: tip.x - 30, y: tip.y - 30, width: 60, height: 60))
ctx.fillPath()
ctx.restoreGState()
ctx.setFillColor(rgb(0xFFFFFF))
ctx.addEllipse(in: CGRect(x: tip.x - 15, y: tip.y - 15, width: 30, height: 30))
ctx.fillPath()

ctx.restoreGState()  // 取消底板裁剪

// ── 5. 底板描一道极细的亮边，深色桌面上也有轮廓 ──
ctx.addPath(CGPath(roundedRect: body.insetBy(dx: 1.5, dy: 1.5), cornerWidth: radius - 1.5, cornerHeight: radius - 1.5, transform: nil))
ctx.setStrokeColor(rgb(0xFFFFFF, 0.10))
ctx.setLineWidth(3)
ctx.strokePath()

guard let image = ctx.makeImage(),
      let dest = CGImageDestinationCreateWithURL(output as CFURL, UTType.png.identifier as CFString, 1, nil) else {
    fatalError("生成图片失败")
}
CGImageDestinationAddImage(dest, image, nil)
guard CGImageDestinationFinalize(dest) else { fatalError("写不了 \(output.path)") }
print(output.path)
