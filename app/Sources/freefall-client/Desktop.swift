import AppKit
import FreefallClient
import FreefallCore
import PDFKit

/// The Mac side of "Freefall para Claude" (src/freefall/desktop): the same
/// command line as the Windows and Linux clients, so one supervisor drives
/// all three.
///
///   --stay --brain URL --mode M --frame-ms N [--private APP] --yes [--confirm ask] [--drive-consent]
///   --list-windows      open windows as JSON
///   --dialog TEXT       a Yes/No question; exit 0 yes, 1 no or no answer, 2 cannot show it
///   --doctor            the macOS permissions as JSON
///   --pdf-text FILE FIRST LAST   the text of a PDF's pages
///   bar | marks | demo | selfcheck DIR   the floating capsule (Capsule.swift)
enum Desktop {
    static let ready = "staying: first frame sent, waiting for commands"
    static let stoppedLine = "stopped: Esc pressed twice"
    static let answerSeconds = 55.0
    static let title = "Freefall para Claude"
    static let settingsPath = "Ajustes do Sistema > Privacidade e Segurança"

    static func handles(_ argv: [String]) -> Bool {
        guard let first = argv.first else { return false }
        return ["--stay", "--list-windows", "--dialog", "--doctor", "--pdf-text", "bar", "marks", "demo", "selfcheck"].contains(first)
    }

    static func run(_ argv: [String]) -> Never {
        setvbuf(stdout, nil, _IOLBF, 0)
        let rest = Array(argv.dropFirst())
        switch argv[0] {
        case "--stay": stay(rest)
        case "--list-windows": listWindows()
        case "--dialog": Question.run(rest.joined(separator: " "))
        case "--doctor": doctor()
        case "--pdf-text": pdfText(rest)
        case "marks": MarksOverlay.run()
        case "selfcheck": CapsuleCheck.run(rest.first)
        default: CapsuleBar.run(demo: argv[0] == "demo")
        }
    }

    static func die(_ message: String, code: Int32 = 1) -> Never {
        FileHandle.standardError.write(Data("error: \(message)\n".utf8))
        exit(code)
    }

    /// Whether this process belongs to a login session with a screen.
    static var hasScreen: Bool { CGSessionCopyCurrentDictionary() != nil && !NSScreen.screens.isEmpty }

    // MARK: - --stay

    struct StayOptions {
        var brain: URL?
        var mode: InputMode = .dryRun
        var frameMs = 400.0
        var app: String?
        var yes = false
        var ask = false
        var driveConsent = false

        /// nil and the reason when the command line is not understood.
        static func parse(_ argv: [String]) -> (StayOptions?, String) {
            var o = StayOptions()
            var i = 0
            func value() -> String? {
                i += 1
                return i < argv.count ? argv[i] : nil
            }
            while i < argv.count {
                let key = argv[i]
                switch key {
                case "--brain":
                    guard let v = value(), let u = URL(string: v), u.scheme == "ws" else { return (nil, "bad --brain URL") }
                    // Only a brain on this computer: the screen goes nowhere else.
                    guard ["127.0.0.1", "localhost", "::1"].contains(u.host ?? "") else { return (nil, "--brain must be on this computer") }
                    o.brain = u
                case "--mode":
                    guard let v = value(), let m = InputMode(rawValue: v), m != .guide else { return (nil, "bad --mode") }
                    o.mode = m
                case "--frame-ms":
                    guard let v = value().flatMap(Double.init), v >= 50, v <= 10_000 else { return (nil, "bad --frame-ms") }
                    o.frameMs = v
                case "--private":
                    guard let v = value(), !v.isEmpty else { return (nil, "--private needs an app") }
                    o.app = v
                case "--confirm":
                    guard let v = value(), ["ask", "no"].contains(v) else { return (nil, "bad --confirm (ask|no)") }
                    o.ask = v == "ask"
                case "--yes": o.yes = true
                case "--drive-consent": o.driveConsent = true
                default: return (nil, "unknown option \(key)")
                }
                i += 1
            }
            guard o.brain != nil else { return (nil, "--stay needs --brain") }
            guard o.yes else { return (nil, "--stay needs --yes: the screen is sent to the brain") }
            if o.mode == .drive, !o.driveConsent { return (nil, "drive mode needs --drive-consent (it moves the real pointer)") }
            if o.mode == .background, o.app == nil { return (nil, "background mode needs --private APP") }
            return (o, "")
        }
    }

    static var session: ClientSession?
    static var activity: NSObjectProtocol?

    static func missingPermissions() -> String? {
        var missing: [String] = []
        if !CGPreflightScreenCaptureAccess() {
            CGRequestScreenCaptureAccess()
            missing.append("Gravação de Tela (Screen Recording)")
        }
        if !AXPermission.check(prompt: true) { missing.append("Acessibilidade (Accessibility)") }
        guard !missing.isEmpty else { return nil }
        return "macOS permission missing: \(missing.joined(separator: " and ")). Turn it on for Claude in \(settingsPath)"
    }

    static func stay(_ argv: [String]) -> Never {
        let (parsed, why) = StayOptions.parse(argv)
        guard let o = parsed, let brain = o.brain else { die(why, code: 2) }
        guard hasScreen else { die("no graphical session: nobody is logged in on this Mac's screen") }
        if let missing = missingPermissions() { die(missing) }
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        // Never napped while it serves Claude: a slow timer is a slow answer.
        activity = ProcessInfo.processInfo.beginActivity(options: [.userInitiatedAllowingIdleSystemSleep, .latencyCritical],
                                                         reason: "Claude is using this computer")
        var cfg = SessionConfig()
        cfg.brainURL = brain
        cfg.mode = o.mode
        cfg.driveConsent = o.driveConsent
        cfg.targetApp = o.app
        cfg.captureMode = o.app == nil ? .screen : .app
        cfg.flyToTargets = false
        cfg.sendsMicrophone = false
        let env = ProcessInfo.processInfo.environment
        if let token = env["FREEFALL_OWNER_TOKEN"], !token.isEmpty, env["FREEFALL_OWNER_BRAIN"] == brain.absoluteString {
            cfg.ownerToken = token
        }
        // The server waits for a frame newer than each action: a still
        // screen sends one every interval too.
        cfg.capture.maxFPS = max(1, 1000 / o.frameMs)
        cfg.capture.heartbeat = o.frameMs / 1000 * 0.8
        cfg.capture.maxEdge = 1600
        cfg.capture.jpegQuality = 0.75
        cfg.autoConfirm = false
        if o.ask {
            cfg.confirmCountdown = answerSeconds
            cfg.askConfirm = { request, answer in
                ask("O Claude quer fazer isto no seu computador:\n\n\(request.summary)", answer)
            }
        }
        let s = ClientSession(config: cfg, overlay: nil)
        var frames = 0
        var over = false
        func end(_ line: String, error: Bool = false) {
            guard !over else { return }
            over = true
            if error { FileHandle.standardError.write(Data("error: \(line)\n".utf8)) } else { print(line) }
            // A moment for the last message (the brain hears of a stop first).
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) {
                s.close()
                exit(error ? 1 : 0)
            }
        }
        s.events.log = { line in
            print(line)
            if line.contains("frame held") || line.contains("Allow Accessibility") {
                FileHandle.standardError.write(Data("error: \(line)\n".utf8))
            }
            if line.contains("input tap unavailable"), o.mode != .dryRun {
                end("Esc twice cannot be heard, so nothing runs. macOS permission missing: Monitoramento de Entrada (Input "
                    + "Monitoring). Turn it on for Claude in \(settingsPath)", error: true)
            }
        }
        s.events.error = { e in FileHandle.standardError.write(Data("error: \(e.code): \(e.message)\n".utf8)) }
        s.events.frame = { _ in
            frames += 1
            if frames == 1 { print(ready) }
        }
        s.events.commandDone = { c, out in
            if !out.ok { print("line failed: \(out.error ?? "?") (\(out.via))") }
        }
        s.events.killed = { end(stoppedLine) }
        s.events.disconnected = { why in
            if frames > 0 { end("stay ended: \(why)") } else { end("the session ended before the first frame: \(why)", error: true) }
        }
        session = s
        s.start()
        followCompanions()
        app.run()
        exit(0)
    }

    /// The capture filter names the processes it leaves out: when the bar,
    /// the marks or a dialog start or end, have it built again.
    static func followCompanions() {
        var known: Set<pid_t> = []
        let t = Timer(timeInterval: 0.5, repeats: true) { _ in
            let now = Set(NSWorkspace.shared.runningApplications.map(\.processIdentifier).filter { Companions.contains($0) })
            if !now.subtracting(known).isEmpty {
                NotificationCenter.default.post(name: DrawOverlayController.windowsChanged, object: nil)
            }
            known = now
        }
        RunLoop.main.add(t, forMode: .common)
    }

    /// The question in a process of its own, so this one keeps serving frames.
    static func ask(_ text: String, _ answer: @escaping (Bool) -> Void) {
        let p = Process()
        p.executableURL = Bundle.main.executableURL ?? URL(fileURLWithPath: CommandLine.arguments[0])
        p.arguments = ["--dialog", text]
        var env = ProcessInfo.processInfo.environment
        env["FREEFALL_OWNER_TOKEN"] = nil
        p.environment = env
        p.standardOutput = FileHandle.nullDevice
        p.standardInput = FileHandle.nullDevice
        p.terminationHandler = { done in
            let ok = done.terminationReason == .exit && done.terminationStatus == 0
            DispatchQueue.main.async { answer(ok) }
        }
        do { try p.run() } catch { answer(false) }
    }

    // MARK: - Helpers

    static func json(_ value: Any) -> String {
        let data = (try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys])) ?? Data("null".utf8)
        return String(decoding: data, as: UTF8.self)
    }

    /// Open windows, front to back. `exe` is the name the client accepts as
    /// --private; `class` is the bundle identifier.
    static func listWindows() -> Never {
        let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
        var out: [[String: Any]] = []
        var shown: Set<pid_t> = []
        for w in info {
            guard (w[kCGWindowLayer as String] as? Int) == 0,
                  let pid = (w[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value,
                  ((w[kCGWindowAlpha as String] as? NSNumber)?.doubleValue ?? 1) > 0,
                  let b = w[kCGWindowBounds as String] as? [String: CGFloat], (b["Width"] ?? 0) >= 60, (b["Height"] ?? 0) >= 40,
                  !Companions.contains(pid), let app = NSRunningApplication(processIdentifier: pid), app.activationPolicy != .prohibited
            else { continue }
            let title = w[kCGWindowName as String] as? String ?? ""
            if app.activationPolicy != .regular, title.isEmpty { continue }
            shown.insert(pid)
            out.append(row(app, title: title, minimized: false))
        }
        // Apps whose windows are all minimized or hidden.
        for app in NSWorkspace.shared.runningApplications where app.activationPolicy == .regular && !shown.contains(app.processIdentifier) {
            let windows = AXPermission.trusted ? AXNode.application(pid: app.processIdentifier).windows : []
            let minimized = windows.first { ($0.attr(kAXMinimizedAttribute) as? Bool) == true }
            if app.isHidden || minimized != nil { out.append(row(app, title: minimized?.title ?? "", minimized: true)) }
        }
        print(json(Array(out.prefix(80))))
        exit(0)
    }

    static func row(_ app: NSRunningApplication, title: String, minimized: Bool) -> [String: Any] {
        [
            "exe": app.localizedName ?? app.executableURL?.lastPathComponent ?? "?", "title": title,
            "pid": Int(app.processIdentifier), "class": app.bundleIdentifier ?? "", "minimized": minimized, "elevated": false,
        ]
    }

    /// What this Mac lets the client do. Asks for nothing.
    static func doctor() -> Never {
        func item(_ ok: Bool, _ name: String) -> [String: Any] {
            ok ? ["ok": true] : ["ok": false, "error": "\(name) is off for Claude in \(settingsPath)"]
        }
        let v = ProcessInfo.processInfo.operatingSystemVersion
        #if arch(arm64)
        let chip = "Apple Silicon"
        #else
        let chip = "Intel"
        #endif
        print(json([
            "display": hasScreen ? "macos" : "none",
            "system": "macOS \(v.majorVersion).\(v.minorVersion).\(v.patchVersion), \(chip)",
            "screen_recording": item(CGPreflightScreenCaptureAccess(), "Gravação de Tela (Screen Recording)"),
            "accessibility": item(AXPermission.trusted, "Acessibilidade (Accessibility)"),
            "input": item(AXPermission.trusted || CGPreflightListenEventAccess(), "Monitoramento de Entrada (Input Monitoring)"),
        ] as [String: Any]))
        exit(0)
    }

    static func pdfText(_ argv: [String]) -> Never {
        guard argv.count == 3, let first = Int(argv[1]), let last = Int(argv[2]), first >= 1, last >= first else {
            die("--pdf-text FILE FIRST LAST", code: 2)
        }
        guard let doc = PDFDocument(url: URL(fileURLWithPath: argv[0])), !doc.isLocked else { die("this PDF cannot be opened") }
        var pages: [String] = []
        for i in (first - 1)..<max(first - 1, min(last, doc.pageCount)) { pages.append(doc.page(at: i)?.string ?? "") }
        FileHandle.standardOutput.write(Data(pages.joined(separator: "\n\u{0C}").utf8))
        exit(0)
    }
}

/// The confirmation: a native alert. Não is the default (Return and Esc
/// answer it) and no answer in time is a Não. Sim takes a click.
enum Question {
    static func make(_ text: String) -> (NSAlert, NSTextField) {
        // The server's question carries its own closing line; the alert has
        // buttons and a countdown for that.
        var body = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if let cut = body.range(of: "\n\nPermitir?", options: .backwards) { body = String(body[..<cut.lowerBound]) }
        let alert = NSAlert()
        alert.messageText = "O Claude pede sua permissão"
        alert.informativeText = body
        alert.alertStyle = .warning
        alert.addButton(withTitle: "Não").keyEquivalent = "\r"
        alert.addButton(withTitle: "Sim").keyEquivalent = ""
        let count = NSTextField(labelWithString: "Sem resposta em \(Int(Desktop.answerSeconds)) s, a resposta é Não.")
        count.font = .systemFont(ofSize: 11)
        count.textColor = .secondaryLabelColor
        count.alignment = .center
        count.frame = NSRect(x: 0, y: 0, width: 260, height: 16)
        alert.accessoryView = count
        alert.window.title = Desktop.title
        alert.window.level = .modalPanel
        alert.window.sharingType = .none
        alert.window.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        return (alert, count)
    }

    static func run(_ text: String) -> Never {
        guard Desktop.hasScreen, !text.isEmpty else { exit(2) }
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let (alert, count) = make(text)
        let until = Date().addingTimeInterval(Desktop.answerSeconds)
        let timer = Timer(timeInterval: 0.25, repeats: true) { _ in
            let left = until.timeIntervalSinceNow
            if left <= 0 { exit(1) }
            count.stringValue = "Sem resposta em \(Int(left.rounded(.up))) s, a resposta é Não."
        }
        RunLoop.main.add(timer, forMode: .common)
        RunLoop.main.add(timer, forMode: .modalPanel)
        NSEvent.addLocalMonitorForEvents(matching: .keyDown) { event in
            if event.keyCode == 53 { exit(1) }
            return event
        }
        app.activate(ignoringOtherApps: true)
        exit(alert.runModal() == .alertSecondButtonReturn ? 0 : 1)
    }
}
