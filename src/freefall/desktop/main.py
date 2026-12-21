"""`freefall desktop`: the process Claude Desktop starts for the extension.

The MCP stream is this process's stdout, so nothing else may write there.
The first thing run() does is keep a private copy of stdout for MCP and
point file descriptor 1 (and sys.stdout) at the log: a print anywhere in the
brain, or a library writing to fd 1, lands in the log instead of corrupting
the stream. The client's output is always piped, never inherited.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from io import TextIOWrapper
from pathlib import Path

LOG_NAME = "freefall-desktop.log"
LOG_MAX_BYTES = 5 << 20


def default_log_dir() -> Path:
    env = os.environ.get("FREEFALL_DESKTOP_LOG_DIR")
    if env:
        return Path(env)
    base = os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else None
    return Path(base) / "Freefall" / "claude-desktop" if base else Path.home() / ".freefall" / "claude-desktop"


def open_log(log_dir: str | os.PathLike | None):
    folder = Path(log_dir) if log_dir else default_log_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / LOG_NAME
    if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
        path.replace(folder / (LOG_NAME + ".1"))
    return path, open(path, "a", encoding="utf-8", buffering=1)


def take_stdout(log) -> int:
    """A private copy of fd 1 for MCP; fd 1 and sys.stdout now go to `log`."""
    sys.stdout.flush()
    mcp_fd = os.dup(1)
    os.dup2(log.fileno(), 1)
    sys.stdout = log
    return mcp_fd


def run(
    client: str | None = None,
    log_dir: str | None = None,
    *,
    fake: bool = False,
    frame_ms: int = 400,
    idle_s: float = 300.0,
) -> int:
    log_path, log = open_log(log_dir)
    mcp_fd = take_stdout(log)

    def say(line: str) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        log.write(f"{stamp} {line}\n")
        print(line, file=sys.stderr, flush=True)  # Claude Desktop keeps stderr in its MCP log

    # Imported only now: anything these print at import goes to the log.
    import secrets

    import anyio
    from mcp.server.stdio import stdio_server
    from websockets.asyncio.server import serve as listen

    from ..config import load_config
    from ..server import Hub, ws_logger
    from .apps import make_apps
    from .files import Files
    from .server import VERSION, Desktop, build
    from .settings import Settings
    from .supervisor import Supervisor, client_path

    settings = Settings.from_env()
    # No model, no key, nothing hosted: the brain is the safety gate and the
    # command router only. Claude, in Claude Desktop, plans every step.
    cfg = load_config(None, {"provider": "fake:demo", "decider": "local", "stt": "off", "pointer": "off"})
    cfg.confirmations = settings.confirmations
    # This brain serves only the client it starts (which proves the token),
    # so no other program on the computer can open a session on it.
    owner_token = secrets.token_hex(32)
    hub = Hub(cfg, owner_token=owner_token)
    argv = client_path(client)
    sup = Supervisor(hub, argv, fake=fake, frame_ms=frame_ms, idle_s=idle_s, log=say, owner_token=owner_token)
    desktop = Desktop(settings, sup, make_apps(argv[-1]), log_path=str(log_path), files=Files.for_user(argv[-1]))
    from .overlay import Overlay, setup

    bar_python, bar_script = setup(argv[-1], settings.show_bar and not fake, say)
    desktop.bar = Overlay(bar_python, bar_script, on_stop=desktop.stop_by_user, log=say)
    say(
        f"freefall desktop {VERSION}: client {argv[-1]}, modes {settings.allowed_modes()}, "
        f"confirmations {'on' if settings.confirmations else 'off'}"
    )
    listener = None

    async def start_brain():
        nonlocal listener
        # No keepalive pings: the client answers them from the thread that
        # also waits on a confirmation dialog, so a user who took more than
        # 40 s to answer lost the session (seen on Xvfb 19/12/2026). The
        # supervisor already sees the client die (it is our child process).
        listener = await listen(
            hub.websocket, "127.0.0.1", 0, max_size=8 << 20, origins=[None], logger=ws_logger(), ping_interval=None
        )
        port = listener.sockets[0].getsockname()[1]
        sup.brain_url = f"ws://127.0.0.1:{port}/v1/session"
        say(f"brain listening on {sup.brain_url} (provider {cfg.provider}, decider {cfg.decider})")

    async def stop_brain():
        if listener is not None:
            listener.close()
            await listener.wait_closed()
        say("brain stopped")

    server = build(desktop, start_brain, stop_brain)

    async def main():
        out = anyio.wrap_file(TextIOWrapper(os.fdopen(mcp_fd, "wb"), encoding="utf-8"))
        async with stdio_server(stdout=out) as (read, write):
            low = server._mcp_server
            await low.run(read, write, low.create_initialization_options())

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except BaseException as exc:
        say(f"error: {type(exc).__name__}: {exc}")
        raise
    say("freefall desktop: closed")
    return 0
