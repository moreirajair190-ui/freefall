"""MCP server for Freefall for Claude Desktop.

One process hosts the MCP tools, the brain (a Hub on a free loopback port,
no model, no key) and the client supervisor. The tools talk to the brain's
session directly, without the control port, so a Freefall brain started
separately on 8765 is never touched.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.server import Settings as MCPSettings
from mcp.types import ImageContent, TextContent, ToolAnnotations

from ..commands import Command, parse_line
from ..server.dispatch import batch_reason
from .apps_win import Apps
from .instructions import INSTRUCTIONS
from .settings import MODE_NAMES, Settings
from .supervisor import ClientFailed, Halted, Scope, Supervisor

Mode = Literal["dry-run", "background", "drive"]
ImageChoice = Literal["auto", "true", "false"] | bool

VERSION = "0.3.0"
# After an act: wait for the second frame after it (the first can predate
# the app's repaint, as seen in Notepad on Windows), at most this long.
SETTLE_S = 2.0
SETTLE_FRAMES = 2
MAX_LINES = 40
# How many of the client's latest output lines freefall_status shows.
STATUS_LINES = 30

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
CHANGES = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)


# The test app (clients/windows/src/bin/fixture.rs).
FIXTURE_NAME = "freefall-fixture"
FIXTURE_SECRET = "fixture-secret-7f3a"
SELFTEST_TEXT = "freefall-selftest"


def pick_fixture_elements(lines: list[str]) -> tuple[int | None, int | None]:
    """The fixture's Name field and its button, as element numbers, from
    look's lines (`#2 field "Name" @...`, `#4 button "Press me" @...`)."""
    field = button = None
    for line in lines:
        head = line.split(" ", 2)
        if len(head) < 2 or not head[0].startswith("#") or not head[0][1:].isdigit():
            continue
        n, role = int(head[0][1:]), head[1]
        if field is None and role in ("field", "textfield", "edit"):
            field = n
        if button is None and role == "button" and "Press me" in line:
            button = n
    return field, button


def _wants_image(image: ImageChoice) -> bool | None:
    """True, False, or None for auto."""
    if isinstance(image, bool):
        return image
    return {"true": True, "false": False}.get(str(image).strip().lower())


def line_failed(result: str) -> bool:
    """A result line from the brain that did not run as written."""
    tail = result.rsplit("(", 1)[-1] if "(" in result else ""
    return not tail.startswith("ok")


class Desktop:
    """The tools' logic, separate from the MCP wiring so tests can call it."""

    def __init__(self, settings: Settings, supervisor: Supervisor, apps: Apps, log_path: str | None = None):
        self.settings = settings
        self.sup = supervisor
        self.apps = apps
        self.log_path = log_path
        self.scope = Scope()  # what look uses when no target was chosen

    # --- shared ----------------------------------------------------------

    async def _session(self):
        if self.sup.halted:
            raise Halted()
        try:
            return await self.sup.ensure(self.scope)
        except Halted:
            self.scope = Scope()
            raise

    async def _observe(self, s, image: bool | None, note: dict | None = None) -> list:
        data = await s.call("look")
        elements = data["elements"]
        if image is None:
            # Elements are text and fast; a picture when there are none
            # (full screen, or an app without a readable tree).
            image = not elements
        info = dict(
            scope=self.sup.scope.describe() if self.sup.scope else self.scope.describe(),
            mode=data["mode"],
            mode_name=MODE_NAMES.get(data["mode"], data["mode"]),
            target=data["target"],
            frame=data["seq"],
            size=[data["width"], data["height"]],
            image=bool(image),
            elements=len(elements),
            truncated=data["truncated"],
        )
        if note:
            info = {**note, **info}
        text = json.dumps(info, ensure_ascii=False)
        if elements:
            text += '\nelements (#N role "name" @x,y in image pixels):\n' + "\n".join(elements)
        out: list = [TextContent(type="text", text=text)]
        if image:
            out.append(ImageContent(type="image", data=data["jpeg"], mimeType="image/jpeg"))
        return out

    @staticmethod
    def _error(message: str, **extra) -> list:
        return [TextContent(type="text", text=json.dumps(dict(error=message, **extra), ensure_ascii=False))]

    # --- tools -----------------------------------------------------------

    async def status(self) -> dict:
        self.sup.touch()
        s = self.sup.session()
        return dict(
            version=VERSION,
            client="running" if self.sup.running and s is not None else "stopped",
            scope=(self.sup.scope or self.scope).describe(),
            mode=(self.sup.scope or self.scope).mode,
            allowed_modes=self.settings.allowed_modes(),
            confirmations=self.settings.confirmations,
            halted=self.sup.halted,
            last_error=self.sup.last_error,
            log=self.log_path,
            # The client's latest lines (takeovers, refusals, confirmations):
            # Claude Desktop keeps the log file where Explorer cannot see it.
            client_log=list(self.sup.output)[-STATUS_LINES:] + [f"stderr: {e}" for e in list(self.sup.errors)[-5:]],
        )

    async def look(self, image: ImageChoice = "auto") -> list:
        try:
            s = await self._session()
            return await self._observe(s, _wants_image(image))
        except (Halted, ClientFailed, ValueError) as exc:
            return self._error(str(exc))

    async def list_apps(self, query: str | None = None) -> dict:
        self.sup.touch()
        out: dict = {}
        if not self.apps.on_windows:
            out["note"] = "app lists come from Windows; this computer is not running Windows"
        try:
            out["windows"] = self.apps.windows()
        except Exception as exc:  # a helper that failed must not break the tool
            out["windows"] = []
            out["windows_error"] = str(exc)[:300]
        if query:
            try:
                out["installed"] = [
                    dict(name=a.name, app=a.exe, store_app=a.exe is None) for a in self.apps.find(query)
                ]
            except Exception as exc:
                out["installed"] = []
                out["installed_error"] = str(exc)[:300]
        return out

    async def _bind(self, app: str) -> str:
        """The process name the client binds to for `app`: an open window's
        program, else an installed app opened now. Off Windows, `app` as given."""
        if not self.apps.on_windows:
            return app
        from .apps_win import app_alias, fold

        q = app_alias(app) or fold(app).removesuffix(".exe")

        def open_window(wins):
            for w in wins:
                if fold(w["exe"]) == q:
                    return w
            for w in wins:
                if q and q in fold(w["title"]):
                    return w
            return None

        before = self.apps.windows()
        w = open_window([x for x in before if not x["minimized"]]) or open_window(before)
        if w is not None:
            if w["elevated"]:
                raise ValueError(f"{w['exe']} runs as administrator: Freefall cannot act in it")
            if w["minimized"]:
                raise ValueError(
                    f"the {w['exe']} window is minimized: Freefall only works with visible windows. "
                    "Ask the user to restore it from the taskbar, then try again."
                )
            return w["exe"]
        found = self.apps.find(app)
        if not found:
            raise ValueError(f"no open window or installed app matches {app!r}: try freefall_apps")
        chosen = found[0]
        self.apps.open(chosen.app_id)
        known = {x["pid"] for x in before}
        loop = asyncio.get_running_loop()
        end = loop.time() + 15
        while loop.time() < end:
            await asyncio.sleep(0.5)
            # Never a window that runs as administrator: an installer or an
            # updater the opened app started (Google's, for Chrome) is not it.
            wins = [x for x in self.apps.windows() if not x["elevated"]]
            new = [x for x in wins if x["pid"] not in known]
            hit = (
                next((x for x in new if chosen.exe and fold(x["exe"]) == chosen.exe), None)
                or next((x for x in new if fold(chosen.name) in fold(x["title"])), None)
                or open_window(wins)
                # One window of a new program and nothing else: the app just
                # opened, whatever its title says (File Explorer opens as "Início").
                or (new[0] if len({x["exe"] for x in new}) == 1 else None)
            )
            if hit is not None:
                return hit["exe"]
        raise ValueError(f"opened {chosen.name}, but no window of it appeared within 15 s")

    async def target(self, app: str | None = None, mode: Mode = "dry-run", image: ImageChoice = "auto") -> list:
        self.sup.touch()
        if refused := self.settings.refusal(mode):
            return self._error(refused)
        if mode == "background" and not app:
            return self._error("background acts inside one app: give app, or use drive for the full screen")
        if self.sup.halted and not await self.sup.resume():
            return self._error(str(Halted()))
        try:
            bound = await self._bind(app) if app else None
            self.scope = Scope(bound, mode)
            s = await self.sup.ensure(self.scope)
            return await self._observe(s, _wants_image(image))
        except (Halted, ClientFailed, ValueError, RuntimeError) as exc:
            return self._error(str(exc))

    async def validate(self, s, lines: list[str]) -> list[dict]:
        """Each line through the brain's own parser, against the newest
        frame and element table: the errors, none when all lines are commands."""
        frame = s.ring.newest()
        if frame is None:
            return [dict(line=0, text="", error="no screen frame yet")]
        table = None
        if s.target_app and not s.local:
            table = await s.elements.wait_for(frame.seq, frame.width, frame.height)
        errors = []
        for i, line in enumerate(lines, 1):
            parsed = None
            if isinstance(line, str) and "\n" not in line and "\r" not in line:
                parsed = parse_line(line, width=frame.width, height=frame.height, elements=table)
            if not isinstance(parsed, Command):
                errors.append(dict(line=i, text=str(line)[:120], error=batch_reason(parsed, str(line))))
        return errors

    async def act(self, lines: list[str], image: ImageChoice = "auto") -> list:
        self.sup.touch()
        if not lines:
            return self._error("give at least one command line")
        if len(lines) > MAX_LINES:
            return self._error(f"at most {MAX_LINES} lines per call")
        try:
            s = await self._session()
        except (Halted, ClientFailed, ValueError) as exc:
            return self._error(str(exc))
        errors = await self.validate(s, lines)
        if errors:
            return self._error("nothing ran: fix these lines", lines=errors)
        self.sup.busy += 1
        try:
            results = await s.call("act", lines=lines)
        except ValueError as exc:
            if self.sup.halted:
                return self._error(str(Halted()))
            return self._error(str(exc))
        except Exception as exc:
            # The client went away mid-batch (it crashed or was stopped):
            # say so with its own reason, never a raw socket error.
            if self.sup.halted:
                return self._error(str(Halted()))
            await asyncio.sleep(0.3)  # let its last output arrive
            why = self.sup.last_error or (list(self.sup.errors) or [type(exc).__name__])[-1]
            return self._error(
                f"the client stopped during this batch: {why}. Some lines may have run: look before acting again."
            )
        finally:
            self.sup.busy -= 1
        results = list(results)
        not_run = [dict(line=i, text=line) for i, line in enumerate(lines, 1) if i > len(results)]
        failed = any(line_failed(r) for r in results) or bool(not_run)
        if self.sup.halted:
            return self._error(str(Halted()), results=results, not_run=not_run)
        after = s.ring.newest()
        if after is not None:
            await s.ring.wait_for(lambda f: f.seq >= after.seq + SETTLE_FRAMES, timeout=SETTLE_S)
        wants = _wants_image(image)
        if wants is None and failed:
            wants = True  # something did not go as written: show the screen
        note = dict(results=results)
        if s.mode == "dry-run":
            # The brain says "ok" for a line the client only planned.
            note["simulated"] = "dry-run (Teste): nothing on the computer was touched"
        if not_run:
            note["not_run"] = not_run
        try:
            return await self._observe(s, wants, note)
        except ValueError as exc:
            return self._error(str(exc), **note)

    async def stop(self) -> dict:
        self.sup.touch()
        s = self.sup.session()
        stopped = False
        if s is not None:
            try:
                await s.call("stop")
                stopped = True
            except ValueError:
                pass
        # Back to dry-run: the client restarts in Teste on the next call.
        app = self.scope.app
        self.scope = Scope(app, "dry-run")
        await self.sup.stop_client()
        return dict(stopped=stopped, released=True, mode="dry-run", halted=self.sup.halted)

    async def selftest(self) -> dict:
        """1. The full screen: the client starts and a frame comes back.
        2. The test app packaged next to the client (Windows): its elements
        are read, its password field is not listed, and, when the user's
        "Permitir ações reais" switch is on, text typed by element reaches it
        in background mode without the real mouse. Only the test app is
        touched; it closes afterwards."""
        self.sup.touch()
        report: dict = dict(version=VERSION, client=self.sup.client[-1], windows=self.apps.on_windows)
        if self.sup.halted:
            report["result"] = "halted: Esc was pressed twice"
            return report
        before = self.scope
        failed = False
        try:
            s = await self.sup.ensure(Scope(None, "dry-run"))
            data = await s.call("look")
            report["capture"] = dict(ok=True, frame=data["seq"], size=[data["width"], data["height"]])
        except (ClientFailed, ValueError) as exc:
            report["capture"] = dict(ok=False, error=str(exc))
            failed = True
        fixture = self.sup.fixture()
        if fixture is None:
            report["test_app"] = "not packaged here: skipped"
        elif not failed:
            report["test_app"] = result = await self._selftest_fixture(fixture)
            failed = result.get("ok") is False
        self.scope = Scope(before.app, "dry-run")
        await self.sup.stop_client()
        report["result"] = "failed" if failed else "ok"
        return report

    async def _selftest_fixture(self, fixture: str) -> dict:
        out: dict = {}
        proc = await asyncio.create_subprocess_exec(
            fixture,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(10):
                ready = (await proc.stdout.readline()).decode("utf-8", "replace").strip()
            if not ready.startswith("ready"):
                return dict(ok=False, error=f"the test app did not start: {ready or 'no output'}")
            acting = "background" in self.settings.allowed_modes()
            s = await self.sup.ensure(Scope(FIXTURE_NAME, "background" if acting else "dry-run"))
            data = await s.call("look")
            lines = data["elements"]
            out["elements"] = len(lines)
            out["password_hidden"] = not any(FIXTURE_SECRET in line for line in lines)
            field, button = pick_fixture_elements(lines)
            out["ok"] = bool(lines) and out["password_hidden"] and field is not None and button is not None
            if not out["ok"]:
                out["lines"] = lines[:12]
                return out
            if not acting:
                out["input"] = 'skipped: "Permitir ações reais" is off'
                return out
            results = await s.call("act", lines=[f'type #{field} "{SELFTEST_TEXT}"', f"press #{button}"])
            out["results"] = list(results)
            pressed = None
            try:
                async with asyncio.timeout(5):
                    while True:
                        line = (await proc.stdout.readline()).decode("utf-8", "replace").strip()
                        if not line or line.startswith("pressed"):
                            pressed = line or None
                            break
            except TimeoutError:
                pass
            out["input"] = (
                "ok" if pressed == f"pressed name={SELFTEST_TEXT}" else f"not seen by the test app: {pressed}"
            )
            out["ok"] = out["input"] == "ok"
            return out
        except (ClientFailed, ValueError, TimeoutError) as exc:
            return dict(out, ok=False, error=str(exc) or type(exc).__name__)
        finally:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()


def build(desktop: Desktop, start_brain, stop_brain) -> FastMCP:
    @asynccontextmanager
    async def lifespan(server):
        await start_brain()
        try:
            yield {}
        finally:
            await desktop.sup.close()
            await stop_brain()

    MCPSettings.model_rebuild()
    m = FastMCP("freefall", instructions=INSTRUCTIONS, lifespan=lifespan)

    @m.tool(annotations=READ_ONLY)
    async def freefall_status() -> dict:
        """Whether the client runs, the scope and mode, which modes the user's switches allow,
        whether Esc twice stopped everything, the last error and the log file."""
        return await desktop.status()

    @m.tool(annotations=READ_ONLY)
    async def freefall_look(image: ImageChoice = "auto"):
        """Look at the current scope: the target app's elements as #N lines, and a JPEG.
        image: "auto" (a picture only when there are no elements), true or false."""
        return await desktop.look(image)

    @m.tool(annotations=READ_ONLY)
    async def freefall_apps(query: str | None = None) -> dict:
        """Open windows (program, title, minimized, runs as administrator) and, with query,
        installed apps whose name matches (Start menu list)."""
        return await desktop.list_apps(query)

    @m.tool(annotations=CHANGES)
    async def freefall_target(app: str | None = None, mode: Mode = "dry-run", image: ImageChoice = "auto"):
        """Choose where to work and how. app: a program or app name (opened if not open), or
        none for the full screen. mode: dry-run (touches nothing), background (inside the app,
        without the user's mouse) or drive (real mouse and keyboard). Returns what freefall_look does."""
        return await desktop.target(app, mode, image)

    @m.tool(annotations=CHANGES)
    async def freefall_act(lines: list[str], image: ImageChoice = "auto"):
        """Run command lines in order through Freefall's safety gate, in the current mode.
        Every line is checked first; an invalid one comes back with its reason and nothing runs.
        Stops at the first denied or failed line. Returns each line's result and a new look."""
        return await desktop.act(lines, image)

    @m.tool(annotations=CHANGES)
    async def freefall_stop() -> dict:
        """Cancel what is running, let go of every key and button, and go back to dry-run."""
        return await desktop.stop()

    @m.tool(annotations=READ_ONLY)
    async def freefall_selftest() -> dict:
        """Check this installation: the client starts and a screen frame comes back."""
        return await desktop.selftest()

    return m
