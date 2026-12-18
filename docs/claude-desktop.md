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
| `freefall_selftest` | the client starts and a frame comes back |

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
