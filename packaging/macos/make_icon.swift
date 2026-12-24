// 画 TickerSentinel 的 app 图标（1024×1024 PNG）：青 → 蓝 → 紫的鲜亮渐变底（macOS 连续圆角），一条白色发光走势线，
// 平缓几个波之后一根急涨；峰顶是带强调色内点的“哨兵”光点，周围两圈雷达波纹和一道扫描尾迹。
// 用法：swift packaging/macos/make_icon.swift <输出.png>
// build.py 调用它，再用 sips 缩放、iconutil 打成 AppIcon.icns；生成物缓存在 packaging/macos/.build-app/，PNG 不进 git。
// 只用 CoreGraphics / ImageIO（不需要窗口服务，CI 上也能跑）。
import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

// 配色：底板三色渐变（左上 → 右下）、峰顶内点的强调色、白线下方投影的颜色
let palette: (background: [UInt32], accent: UInt32, lineShadow: UInt32) = ([0x2EE6D6, 0x2F8BFF, 0x7B5CFF], 0xFF7A2F, 0x2A3BB8)

let size = 1024
let space = CGColorSpace(name: CGColorSpace.sRGB)!

func rgb(_ hex: UInt32, _ alpha: CGFloat = 1) -> CGColor {
    CGColor(srgbRed: CGFloat((hex >> 16) & 0xFF) / 255, green: CGFloat((hex >> 8) & 0xFF) / 255,
            blue: CGFloat(hex & 0xFF) / 255, alpha: alpha)
}

func gradient(_ colors: [CGColor], _ locations: [CGFloat]) -> CGGradient {
    CGGradient(colorsSpace: space, colors: colors as CFArray, locations: locations)!
}

guard CommandLine.arguments.count == 2 else {
    FileHandle.standardError.write("用法：swift make_icon.swift <输出.png>\n".data(using: .utf8)!)
    exit(2)
}
let output = URL(fileURLWithPath: CommandLine.arguments[1])

guard let ctx = CGContext(data: nil, width: size, height: size, bitsPerComponent: 8, bytesPerRow: 0, space: space,
                          bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else {
    fatalError("建不了位图")
}
ctx.setAllowsAntialiasing(true)
ctx.setShouldAntialias(true)
ctx.interpolationQuality = .high
// CoreGraphics 的原点在左下：下面的 y 都是“从底边往上”

// macOS 图标网格：1024 画布里 824 见方；外形用超椭圆（n = 5）近似系统的连续圆角
let body = CGRect(x: 100, y: 100, width: 824, height: 824)
func squircle(_ r: CGRect, n: CGFloat = 5) -> CGPath {
    let path = CGMutablePath()
    let a = r.width / 2, b = r.height / 2
    for i in 0...720 {
        let t = CGFloat(i) / 720 * 2 * .pi, c = cos(t), s = sin(t)
        let p = CGPoint(x: r.midX + a * (c >= 0 ? 1 : -1) * pow(abs(c), 2 / n),
                        y: r.midY + b * (s >= 0 ? 1 : -1) * pow(abs(s), 2 / n))
        if i == 0 { path.move(to: p) } else { path.addLine(to: p) }
    }
    path.closeSubpath()
    return path
}
// 底板内的相对坐标（0–1）
func at(_ x: CGFloat, _ y: CGFloat) -> CGPoint { CGPoint(x: body.minX + x * body.width, y: body.minY + y * body.height) }
func polyline(_ points: [CGPoint]) -> CGMutablePath {
    let path = CGMutablePath()
    path.move(to: points[0])
    for p in points.dropFirst() { path.addLine(to: p) }
    return path
}
func stroke(_ path: CGPath, width: CGFloat, color: CGColor) {
    ctx.addPath(path)
    ctx.setLineWidth(width)
    ctx.setLineJoin(.round)
    ctx.setLineCap(.round)
    ctx.setStrokeColor(color)
    ctx.strokePath()
}
func circle(_ center: CGPoint, _ r: CGFloat) -> CGRect { CGRect(x: center.x - r, y: center.y - r, width: 2 * r, height: 2 * r) }

let shape = squircle(body)

// ── 1. 底板：投影 + 渐变 + 左上柔光 + 底部略压暗 ──
ctx.saveGState()
ctx.setShadow(offset: CGSize(width: 0, height: -12), blur: 26, color: rgb(0x000000, 0.35))
ctx.addPath(shape)
ctx.setFillColor(rgb(palette.background[1]))
ctx.fillPath()
ctx.restoreGState()

ctx.saveGState()
ctx.addPath(shape)
ctx.clip()
ctx.drawLinearGradient(gradient(palette.background.map { rgb($0) }, [0, 0.55, 1]),
                       start: at(0.05, 1.0), end: at(0.95, 0.0), options: [])
ctx.drawRadialGradient(gradient([rgb(0xFFFFFF, 0.32), rgb(0xFFFFFF, 0)], [0, 1]),
                       startCenter: at(0.15, 1.0), startRadius: 0, endCenter: at(0.15, 1.0), endRadius: 560, options: [])
ctx.drawLinearGradient(gradient([rgb(0x000000, 0), rgb(0x000000, 0.14)], [0, 1]),
                       start: at(0, 0.35), end: at(0, 0), options: [])

// ── 2. 三道极淡的横线 ──
ctx.setStrokeColor(rgb(0xFFFFFF, 0.09))
ctx.setLineWidth(3)
for i in 1...3 {
    let y = body.minY + body.height * CGFloat(i) / 4
    ctx.move(to: CGPoint(x: body.minX, y: y))
    ctx.addLine(to: CGPoint(x: body.maxX, y: y))
}
ctx.strokePath()

// ── 3. 走势：三个平缓的波，再一根急涨（异动），停在峰顶 ──
let points = [(-0.04, 0.34), (0.11, 0.40), (0.24, 0.31), (0.37, 0.38), (0.49, 0.29), (0.59, 0.33), (0.70, 0.66)].map { at($0.0, $0.1) }
let line = polyline(points)
let tip = points.last!

// 线下的白色面积：往下渐隐，靠近峰顶的右边缘也渐隐（不留一道竖直的边）
let area = polyline(points)
area.addLine(to: CGPoint(x: tip.x, y: body.minY))
area.addLine(to: CGPoint(x: points[0].x, y: body.minY))
area.closeSubpath()
ctx.saveGState()
ctx.beginTransparencyLayer(auxiliaryInfo: nil)
ctx.addPath(area)
ctx.clip()
ctx.drawLinearGradient(gradient([rgb(0xFFFFFF, 0.30), rgb(0xFFFFFF, 0)], [0, 1]),
                       start: CGPoint(x: 0, y: tip.y), end: CGPoint(x: 0, y: body.minY + 60), options: [])
ctx.setBlendMode(.destinationOut)
ctx.drawLinearGradient(gradient([rgb(0x000000, 0), rgb(0x000000, 1)], [0, 1]),
                       start: CGPoint(x: tip.x - 180, y: 0), end: CGPoint(x: tip.x + 4, y: 0), options: [.drawsAfterEndLocation])
ctx.endTransparencyLayer()
ctx.restoreGState()

// ── 4. 哨兵的雷达：扫描尾迹（扫描臂指向右上，尾迹往逆时针方向渐淡）+ 两圈波纹 ──
let sweepRadius: CGFloat = 205, arm = CGFloat.pi * 0.22, trail: CGFloat = 1.45
let slices = 160
for i in 0..<slices {
    let a0 = arm + trail * CGFloat(i) / CGFloat(slices)
    let a1 = arm + trail * CGFloat(i + 1) / CGFloat(slices) + 0.004
    let wedge = CGMutablePath()
    wedge.move(to: tip)
    wedge.addArc(center: tip, radius: sweepRadius, startAngle: a0, endAngle: a1, clockwise: false)
    wedge.closeSubpath()
    ctx.addPath(wedge)
    ctx.setFillColor(rgb(0xFFFFFF, 0.34 * pow(1 - CGFloat(i) / CGFloat(slices), 2)))
    ctx.fillPath()
}
for (r, alpha, width) in [(CGFloat(112), CGFloat(0.65), CGFloat(9)), (sweepRadius, CGFloat(0.26), CGFloat(7))] {
    ctx.setStrokeColor(rgb(0xFFFFFF, alpha))
    ctx.setLineWidth(width)
    ctx.strokeEllipse(in: circle(tip, r))
}

// ── 5. 白色走势线：先一层带颜色的投影让它浮起来，再一层白色光晕 ──
ctx.saveGState()
ctx.setShadow(offset: CGSize(width: 0, height: -10), blur: 24, color: rgb(palette.lineShadow, 0.55))
stroke(line, width: 38, color: rgb(0xFFFFFF))
ctx.restoreGState()
ctx.saveGState()
ctx.setShadow(offset: .zero, blur: 26, color: rgb(0xFFFFFF, 0.7))
stroke(line, width: 38, color: rgb(0xFFFFFF))
ctx.restoreGState()

// ── 6. 峰顶的光点：发光的白色外圈 + 强调色内点 ──
ctx.saveGState()
ctx.setShadow(offset: .zero, blur: 44, color: rgb(0xFFFFFF))
ctx.setFillColor(rgb(0xFFFFFF))
ctx.fillEllipse(in: circle(tip, 40))
ctx.restoreGState()
ctx.saveGState()
ctx.setShadow(offset: .zero, blur: 10, color: rgb(palette.accent, 0.6))
ctx.setFillColor(rgb(palette.accent))
ctx.fillEllipse(in: circle(tip, 19))
ctx.restoreGState()

ctx.restoreGState()  // 取消底板裁剪

// ── 7. 底板内侧一道细亮边 ──
ctx.saveGState()
ctx.addPath(shape)
ctx.clip()
ctx.addPath(shape)
ctx.setStrokeColor(rgb(0xFFFFFF, 0.22))
ctx.setLineWidth(5)
ctx.strokePath()
ctx.restoreGState()

guard let image = ctx.makeImage(),
      let dest = CGImageDestinationCreateWithURL(output as CFURL, UTType.png.identifier as CFString, 1, nil) else {
    fatalError("生成图片失败")
}
CGImageDestinationAddImage(dest, image, nil)
guard CGImageDestinationFinalize(dest) else { fatalError("写不了 \(output.path)") }
print(output.path)
