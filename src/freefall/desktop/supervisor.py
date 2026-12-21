"""The client's life cycle for Freefall for Claude Desktop.

One client at a time (the brain's Hub serves one session to an outside
agent). It starts on first use with `--stay`, captures every `frame_ms`,
and is restarted with other arguments when the scope (one app or the full
screen) or the mode changes: no protocol change, 1 to 2 seconds per switch.
It stops after `idle_s` without a call and ends by itself when the brain
closes its session (Claude Desktop closing the server ends the brain).

Esc twice ends the client and halts the supervisor: nothing starts again
until the user approves a resume in a dialog on the computer. Claude has no way
to answer that dialog.
"""

from __future__ import annotations

import asyncio
import collections
import os
import sys
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

# What the client prints (clients/core/src/runner.rs).
READY_LINE = "staying: first frame sent, waiting for commands"
STOPPED_LINE = "stopped: Esc pressed twice"

HALTED_MESSAGE = (
    "stopped by the user (parado pelo usuário): Esc twice or Parar on the bar. Nothing runs until the user "
    "approves resuming in a dialog on the computer."
)
# How long a new app-scope client may take to send its first element table.
# An app without a readable tree just has none: the look shows a picture.
TABLE_WAIT_S = 3.0
RESUME_QUESTION = "Freefall para Claude: o Claude pediu para voltar a controlar o computador. Permitir?"


class Halted(RuntimeError):
    """Esc twice: refused until the user approves a resume."""

    def __init__(self):
        super().__init__(HALTED_MESSAGE)


class ClientFailed(RuntimeError):
    """The client did not start or connect; the message says why."""


@dataclass(frozen=True)
class Scope:
    app: str | None = None  # None: the full screen
    mode: str = "dry-run"

    def describe(self) -> str:
        where = f"app {self.app}" if self.app else "full screen"
        return f"{where}, {self.mode}"


async def ask_with_client_dialog(client: list[str], question: str) -> bool:
    """The client's native Yes/No dialog (`--dialog TEXT`, exit 0 for Yes).
    If the dialog cannot run: no."""
    if sys.platform not in ("win32", "linux", "darwin"):
        return False
    try:
        proc = await asyncio.create_subprocess_exec(
            *client,
            "--dialog",
            question,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        async with asyncio.timeout(70):  # the dialog answers No by itself after 55 s
            return await proc.wait() == 0
    except (OSError, TimeoutError):
        return False


FULL_SCREEN_FRAME_MS = 250


class Supervisor:
    def __init__(
        self,
        hub,
        client: list[str],
        *,
        fake: bool = False,
        frame_ms: int = 400,
        idle_s: float = 300.0,
        start_timeout: float = 20.0,
        client_confirms: bool = True,
        owner_token: str | None = None,
        confirm_resume: Callable[[], Awaitable[bool]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        log: Callable[[str], None] | None = None,
        env: dict | None = None,
    ):
        self.hub = hub
        self.client = list(client)
        self.fake = fake
        self.frame_ms = frame_ms
        self.idle_s = idle_s
        self.start_timeout = start_timeout
        # The client asks in a Windows dialog (`--confirm ask`) instead of
        # denying every confirmation.
        self.client_confirms = client_confirms
        # The brain's owner token, given to our client only (environment,
        # never argv): the client proves it, so this brain serves no other
        # program, and only it may carry the user's Drive consent.
        self.owner_token = owner_token
        self.confirm_resume = confirm_resume or (lambda: ask_with_client_dialog(self.client, RESUME_QUESTION))
        self.clock = clock
        self.log = log or (lambda line: print(line, file=sys.stderr, flush=True))
        self.env = env
        self.brain_url: str | None = None
        self.scope: Scope | None = None
        self.proc: asyncio.subprocess.Process | None = None
        self.halted = False
        self.last_error: str | None = None
        self.output: collections.deque[str] = collections.deque(maxlen=60)
        self.errors: collections.deque[str] = collections.deque(maxlen=60)
        self.last_use = clock()
        self.busy = 0
        self._lock = asyncio.Lock()
        self._readers: list[asyncio.Task] = []
        self._watchdog: asyncio.Task | None = None

    # --- state -----------------------------------------------------------

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    def session(self):
        """The one connected client session, or None."""
        sessions = list(self.hub.sessions)
        return sessions[0] if len(sessions) == 1 else None

    def touch(self) -> None:
        self.last_use = self.clock()

    def args(self, scope: Scope) -> list[str]:
        if self.brain_url is None:
            raise ClientFailed("the brain is not listening yet")
        argv = [*self.client, "--stay", "--brain", self.brain_url, "--mode", scope.mode]
        # The full screen has no element tree to read with each frame, so
        # its frames can come faster: a look and the check after an action
        # then wait less.
        argv += ["--frame-ms", str(self.frame_ms if scope.app else min(self.frame_ms, FULL_SCREEN_FRAME_MS))]
        if scope.app:
            argv += ["--private", scope.app]
        if self.fake:
            argv.append("--fake")
        else:
            # The user's consent is installing the extension and turning on
            # its switches; the screen only reaches this computer's brain,
            # which has no model and no key (docs/claude-desktop.md).
            argv.append("--yes")
        if self.client_confirms:
            argv += ["--confirm", "ask"]
        if scope.mode == "drive":
            # Only reached when the user's "Permitir mouse e teclado reais"
            # switch is on (Settings.refusal runs first).
            argv.append("--drive-consent")
        return argv

    def child_env(self) -> dict | None:
        if self.owner_token is None:
            return self.env
        env = dict(os.environ if self.env is None else self.env)
        env["FREEFALL_OWNER_TOKEN"] = self.owner_token
        env["FREEFALL_OWNER_BRAIN"] = self.brain_url or ""
        return env

    def fixture(self) -> str | list[str] | None:
        """The test app, if packaged: next to the client (runtime/bin) on
        Windows; on Linux a small GTK program (runtime/fixture) run on the
        system Python that has GTK (the one the floating bar uses)."""
        here = os.path.dirname(self.client[-1])
        name = "freefall-fixture.exe" if sys.platform == "win32" else "freefall-fixture"
        path = os.path.join(here, name)
        if os.path.isfile(path):
            return path
        script = os.path.normpath(os.path.join(here, "..", "fixture", "freefall_fixture.py"))
        python = os.environ.get("FREEFALL_OVERLAY_PYTHON")
        if sys.platform == "linux" and python and os.path.isfile(script):
            return [python, "-I", script]
        return None

    async def doctor(self) -> dict | None:
        """What the client's `--doctor` says about this session: the display
        server, X11 and the accessibility bus (Linux), or the permissions
        the user gave (macOS). None where the client
        has no such helper."""
        if sys.platform not in ("linux", "darwin") or self.fake:
            return None
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.client,
                "--doctor",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self.env,
            )
            async with asyncio.timeout(15):
                out, err = await proc.communicate()
        except (OSError, TimeoutError) as exc:
            return dict(error=f"the client's check did not run: {exc or type(exc).__name__}")
        try:
            import json

            report = json.loads(out.decode("utf-8", "replace").strip().splitlines()[-1])
            return report if isinstance(report, dict) else None
        except (ValueError, IndexError):
            return dict(error=(err.decode("utf-8", "replace").strip() or "no answer from the client")[:300])

    # --- life cycle ------------------------------------------------------

    async def ensure(self, scope: Scope):
        """The session for `scope`, starting or restarting the client."""
        self.touch()
        async with self._lock:
            if self.halted:
                raise Halted()
            s = self.session()
            if self.running and self.scope == scope and s is not None:
                return s
            await self._stop_locked()
            return await self._start_locked(scope)

    async def stop_client(self) -> None:
        async with self._lock:
            await self._stop_locked()

    async def resume(self) -> bool:
        """Ask the user (never Claude) whether to resume after Esc twice."""
        if not self.halted:
            return True
        approved = await self.confirm_resume()
        if approved:
            self.halted = False
            self.log("resumed: the user approved in the dialog")
        return approved

    async def close(self) -> None:
        if self._watchdog:
            self._watchdog.cancel()
        await self.stop_client()

    async def _start_locked(self, scope: Scope):
        argv = self.args(scope)
        self.log(f"starting client: {scope.describe()}")
        self.output.clear()
        self.errors.clear()
        self.last_error = None
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                # Never inherited: this process's stdout is the MCP stream.
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self.child_env(),
                **_no_window(),
            )
        except OSError as exc:
            self.last_error = f"cannot start the client: {exc}"
            raise ClientFailed(self.last_error) from None
        self.scope = scope
        proc = self.proc
        self._readers = [
            asyncio.create_task(self._read(proc.stdout, self.output, watch=True)),
            asyncio.create_task(self._read(proc.stderr, self.errors, watch=False)),
        ]
        if self._watchdog is None or self._watchdog.done():
            self._watchdog = asyncio.create_task(self._idle_loop())
        loop = asyncio.get_running_loop()
        end = loop.time() + self.start_timeout
        while loop.time() < end:
            s = self.session()
            if s is not None and s.ring.newest() is not None:
                if scope.app:
                    # The client reads the app's elements right after its first
                    # frame; a look before they arrive would show none.
                    await self._first_table(s, loop.time() + TABLE_WAIT_S)
                return s
            if proc.returncode is not None:
                break
            await asyncio.sleep(0.05)
        if proc.returncode is None:
            # Connected late or never: do not leave it behind.
            await self._stop_locked()
            detail = next((e for e in reversed(self.errors) if e.startswith("error:")), "")
            self.last_error = f"the client did not send a screen within {self.start_timeout:.0f} s" + (
                f": {detail.removeprefix('error:').strip()}" if detail else ""
            )
        else:
            await asyncio.gather(*self._readers, return_exceptions=True)
            self.last_error = self._exit_reason(proc.returncode)
            self.proc = None
        self.scope = None
        raise ClientFailed(self.last_error)

    @staticmethod
    async def _first_table(s, until: float) -> None:
        loop = asyncio.get_running_loop()
        while s.elements.received == 0 and loop.time() < until:
            await asyncio.sleep(0.02)

    async def _stop_locked(self) -> None:
        proc = self.proc
        s = self.session()
        if s is not None and getattr(s, "ws", None) is not None:
            # A staying client ends when the brain closes its session.
            try:
                await s.ws.close(1000, "Freefall for Claude Desktop switched or stopped")
            except Exception:
                pass
        if proc is not None and proc.returncode is None:
            try:
                async with asyncio.timeout(5):
                    await proc.wait()
            except TimeoutError:
                proc.kill()
                await proc.wait()
        if self._readers:
            await asyncio.gather(*self._readers, return_exceptions=True)
            self._readers = []
        # The Hub drops the session once its socket is closed.
        loop = asyncio.get_running_loop()
        end = loop.time() + 3
        while self.hub.sessions and loop.time() < end:
            await asyncio.sleep(0.02)
        self.proc = None  # only now: `running` stays true until the session is gone
        self.scope = None

    def _exit_reason(self, code: int) -> str:
        detail = " | ".join(list(self.errors)[-4:]) or " | ".join(list(self.output)[-3:])
        return f"the client exited with code {code}" + (f": {detail}" if detail else "")

    async def _read(self, stream, keep: collections.deque, watch: bool) -> None:
        while True:
            raw = await stream.readline()
            if not raw:
                return
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            keep.append(line)
            self.log(("client: " if watch else "client stderr: ") + line)
            if watch and line == STOPPED_LINE:
                self.halted = True
                self.last_error = HALTED_MESSAGE
            elif not watch and line.startswith("error:") and not self.halted:
                self.last_error = line.removeprefix("error:").strip()

    async def _idle_loop(self) -> None:
        tick = max(0.05, min(5.0, self.idle_s / 4))
        while True:
            await asyncio.sleep(tick)
            if self.running and not self.busy and self.clock() - self.last_use >= self.idle_s:
                self.log(f"stopping the client: no call for {self.idle_s:.0f} s")
                await self.stop_client()


def _no_window() -> dict:
    if sys.platform == "win32":
        import subprocess

        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def client_name(platform: str | None = None) -> str:
    platform = platform or sys.platform
    if platform == "win32":
        return "freefall-windows.exe"
    if platform == "linux":
        return "freefall-linux"
    if platform == "darwin":
        return "freefall-mac"
    return "freefall-windows"


def client_path(explicit: str | None = None) -> list[str]:
    """The client to run: --client, else FREEFALL_DESKTOP_CLIENT, else the
    binary in the extension's runtime/bin."""
    path = explicit or os.environ.get("FREEFALL_DESKTOP_CLIENT")
    if not path:
        name = client_name()
        here = os.path.dirname(sys.executable)
        # Windows: runtime/brain/python/python.exe -> runtime/bin/freefall-windows.exe
        # (the layout build-mcpb.ps1 makes); runtime/python/ as a fallback.
        # Linux: runtime/brain/python/bin/python3 -> runtime/bin/freefall-linux
        # (build-mcpb.sh); macOS: runtime/brain/python-arm64/bin/python3 -> runtime/bin/freefall-mac.
        candidates = [
            os.path.join(here, "..", "..", "bin", name),
            os.path.join(here, "..", "bin", name),
            os.path.join(here, "..", "..", "..", "bin", name),
        ]
        candidates = [os.path.normpath(c) for c in candidates]
        path = next((c for c in candidates if os.path.isfile(c)), candidates[0])
    return [os.path.normpath(path)]
