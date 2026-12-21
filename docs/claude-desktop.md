# Freefall for Claude Desktop (Windows, preview)

Freefall becomes the eyes and hands of Claude Desktop. Claude plans every step
in the user's own Claude conversation; Freefall captures the screen, reads
elements and sends input. No API key and no third-party sign-in are involved.

```
Claude Desktop ──stdio MCP──> freefall desktop (one Python process)
                                ├─ MCP tools (src/freefall/desktop/server.py)
                                ├─ brain: Hub on a free 127.0.0.1 port,
                                │  provider fake:demo, decider local (no model)
                                └─ supervisor ──spawns──> freefall-windows --stay
```

## The process

`python -m freefall.cli desktop [--client PATH] [--log-dir DIR]` is what the
extension's launcher starts. Nothing but JSON-RPC may reach stdout: the
process keeps a private copy of stdout for MCP and points file descriptor 1 at
the log (`%LOCALAPPDATA%\Freefall\claude-desktop\freefall-desktop.log`). The
client's output is piped, never inherited.

The brain listens on a port chosen at start, so a Freefall brain on 8765 is
never touched, and the tools call its session directly (no control port).

## Switches

Set by the user in the extension's settings in Claude Desktop, passed as
environment variables. Claude has no tool to change them. Anything unreadable
keeps actions off and confirmations on.

| Variable | Setting | Allows |
|---|---|---|
| `FREEFALL_DESKTOP_ALLOW_ACTIONS` | Permitir ações reais | background (one app, no real mouse) |
| `FREEFALL_DESKTOP_ALLOW_DRIVE` | Permitir mouse e teclado reais | drive (real mouse and keyboard) |
| `FREEFALL_DESKTOP_CONFIRMATIONS` | Confirmações | on unless exactly false |

Dry-run is always allowed and is the default.

## Tools

| Tool | Does |
|---|---|
| `freefall_status` | client state, scope, mode, allowed modes, halted, last error, log path |
| `freefall_look` | element lines of the target app; a JPEG when asked or when there are none |
| `freefall_apps` | open windows (from `freefall-windows --list-windows`) and installed apps (Get-StartApps) |
| `freefall_target` | choose app or full screen and the mode; opens an installed app by its AppID |
| `freefall_act` | validate every line first (the brain's parser), then run them through the safety gate |
| `freefall_stop` | cancel, let go of everything, back to dry-run |
| `freefall_selftest` | a frame comes back; on Linux the session (display server, window list, accessibility bus) and on macOS the permissions, with `advice`; the packaged test app is read and typed into |
| `freefall_open` | a web link in the default browser, or a file or folder of the home folder in its app |
| `freefall_files` | the newest files of a folder of the home folder |
| `freefall_read` | the text of a PDF or document, or an image, into the conversation |
| `freefall_point` | marks on the user's screen for a few seconds (Linux and macOS); touches nothing |
| `freefall_write` | a new text file (.txt, .md, .csv, .tsv, .json) in the home folder; never replaces a file |

On Linux, Claude Desktop starts extensions without the session's environment
(no `DISPLAY`, and `DBUS_SESSION_BUS_ADDRESS=disabled:`). `server/index.js`
completes each missing or unusable variable from a process above it, then a
process of the user's desktop session, then the standard sockets. The client
also finds the accessibility bus by itself (`AT_SPI_BUS_ADDRESS`, the session
bus at `/run/user/UID/bus`, the `AT_SPI_BUS` property of the X root window).
Without that bus an app can still be targeted on X11 in dry-run and drive
(picture only, `elements_note` in the look); only background is refused.
`freefall-linux --doctor` prints what the session offers as JSON.

## Seeing faster and checking what an action did

- `freefall_look(region=[x, y, w, h])` returns that part of the picture
  enlarged (up to 3x) with the elements inside it; `find="words"` keeps the
  element lines that have those words. `desktop/vision.py` does the picture
  work.
- A picture of a screen that has not changed since the last one sent is not
  sent again in `image: "auto"` (a blinking text cursor counts as unchanged).
- `freefall_act` compares the frame before the lines with the one after:
  `screen: "changed"` with `changed_box`, or `"no change"` with a hint that
  the lines probably missed. After the lines it waits until two frames in a
  row are equal, 0.8 s beyond the first two frames at most (a playing video
  never rests).
- The full screen is captured every 250 ms (an app every 400 ms: its element
  tree is read with each frame).
- On Linux the capsule hides for the instant a full-screen picture is taken
  (`{"cloak": true}` to the bar, then the first frame taken after its
  answer), so Claude's pictures never show it. On Windows the system leaves
  the capsule's window out of captures.
- `freefall_point` draws rings and boxes with a short text over the main
  screen for a few seconds (`freefall_overlay.py marks`, Linux): Claude
  showing where something is without touching it. Full screen scope, main
  monitor.

## The floating capsule

A small capsule shows what Claude is doing (the dot, one line, the mode, a
round stop button). The user drags it anywhere and the place is remembered;
with nothing new to say it shrinks to the dot and fades out. The stop button
is the same as Esc twice. The server feeds it one JSON line per update
(`desktop/overlay.py`).

- Linux: `clients/linux/packaging/overlay/freefall_overlay.py`, GTK 3 and
  cairo on the system's Python.
- Windows: `clients/windows/packaging/overlay/freefall_overlay_win.py`,
  drawn with Pillow into a layered window through ctypes, on the extension's
  own Python. Where Windows allows it (10 2004 and later) the window is
  excluded from screen captures, so Claude's screenshots do not show it.
  `selfcheck` draws a few frames and says whether Windows accepted them; the
  workflow runs it on the Windows runner with the bundled Python.

`freefall_act` stops at the first denied or failed line and lists the lines
that did not run. In dry-run, results say `ok` for lines the client only
planned; the tool adds `simulated` so that is never mistaken for an action.

## The client

`freefall-windows --stay [--frame-ms 400]` keeps a session open without a
request: a frame every interval, commands from the brain run as they come,
until the brain closes the session, the user presses Esc twice, or
`--seconds` (only when given) runs out. It prints
`staying: first frame sent, waiting for commands` once the brain can act, and
`stopped: Esc pressed twice` when the user stopped it.

The supervisor starts it on first use, restarts it with other arguments when
the scope or mode changes (1 to 2 s, no protocol change), stops it after 300 s
without a call, and keeps one at a time. After Esc twice nothing starts again
until the user approves a resume in a Windows dialog (`--dialog`, Phase 3).

## Tests

All run on any OS with fakes:

```
pytest tests/test_desktop_session.py tests/test_desktop_apps.py \
       tests/test_desktop_supervisor.py tests/test_desktop_server.py
cargo test --manifest-path clients/Cargo.toml -p freefall-client-core --lib runner
```

`tests/desktop_fake_client.py` stands in for the client (with an element
table, confirmations and Esc on demand); one test runs the real Rust client
with `--fake` when it is built.

## Still to come

Phase 3 (client): the confirmation dialog (`--confirm ask`), `--drive-consent`,
`--list-windows`, `--dialog`, the test app in the package. Phase 4: the full
`.mcpb` with the three switches, installed and checked on a real PC.

## macOS

`clients/mac/packaging/build-mcpb.sh` builds one package for macOS 14 or
newer, Apple Silicon and Intel, on a Mac (CI job `mcpb (macos)`).

- The client is `freefall-client` (`app/`, Swift) as `runtime/bin/freefall-mac`:
  `Desktop.swift` gives it the command line of the Windows and Linux clients
  (`--stay`, `--list-windows`, `--dialog`, `--doctor`) and `Capsule.swift`
  draws the floating capsule and the marks. Both are left out of the captures
  (`Companions` in `OwnWindows.swift`).
- Two standalone Pythons are packed, one per processor; `server/index.js`
  picks by `process.arch`.
- The user must allow Accessibility and Screen Recording for Claude in
  Privacy & Security, then quit Claude and open it again. Without them only
  the file and link tools work. Input is refused when Esc twice cannot be
  heard.
- Programs are signed ad hoc, with no Apple developer signature or
  notarization: after an update macOS may ask for the permissions again.
- Logs: `~/Library/Logs/FreefallClaude`.
