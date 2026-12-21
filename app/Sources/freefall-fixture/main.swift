import AppKit

// The test app of freefall_selftest on macOS: one small window with a "Name"
// field, a password field holding a known secret and a "Press me" button; the
// same app, and the same lines on stdout, as the Windows and Linux ones:
//
//     ready pid=N           once the window is shown
//     pressed name=TEXT     on every press of the button
//
// It never takes the keyboard from the user and closes by itself after two
// minutes.

let secret = "fixture-secret-7f3a"

final class Fixture: NSObject {
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 360, height: 220),
                          styleMask: [.titled, .closable], backing: .buffered, defer: false)
    let name = NSTextField(string: "")
    let password = NSSecureTextField(string: secret)

    override init() {
        super.init()
        window.title = "Freefall: teste"
        let note = NSTextField(wrappingLabelWithString: "Janela de teste do Freefall para Claude.\nEla fecha sozinha.")
        name.setAccessibilityLabel("Name")
        password.setAccessibilityLabel("Password")
        let button = NSButton(title: "Press me", target: self, action: #selector(press))
        let stack = NSStackView(views: [note, name, password, button])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 10
        stack.edgeInsets = NSEdgeInsets(top: 16, left: 16, bottom: 16, right: 16)
        window.contentView = stack
        name.widthAnchor.constraint(equalToConstant: 300).isActive = true
        password.widthAnchor.constraint(equalToConstant: 300).isActive = true
        window.center()
        window.orderFrontRegardless()
    }

    @objc func press() { say("pressed name=\(name.stringValue)") }
}

func say(_ line: String) {
    print(line)
    fflush(stdout)
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let fixture = Fixture()
DispatchQueue.main.async { say("ready pid=\(getpid())") }
DispatchQueue.main.asyncAfter(deadline: .now() + 120) { exit(0) }
app.run()
