"""The floating bar: what Claude is doing, with a stop button.

On Linux the bar is a small GTK program (clients/linux/packaging/overlay)
run on the system's own Python, which has PyGObject on Linux desktops; the
brain's Python has no GTK. The same program draws the confirmation card:
the client finds it through FREEFALL_OVERLAY_PYTHON and
FREEFALL_OVERLAY_SCRIPT. On Windows the bar is drawn with Pillow in a
layered window (clients/windows/packaging/overlay) and runs on the
extension's own Python. On macOS it is part of the Mac client itself
(app/Sources/freefall-client/Capsule.swift): `freefall-mac bar`.

This module finds the program, starts it, feeds it one JSON line per update
and hears "stop" when the user presses the stop button. Where the bar
cannot run, or is switched off, nothing is shown and nothing else changes.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from typing import Awaitable, Callable

PYTHON_ENV = "FREEFALL_OVERLAY_PYTHON"
SCRIPT_ENV = "FREEFALL_OVERLAY_SCRIPT"
# How long the bar may take to say it is hidden.
CLOAK_ANSWER_S = 0.5
SCRIPT_NAME = "freefall_overlay.py"
WINDOWS_SCRIPT_NAME = "freefall_overlay_win.py"
# In place of a script: the program draws the bar by itself (macOS).
NATIVE = "native"
PROBE = (
    "import gi; gi.require_version('Gtk', '3.0'); gi.require_version('PangoCairo', '1.0'); "
    "gi.require_foreign('cairo'); import cairo; from gi.repository import Gtk, PangoCairo"
)
CANDIDATES = [f"/usr/bin/python3.{n}" for n in range(14, 9, -1)]


def gtk_python(candidates: list[str] | None = None, run=subprocess.run) -> str | None:
    """The first system Python that imports GTK 3 with cairo, or None."""
    for path in candidates if candidates is not None else ["/usr/bin/python3", *CANDIDATES]:
        if not os.path.isfile(path):
            continue
        try:
            done = run(
                [path, "-I", "-c", PROBE],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if done.returncode == 0:
            return path
    return None


def overlay_script(client: str, name: str = SCRIPT_NAME) -> str | None:
    """runtime/overlay/<name> next to runtime/bin/<client>."""
    here = os.path.dirname(os.path.abspath(client))
    for p in (
        os.path.join(here, "..", "overlay", name),
        os.path.join(here, name),
    ):
        p = os.path.normpath(p)
        if os.path.isfile(p):
            return p
    return None


def _quoted(line: str) -> str | None:
    m = re.search(r'"((?:[^"\\]|\\.)*)"', line)
    return m.group(1).replace("\\n", " ").replace('\\"', '"') if m else None


def describe(line: str) -> str:
    """One command line in plain Portuguese, for the bar."""
    words = line.strip().split()
    if not words:
        return "Trabalhando…"
    verb = words[0].lower()
    if verb == "type":
        text = " ".join((_quoted(line) or "").split())
        text = text if len(text) <= 32 else text[:31] + "…"
        return f"Digitando “{text}”" if text else "Digitando"
    if verb == "press":
        if len(words) > 1 and words[1].startswith("#"):
            return "Clicando num botão"
        key = words[1] if len(words) > 1 else ""
        names = {"return": "Enter", "enter": "Enter", "tab": "Tab", "escape": "Esc", "backspace": "Apagar"}
        return f"Apertando {names.get(key.lower(), key)}"
    return {
        "click": "Clicando",
        "double": "Clicando duas vezes",
        "drag": "Arrastando",
        "scroll": "Rolando a tela",
        "wait": "Esperando a tela",
        "focus": "Selecionando um campo",
        "hold": "Segurando uma tecla",
        "release": "Soltando a tecla",
    }.get(verb, "Trabalhando…")


class Overlay:
    """The bar process. Every method is safe to call when the bar is off or
    gone: updates are then dropped."""

    def __init__(
        self,
        python: str | None,
        script: str | None,
        on_stop: Callable[[], Awaitable[None]] | None = None,
        log: Callable[[str], None] = lambda s: None,
    ):
        self.python = python
        self.script = script
        self.on_stop = on_stop
        self.log = log
        self.proc: asyncio.subprocess.Process | None = None
        self.reader: asyncio.Task | None = None
        self.failed = False
        self.mode = "dry-run"
        self.app: str | None = None
        # Hiding for a screenshot (Linux; on Windows the window is already
        # left out of captures by the system).
        self.cloaked = False
        self._cloak_answer: asyncio.Future | None = None
        self.box: list[float] | None = None  # where the bar is, fractions of the main screen
        self.marks_proc: asyncio.subprocess.Process | None = None

    @staticmethod
    def _argv(program: str, script: str, what: str) -> list[str]:
        return [program, what] if script == NATIVE else [program, "-I", script, what]

    @property
    def available(self) -> bool:
        return bool(self.python and self.script) and not self.failed

    async def _ensure(self) -> bool:
        if not self.available:
            return False
        if self.proc is not None and self.proc.returncode is None:
            return True
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *self._argv(self.python, self.script, "bar"),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                # Windows: python.exe is a console program; no black window.
                **({"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}),
            )
        except OSError as exc:
            self.failed = True
            self.log(f"bar: cannot start: {exc}")
            return False
        self.reader = asyncio.create_task(self._read(self.proc))
        return True

    async def _read(self, proc) -> None:
        while True:
            line = await proc.stdout.readline()
            if not line:
                return
            words = line.decode("utf-8", "replace").split()
            if words[:1] == ["cloaked"] and len(words) >= 2:
                try:
                    self.box = [float(v) for v in words[2:6]] if len(words) >= 6 else self.box
                except ValueError:
                    pass
                if self._cloak_answer is not None and not self._cloak_answer.done():
                    self._cloak_answer.set_result(words[1] == "yes")
                continue
            if line.strip() == b"stop" and self.on_stop is not None:
                self.log("bar: the user pressed Parar")
                try:
                    await self.on_stop()
                except Exception as exc:  # the bar must never break the server
                    self.log(f"bar: stop failed: {exc}")

    async def show(self, state: str, text: str | None = None, mode: str | None = None, app: str | None = ...) -> None:
        if mode is not None:
            self.mode = mode
        if app is not ...:
            self.app = app
        if not await self._ensure():
            return
        msg = dict(state=state, mode=self.mode, app=self.app, text=text)
        try:
            self.proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode())
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, AttributeError):
            self.proc = None

    async def _send(self, msg: dict) -> bool:
        try:
            self.proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode())
            await self.proc.stdin.drain()
            return True
        except (BrokenPipeError, ConnectionResetError, AttributeError):
            self.proc = None
            return False

    async def cloak(self) -> bool:
        """Make the bar invisible for a screenshot. True when a showing bar
        was hidden: the caller then waits for a frame taken after this."""
        if sys.platform != "linux" or self.proc is None or self.proc.returncode is not None:
            return False
        self._cloak_answer = asyncio.get_running_loop().create_future()
        if not await self._send(dict(cloak=True)):
            return False
        self.cloaked = True
        try:
            async with asyncio.timeout(CLOAK_ANSWER_S):
                return bool(await self._cloak_answer)
        except TimeoutError:
            return False

    async def uncloak(self) -> None:
        if self.cloaked:
            self.cloaked = False
            if self.proc is not None and self.proc.returncode is None:
                await self._send(dict(cloak=False))

    async def marks(self, marks: list[dict], frame: list[int], seconds: float) -> str | None:
        """Draw marks over the main screen for `seconds`. None when they are
        showing, else why not."""
        python = self.python or os.environ.get(PYTHON_ENV)
        script = self.script or os.environ.get(SCRIPT_ENV)
        if sys.platform not in ("linux", "darwin") or not python or not script:
            return "marks on the screen cannot be drawn here (on Linux they need the desktop's GTK)"
        await self.clear_marks()
        try:
            proc = await asyncio.create_subprocess_exec(
                *self._argv(python, script, "marks"),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            proc.stdin.write(json.dumps(dict(frame=frame, seconds=seconds, marks=marks), ensure_ascii=False).encode())
            await proc.stdin.drain()
            proc.stdin.close()
        except OSError as exc:
            return f"the marks could not be shown: {exc}"
        self.marks_proc = proc
        return None

    async def clear_marks(self) -> None:
        proc, self.marks_proc = self.marks_proc, None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass

    async def close(self) -> None:
        await self.clear_marks()
        proc, self.proc = self.proc, None
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.stdin.close()
            async with asyncio.timeout(3):
                await proc.wait()
        except (TimeoutError, OSError):
            proc.kill()
            await proc.wait()
        if self.reader is not None:
            self.reader.cancel()


def setup(client: str, enabled: bool, log: Callable[[str], None]) -> tuple[str | None, str | None]:
    """Find the bar's Python and script; on Linux also export them for the
    client's confirmation card. (None, None) where the bar cannot run."""
    if sys.platform == "win32":
        # Drawn with Pillow on the extension's own Python.
        script = overlay_script(client, WINDOWS_SCRIPT_NAME)
        if not script:
            log("bar: off (no overlay script)")
            return None, None
        log(f"bar: {'on' if enabled else 'off by the user'} ({sys.executable})")
        return (sys.executable, script) if enabled else (None, None)
    if sys.platform == "darwin":
        if not os.path.isfile(client):
            return None, None
        # The marks use it whether or not the bar shows.
        os.environ[PYTHON_ENV], os.environ[SCRIPT_ENV] = client, NATIVE
        log(f"bar: {'on' if enabled else 'off by the user'} (native)")
        return (client, NATIVE) if enabled else (None, None)
    if sys.platform != "linux":
        return None, None
    script = overlay_script(client)
    python = os.environ.get(PYTHON_ENV) or gtk_python()
    if not script or not python:
        log(f"bar: off ({'no GTK 3 Python' if script else 'no overlay script'})")
        return None, None
    # The client's confirmation card uses them whether or not the bar shows.
    os.environ[PYTHON_ENV] = python
    os.environ[SCRIPT_ENV] = script
    log(f"bar: {'on' if enabled else 'off by the user'} ({python})")
    return (python, script) if enabled else (None, None)
