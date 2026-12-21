import AppKit

/// The floating capsule on macOS: the same look, motion and protocol as the
/// Linux and Windows ones (clients/linux/packaging/overlay). One line: the
/// dot, what Claude is doing, the mode in a quieter tone and a round stop
/// button. Its width follows the text; with nothing new to say it shrinks to
/// the dot, then fades out, and it opens again under the pointer.
final class CapsuleModel {
    typealias RGB = (CGFloat, CGFloat, CGFloat)

    static let height: CGFloat = 40
    static let minWidth: CGFloat = 150
    static let maxWidth: CGFloat = 440
    static let shrinkAfter = 3.5
    static let hideAfter = 14.0
    static let modeNames = ["dry-run": "Teste", "background": "Segundo plano", "drive": "Mouse real"]
    static let colors: [String: (RGB, RGB)] = [
        "working": ((0.85, 0.47, 0.34), (0.98, 0.72, 0.45)),
        "idle": ((0.36, 0.62, 0.52), (0.58, 0.82, 0.70)),
        "confirm": ((0.95, 0.70, 0.20), (1.00, 0.86, 0.45)),
        "stopped": ((0.80, 0.27, 0.27), (0.95, 0.48, 0.42)),
    ]

    var state = "idle", mode = "dry-run", text = "Pronto", oldText = ""
    var textK: CGFloat = 1, width = CapsuleModel.height, openK: CGFloat = 0, showK: CGFloat = 0
    var stopK: CGFloat = 0, stopShow: CGFloat = 1, pressedK: CGFloat = 0
    var inner = CapsuleModel.colors["idle"]!.0, outer = CapsuleModel.colors["idle"]!.1
    var t = 0.0, lastActivity = 0.0
    var visible = false, hover = false, hoverStop = false

    func set(state: String, mode: String, text: String) {
        if !visible {
            oldText = ""
            self.text = text
            textK = 1
        } else if text != self.text {
            oldText = self.text
            self.text = text
            textK = 0
        }
        self.state = state
        self.mode = mode
        lastActivity = t
        visible = true
    }

    var busy: Bool { hover || state == "working" || state == "confirm" }
    var wantsOpen: Bool { busy || t - lastActivity < Self.shrinkAfter }
    var wantsShown: Bool { visible && (busy || t - lastActivity < Self.hideAfter) }
    var modeName: String { Self.modeNames[mode] ?? mode }

    // MARK: Layout

    static func styled(_ s: String, size: CGFloat, weight: NSFont.Weight, color: NSColor = .white) -> NSAttributedString {
        let p = NSMutableParagraphStyle()
        p.lineBreakMode = .byTruncatingTail
        return NSAttributedString(string: s, attributes: [.font: NSFont.systemFont(ofSize: size, weight: weight),
                                                          .foregroundColor: color, .paragraphStyle: p])
    }

    var modeWidth: CGFloat { ceil(Self.styled(modeName, size: 11.5, weight: .regular).size().width) }

    /// The main line is cut with "…" so the mode and the stop button always fit.
    func mainWidth(_ s: String) -> CGFloat {
        min(ceil(Self.styled(s, size: 13, weight: .semibold).size().width) + 1, Self.maxWidth - 40 - 12 - modeWidth - 10 - 34)
    }

    var openWidth: CGFloat {
        let stop: CGFloat = state == "stopped" ? 8 : 34
        return max(Self.minWidth, min(Self.maxWidth, 40 + mainWidth(text) + 12 + modeWidth + 10 + stop))
    }

    func stopCenter(_ o: CGPoint) -> CGPoint { CGPoint(x: o.x + width - Self.height / 2, y: o.y + Self.height / 2) }

    func overStop(_ p: CGPoint, _ o: CGPoint) -> Bool {
        guard state != "stopped", openK >= 0.6 else { return false }
        let c = stopCenter(o)
        return hypot(p.x - c.x, p.y - c.y) <= 15
    }

    func inside(_ p: CGPoint, _ o: CGPoint) -> Bool { CGRect(x: o.x, y: o.y, width: width, height: Self.height).contains(p) }

    // MARK: Motion

    static func ease(_ now: CGFloat, _ target: CGFloat, _ dt: Double, _ speed: Double) -> CGFloat {
        abs(target - now) < 0.002 ? target : now + (target - now) * CGFloat(1 - exp(-dt * speed))
    }

    static func mix(_ a: RGB, _ b: RGB, _ k: CGFloat) -> RGB { (a.0 + (b.0 - a.0) * k, a.1 + (b.1 - a.1) * k, a.2 + (b.2 - a.2) * k) }

    func step(_ dt: Double) {
        t += dt
        let open = openWidth
        width = Self.ease(width, wantsOpen ? open : Self.height, dt, 13)
        openK = max(0, min(1, (width - Self.height) / (max(open, Self.height + 1) - Self.height)))
        showK = Self.ease(showK, wantsShown ? 1 : 0, dt, 9)
        textK = Self.ease(textK, 1, dt, 11)
        stopK = Self.ease(stopK, hoverStop ? 1 : 0, dt, 18)
        stopShow = Self.ease(stopShow, state == "stopped" ? 0 : 1, dt, 12)
        let (i, o) = Self.colors[state] ?? Self.colors["idle"]!
        let k = CGFloat(1 - exp(-dt * 8))
        inner = Self.mix(inner, i, k)
        outer = Self.mix(outer, o, k)
    }

    // MARK: Drawing (a flipped context: y grows down)

    static func color(_ c: RGB, _ a: CGFloat) -> CGColor { CGColor(srgbRed: c.0, green: c.1, blue: c.2, alpha: max(0, min(1, a))) }

    static func rounded(_ r: CGRect, _ radius: CGFloat) -> CGPath {
        let k = max(0, min(radius, r.width / 2, r.height / 2))
        return CGPath(roundedRect: r, cornerWidth: k, cornerHeight: k, transform: nil)
    }

    static func disc(_ cg: CGContext, _ c: CGPoint, _ r: CGFloat, _ fill: CGColor) {
        cg.setFillColor(fill)
        cg.fillEllipse(in: CGRect(x: c.x - r, y: c.y - r, width: 2 * r, height: 2 * r))
    }

    static func gradient(_ stops: [(CGFloat, CGColor)]) -> CGGradient? {
        CGGradient(colorsSpace: CGColorSpace(name: CGColorSpace.sRGB), colors: stops.map(\.1) as CFArray, locations: stops.map(\.0))
    }

    func drawOrb(_ cg: CGContext, _ c: CGPoint, _ size: CGFloat) {
        let speed = ["working": 2.6, "confirm": 4.0, "stopped": 0.0][state] ?? 1.0
        let pulse = speed > 0 ? CGFloat(0.5 + 0.5 * sin(t * speed)) : 1
        let glow = size * (0.36 + 0.10 * pulse)
        for i in stride(from: 6, to: 0, by: -1) {
            Self.disc(cg, c, glow * (0.55 + CGFloat(i) * 0.09), Self.color(outer, 0.05 * CGFloat(i) * (0.6 + 0.4 * pulse)))
        }
        Self.disc(cg, c, size * 0.22, Self.color(inner, 1))
        if state == "working" || state == "confirm" {
            let a = CGFloat((t * (state == "working" ? 3.2 : 1.6)).truncatingRemainder(dividingBy: 2 * .pi))
            cg.setLineWidth(2)
            cg.setLineCap(.round)
            cg.setStrokeColor(Self.color(outer, 0.95))
            cg.beginPath()
            cg.addArc(center: c, radius: size * 0.40, startAngle: a, endAngle: a + .pi * 0.9, clockwise: false)
            cg.strokePath()
        }
    }

    func draw(_ cg: CGContext, at origin: CGPoint) {
        let h = Self.height, w = width, a = showK
        guard a > 0.01 else { return }
        let o = CGPoint(x: origin.x, y: origin.y + (1 - a) * 8)  // rises into place
        let r = CGRect(x: o.x, y: o.y, width: w, height: h)
        for i in stride(from: 5, to: 0, by: -1) {
            let s = r.insetBy(dx: -CGFloat(i), dy: -CGFloat(i)).offsetBy(dx: 0, dy: 3)
            cg.setFillColor(Self.color((0, 0, 0), 0.035 * a))
            cg.addPath(Self.rounded(s, s.height / 2))
            cg.fillPath()
        }
        cg.saveGState()
        cg.addPath(Self.rounded(r, h / 2))
        cg.clip()
        cg.setFillColor(Self.color((0.085, 0.080, 0.075), 0.94 * a))
        cg.fill(r)
        if let g = Self.gradient([(0, Self.color((1, 1, 1), 0.055 * a)), (0.55, Self.color((1, 1, 1), 0))]) {
            cg.drawLinearGradient(g, start: CGPoint(x: 0, y: r.minY), end: CGPoint(x: 0, y: r.maxY), options: [])
        }
        if state == "working" || state == "confirm", openK > 0.2 {
            let pos = o.x - 80 + CGFloat((t * 150).truncatingRemainder(dividingBy: Double(w + 160)))
            if let g = Self.gradient([(0, Self.color(outer, 0)), (0.5, Self.color(outer, 0.10 * a * openK)), (1, Self.color(outer, 0))]) {
                cg.drawLinearGradient(g, start: CGPoint(x: pos - 70, y: 0), end: CGPoint(x: pos + 70, y: 0), options: [])
            }
        }
        cg.restoreGState()
        cg.addPath(Self.rounded(r.insetBy(dx: 0.5, dy: 0.5), h / 2))
        cg.setLineWidth(1)
        cg.setStrokeColor(Self.color((1, 1, 1), 0.10 * a))
        cg.strokePath()

        cg.saveGState()
        cg.setAlpha(a)
        cg.beginTransparencyLayer(auxiliaryInfo: nil)
        drawOrb(cg, CGPoint(x: o.x + h / 2, y: o.y + h / 2), 28)
        cg.endTransparencyLayer()
        cg.restoreGState()

        let k = openK
        guard k > 0.02 else { return }
        cg.saveGState()
        cg.addPath(Self.rounded(r, h / 2))
        cg.clip()
        let x = o.x + 40
        cg.clip(to: CGRect(x: x, y: o.y, width: max(0, w - 40 - (34 * stopShow + 8 * (1 - stopShow))), height: h))
        func line(_ s: String, size: CGFloat, weight: NSFont.Weight, tint: RGB, alpha: CGFloat, x: CGFloat, width: CGFloat, dy: CGFloat) {
            guard !s.isEmpty, alpha > 0.01 else { return }
            let str = Self.styled(s, size: size, weight: weight, color: NSColor(srgbRed: tint.0, green: tint.1, blue: tint.2, alpha: alpha))
            let th = ceil(str.size().height)
            str.draw(with: CGRect(x: x, y: o.y + (h - th) / 2 + dy, width: width, height: th),
                     options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine])
        }
        let cream: RGB = (0.965, 0.945, 0.918)
        line(oldText, size: 13, weight: .semibold, tint: cream, alpha: (1 - textK) * a * k, x: x, width: mainWidth(oldText), dy: -7 * textK)
        line(text, size: 13, weight: .semibold, tint: cream, alpha: textK * a * k, x: x, width: mainWidth(text), dy: 7 * (1 - textK))
        let tints: [String: RGB] = ["drive": (0.96, 0.64, 0.38), "background": (0.91, 0.77, 0.42)]
        line(modeName, size: 11.5, weight: .regular, tint: tints[mode] ?? (0.66, 0.85, 0.86), alpha: 0.80 * a * k * textK,
             x: x + mainWidth(text) + 12, width: modeWidth + 2, dy: 0.5)
        cg.restoreGState()

        let s = stopShow * k * a
        guard s > 0.02 else { return }
        let c = stopCenter(o)
        Self.disc(cg, c, 12.5 + stopK - 1.5 * pressedK, Self.color(Self.mix((1, 1, 1), (0.86, 0.36, 0.26), stopK), (0.10 + 0.90 * stopK) * s))
        cg.setFillColor(Self.color((1, 1, 1), (0.78 + 0.22 * stopK) * s))
        cg.addPath(Self.rounded(CGRect(x: c.x - 4.2, y: c.y - 4.2, width: 8.4, height: 8.4), 1.6))
        cg.fillPath()
    }
}

/// Always on top, on every Space, never focused, left out of captures.
final class GlassPanel: NSPanel {
    init(frame: NSRect, level: NSWindow.Level) {
        super.init(contentRect: frame, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        isOpaque = false
        backgroundColor = .clear
        hasShadow = false
        hidesOnDeactivate = false
        self.level = level
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
        sharingType = .none
        ignoresMouseEvents = true
        isReleasedWhenClosed = false
        title = Desktop.title
    }

    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
    // The user may leave it anywhere, also over the menu bar.
    override func constrainFrameRect(_ frameRect: NSRect, to screen: NSScreen?) -> NSRect { frameRect }
}

final class CapsuleView: NSView {
    let model: CapsuleModel
    weak var bar: CapsuleBar?

    init(model: CapsuleModel, frame: NSRect) {
        self.model = model
        super.init(frame: frame)
    }

    required init?(coder: NSCoder) { nil }

    override var isFlipped: Bool { true }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    /// The capsule's top-left corner: centered in the window.
    var origin: CGPoint { CGPoint(x: (bounds.width - model.width) / 2, y: (bounds.height - CapsuleModel.height) / 2 - 2) }

    override func draw(_ dirtyRect: NSRect) {
        guard let cg = NSGraphicsContext.current?.cgContext else { return }
        model.draw(cg, at: origin)
    }

    override func mouseDown(with event: NSEvent) { bar?.pressed(convert(event.locationInWindow, from: nil), clicks: event.clickCount) }
    override func mouseDragged(with event: NSEvent) { bar?.dragged() }
    override func mouseUp(with event: NSEvent) { bar?.released(convert(event.locationInWindow, from: nil)) }
}

final class CapsuleBar {
    static let size = NSSize(width: CapsuleModel.maxWidth + 28, height: CapsuleModel.height + 30)
    static var shared: CapsuleBar?

    let model = CapsuleModel()
    let panel: GlassPanel
    let view: CapsuleView
    var timer: Timer?
    var last = 0.0
    var frames = 0
    var grab: (mouse: NSPoint, origin: NSPoint)?
    var moved = false
    var onStopPress = false

    static let stateFile = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/FreefallClaude/bar-position.json")

    init() {
        let frame = NSRect(origin: .zero, size: Self.size)
        panel = GlassPanel(frame: frame, level: .statusBar)
        view = CapsuleView(model: model, frame: frame)
        panel.contentView = view
        view.bar = self
    }

    static func run(demo: Bool) -> Never {
        guard Desktop.hasScreen else { exit(2) }
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let bar = CapsuleBar()
        shared = bar
        if demo {
            let steps = CapsuleCheck.steps
            for (i, s) in steps.enumerated() {
                DispatchQueue.main.asyncAfter(deadline: .now() + 1.5 * Double(i)) { bar.update(s) }
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5 * Double(steps.count)) { exit(0) }
        } else {
            Thread.detachNewThread {
                while let line = readLine() {
                    guard let msg = try? JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any] else { continue }
                    DispatchQueue.main.async { bar.update(msg) }
                }
                exit(0)  // the server is gone
            }
        }
        app.run()
        exit(0)
    }

    func update(_ msg: [String: Any]) {
        // Captures leave this window out, so there is nothing to hide.
        if msg["cloak"] != nil { return }
        let state = msg["state"] as? String ?? "working"
        if state == "off" {
            model.visible = false
            return
        }
        let usual = ["idle": "Pronto", "stopped": "Parado por você"][state] ?? "Trabalhando…"
        let text = (msg["text"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? usual
        model.set(state: state, mode: msg["mode"] as? String ?? "dry-run", text: text.split(whereSeparator: \.isWhitespace).joined(separator: " "))
        show()
    }

    func show() {
        guard timer == nil else { return }
        panel.setFrameOrigin(savedPosition() ?? defaultPosition())
        panel.orderFrontRegardless()
        last = ProcessInfo.processInfo.systemUptime
        let t = Timer(timeInterval: 1 / 60, repeats: true) { [weak self] _ in self?.tick() }
        RunLoop.main.add(t, forMode: .common)
        timer = t
    }

    func tick() {
        let now = ProcessInfo.processInfo.systemUptime
        model.step(max(0, min(0.1, now - last)))
        last = now
        frames += 1
        // Only the capsule itself takes the pointer; around it, clicks go to
        // whatever is underneath.
        let p = view.convert(panel.convertPoint(fromScreen: NSEvent.mouseLocation), from: nil)
        let held = grab != nil || onStopPress
        model.hover = held || model.inside(p, view.origin)
        model.hoverStop = grab == nil && model.overStop(p, view.origin)
        if panel.ignoresMouseEvents == model.hover { panel.ignoresMouseEvents = !model.hover }
        if model.showK <= 0.01, !model.wantsShown {
            panel.orderOut(nil)
            timer?.invalidate()
            timer = nil
            return
        }
        view.needsDisplay = true
    }

    // MARK: Where it sits

    /// Bottom center of the main screen, above the Dock.
    func defaultPosition() -> NSPoint {
        let area = (NSScreen.screens.first ?? NSScreen.main)?.visibleFrame ?? .zero
        return NSPoint(x: area.midX - Self.size.width / 2, y: area.minY + 14)
    }

    /// Where the user left it, if that place is still on a screen.
    func savedPosition() -> NSPoint? {
        guard let data = try? Data(contentsOf: Self.stateFile),
              let o = try? JSONSerialization.jsonObject(with: data) as? [String: Double], let x = o["x"], let y = o["y"] else { return nil }
        let center = NSPoint(x: x + Self.size.width / 2, y: y + Self.size.height / 2)
        return NSScreen.screens.contains { $0.frame.contains(center) } ? NSPoint(x: x, y: y) : nil
    }

    func save() {
        let o = panel.frame.origin
        try? FileManager.default.createDirectory(at: Self.stateFile.deletingLastPathComponent(), withIntermediateDirectories: true)
        try? JSONSerialization.data(withJSONObject: ["x": Double(o.x), "y": Double(o.y)]).write(to: Self.stateFile)
    }

    // MARK: The pointer

    func pressed(_ p: CGPoint, clicks: Int) {
        guard model.inside(p, view.origin) else { return }
        if model.overStop(p, view.origin) {
            onStopPress = true
            model.pressedK = 1
        } else if clicks == 2 {
            // Twice on the capsule: back to its usual place.
            try? FileManager.default.removeItem(at: Self.stateFile)
            panel.setFrameOrigin(defaultPosition())
        } else {
            grab = (NSEvent.mouseLocation, panel.frame.origin)
            moved = false
        }
    }

    func dragged() {
        guard let g = grab else { return }
        let m = NSEvent.mouseLocation
        if hypot(m.x - g.mouse.x, m.y - g.mouse.y) > 2 { moved = true }
        if moved { panel.setFrameOrigin(NSPoint(x: g.origin.x + m.x - g.mouse.x, y: g.origin.y + m.y - g.mouse.y)) }
    }

    func released(_ p: CGPoint) {
        model.pressedK = 0
        if onStopPress, model.overStop(p, view.origin) {
            print("stop")
            update(["state": "stopped", "mode": "dry-run", "text": "Parado por você"])
        }
        onStopPress = false
        if grab != nil, moved { save() }
        grab = nil
    }
}

// MARK: - Marks

/// Rings and boxes over the main screen for a few seconds, each with an
/// optional short text. Clicks pass through.
final class MarksView: NSView {
    struct Mark {
        var box: CGRect?
        var point: CGPoint
        var text: String
    }

    var marks: [Mark] = []
    var t = 0.0
    var alpha: CGFloat = 0

    override var isFlipped: Bool { true }

    /// The marks of one message, in points of a screen `size` big. Marks
    /// without usable numbers are dropped.
    static func parse(_ msg: [String: Any], size: CGSize) -> [Mark] {
        guard let frame = msg["frame"] as? [NSNumber], frame.count == 2, frame[0].doubleValue > 0, frame[1].doubleValue > 0 else { return [] }
        let sx = size.width / CGFloat(frame[0].doubleValue), sy = size.height / CGFloat(frame[1].doubleValue)
        return (msg["marks"] as? [[String: Any]] ?? []).compactMap { m in
            let text = String((m["text"] as? String ?? "").prefix(120))
            if let b = (m["box"] as? [NSNumber])?.map({ CGFloat($0.doubleValue) }), b.count == 4 {
                let r = CGRect(x: b[0] * sx, y: b[1] * sy, width: b[2] * sx, height: b[3] * sy)
                return Mark(box: r, point: CGPoint(x: r.midX, y: r.maxY), text: text)
            }
            guard let x = m["x"] as? NSNumber, let y = m["y"] as? NSNumber else { return nil }
            return Mark(box: nil, point: CGPoint(x: CGFloat(x.doubleValue) * sx, y: CGFloat(y.doubleValue) * sy), text: text)
        }
    }

    override func draw(_ dirtyRect: NSRect) {
        guard let cg = NSGraphicsContext.current?.cgContext else { return }
        let amber: CapsuleModel.RGB = (0.98, 0.62, 0.30)
        let pulse = CGFloat(0.5 + 0.5 * sin(t * 4))
        for m in marks {
            var below = m.point.y + 40
            if let b = m.box {
                let r = b.insetBy(dx: -5 - 3 * pulse, dy: -5 - 3 * pulse)
                for (w, a, c) in [(8.0, 0.25, (0, 0, 0) as CapsuleModel.RGB), (3.5, 1.0, amber)] {
                    cg.setLineWidth(CGFloat(w))
                    cg.setStrokeColor(CapsuleModel.color(c, CGFloat(a) * alpha))
                    cg.addPath(CapsuleModel.rounded(r, 10))
                    cg.strokePath()
                }
                below = r.maxY + 10
            } else {
                CapsuleModel.disc(cg, m.point, 26 + 8 * pulse, CapsuleModel.color(amber, 0.16 * alpha))
                for (w, a, c) in [(8.0, 0.25, (0, 0, 0) as CapsuleModel.RGB), (4.0, 1.0, amber)] {
                    cg.setLineWidth(CGFloat(w))
                    cg.setStrokeColor(CapsuleModel.color(c, CGFloat(a) * alpha))
                    cg.strokeEllipse(in: CGRect(x: m.point.x - 24, y: m.point.y - 24, width: 48, height: 48))
                }
            }
            guard !m.text.isEmpty else { continue }
            let str = CapsuleModel.styled(m.text, size: 14, weight: .semibold, color: NSColor(srgbRed: 0.965, green: 0.945, blue: 0.918, alpha: alpha))
            let w = min(ceil(str.size().width) + 1, 420), h = ceil(str.size().height)
            if below + h + 16 > bounds.height { below = (m.box?.minY ?? m.point.y - 34) - h - 26 }
            let x = max(8, min(bounds.width - w - 36, m.point.x - w / 2 - 14))
            let pill = CGRect(x: x, y: max(8, below), width: w + 28, height: h + 16)
            cg.setFillColor(CapsuleModel.color((0.085, 0.080, 0.075), 0.95 * alpha))
            cg.addPath(CapsuleModel.rounded(pill, pill.height / 2))
            cg.fillPath()
            str.draw(with: CGRect(x: pill.minX + 14, y: pill.minY + 8, width: w, height: h),
                     options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine])
        }
    }
}

enum MarksOverlay {
    static var panel: GlassPanel?

    static func run() -> Never {
        guard Desktop.hasScreen, let screen = NSScreen.screens.first else { exit(2) }
        let input = FileHandle.standardInput.readDataToEndOfFile()
        guard let msg = try? JSONSerialization.jsonObject(with: input) as? [String: Any] else { exit(2) }
        let view = MarksView(frame: NSRect(origin: .zero, size: screen.frame.size))
        view.marks = MarksView.parse(msg, size: screen.frame.size)
        guard !view.marks.isEmpty else { exit(2) }
        let seconds = max(1, min(30, (msg["seconds"] as? NSNumber)?.doubleValue ?? 8))
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let p = GlassPanel(frame: screen.frame, level: .screenSaver)
        p.contentView = view
        p.orderFrontRegardless()
        panel = p
        let start = ProcessInfo.processInfo.systemUptime
        let timer = Timer(timeInterval: 1 / 30, repeats: true) { _ in
            let t = ProcessInfo.processInfo.systemUptime - start
            if t > seconds + 0.4 { exit(0) }
            view.t = t
            view.alpha = CGFloat(min(1, t / 0.25, max(0, (seconds + 0.4 - t) / 0.4)))
            view.needsDisplay = true
        }
        RunLoop.main.add(timer, forMode: .common)
        app.run()
        exit(0)
    }
}

// MARK: - Self check

/// Every state of the capsule, the marks and the question drawn for real,
/// each saved as a PNG when a folder is given.
enum CapsuleCheck {
    static let steps: [[String: Any]] = [
        ["state": "working", "mode": "background", "text": "Abrindo o TextEdit"],
        ["state": "working", "mode": "background", "text": "Digitando “Resumo da reunião de segunda-feira com a equipe toda”"],
        ["state": "confirm", "mode": "drive", "text": "Esperando sua resposta"],
        ["state": "idle", "mode": "drive", "text": "Pronto"],
        ["state": "stopped", "mode": "dry-run", "text": "Parado por você"],
    ]

    static func save(_ view: NSView, _ folder: String?, _ name: String) -> Bool {
        guard let rep = view.bitmapImageRepForCachingDisplay(in: view.bounds) else { return false }
        view.cacheDisplay(in: view.bounds, to: rep)
        // Something was drawn: some pixel is not transparent.
        var drawn = false
        for y in stride(from: 0, to: rep.pixelsHigh, by: 5) where !drawn {
            for x in stride(from: 0, to: rep.pixelsWide, by: 5) where (rep.colorAt(x: x, y: y)?.alphaComponent ?? 0) > 0.5 {
                drawn = true
                break
            }
        }
        if let folder, let png = rep.representation(using: .png, properties: [:]) {
            try? FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
            try? png.write(to: URL(fileURLWithPath: folder).appendingPathComponent(name + ".png"))
        }
        return drawn
    }

    static func run(_ folder: String?) -> Never {
        guard Desktop.hasScreen else { Desktop.die("no screen", code: 2) }
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let bar = CapsuleBar()
        CapsuleBar.shared = bar
        var bad: [String] = []
        for (i, s) in steps.enumerated() {
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.2 * Double(i)) { bar.update(s) }
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.2 * Double(i) + 1.0) {
                if !save(bar.view, folder, "capsule-\(i + 1)-\(s["state"] ?? "")") { bad.append("\(s["state"] ?? "")") }
            }
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.2 * Double(steps.count)) {
            let marks = MarksView(frame: NSRect(x: 0, y: 0, width: 800, height: 450))
            marks.marks = MarksView.parse(["frame": [1600, 900], "marks": [["x": 500, "y": 260, "text": "Clique aqui"],
                                                                         ["box": [900, 420, 420, 120], "text": "Depois preencha este campo"]]],
                                          size: marks.frame.size)
            marks.alpha = 1
            if !save(marks, folder, "marks") { bad.append("marks") }
            let (alert, _) = Question.make("O Claude quer fazer isto no seu computador:\n\nApertar o botão Enviar")
            alert.layout()
            if let v = alert.window.contentView { _ = save(v, folder, "question") }
            let scale = bar.panel.backingScaleFactor
            let hidden = bar.panel.sharingType == .none
            print("\(bad.isEmpty ? "ok" : "failed (\(bad.joined(separator: ", ")))"): \(bar.frames) frames, "
                + "\(Int(CapsuleBar.size.width))x\(Int(CapsuleBar.size.height)) at scale \(scale), hidden from capture: \(hidden)")
            exit(bad.isEmpty && bar.frames > 60 ? 0 : 1)
        }
        app.run()
        exit(0)
    }
}
