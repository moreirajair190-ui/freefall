"""MCP server for Freefall for Claude Desktop.

One process hosts the MCP tools, the brain (a Hub on a free loopback port,
no model, no key) and the client supervisor. The tools talk to the brain's
session directly, without the control port, so a Freefall brain started
separately on 8765 is never touched.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import sys
from contextlib import asynccontextmanager
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.server import Settings as MCPSettings
from mcp.types import BlobResourceContents, EmbeddedResource, ImageContent, TextContent, ToolAnnotations

from ..commands import Command, parse_line
from ..server.dispatch import batch_reason
from .apps_win import Apps
from .files import Files
from .instructions import instructions
from . import vision
from .overlay import Overlay, describe
from .settings import MODE_NAMES, Settings
from .supervisor import ClientFailed, Halted, Scope, Supervisor

Mode = Literal["dry-run", "background", "drive"]
ImageChoice = Literal["auto", "true", "false"] | bool

VERSION = "1.0.0"
# After an act: wait for the second frame after it (the first can predate
# the app's repaint, as seen in Notepad on Windows), at most this long.
SETTLE_S = 2.0
SETTLE_FRAMES = 2
SETTLE_MORE_S = 0.8
# After the bar is told to hide, a frame must have been taken this much
# later to be sure it is not in it; and how long to wait for such a frame.
CLOAK_MARGIN_S = 0.06
CLOAK_WAIT_S = 1.2
# Marks drawn on the screen for the user.
MAX_MARKS = 12
MARK_SECONDS = 8.0
# A window that just opened draws and lists its elements a moment later: the
# first look of an app waits this long for them (xed on Linux Mint showed a
# black picture and no elements on the first look, 19/12/2026).
OPEN_WAIT_S = 3.0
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


# What Claude may pass as `app` to mean "no app": the tool says "none for the
# full screen", and a model takes that as the word as often as as null.
FULL_SCREEN_WORDS = {
    "", "none", "null", "nenhum", "nenhuma", "full screen", "fullscreen", "screen", "desktop",
    "tela", "tela inteira", "tela cheia", "a tela inteira", "area de trabalho", "área de trabalho",
}  # fmt: skip
# The client's stderr line when a target app has no element list (lib.rs).
NO_ELEMENTS_MARK = "cannot be listed, only its picture"


def app_or_none(app: str | None) -> str | None:
    """The app name, or None when it names the full screen."""
    if app is None:
        return None
    name = " ".join(str(app).split())
    return None if name.casefold() in FULL_SCREEN_WORDS else name


# macOS gives these to the program that started the client: Claude, or
# freefall-mac by its own name, depending on the versions.
MAC_PERMISSIONS = (
    "What to do on this Mac: ask the user to open Ajustes do Sistema (System Settings) > Privacidade e Segurança "
    "(Privacy & Security) and turn on Claude (or freefall-mac, if that is the name in the list) in both Acessibilidade "
    "(Accessibility) and Gravação de Tela e Áudio do Sistema (Screen & System Audio Recording), then close Claude "
    "completely with cmd+Q and open it again. If it is already on after an update, turn it off and on again. Only the "
    "user can do this; the direct tools (freefall_files, freefall_read, freefall_write, freefall_open) work without it."
)


def explain(message: str, mode: str) -> str:
    """A client failure with what to do about it, for Claude to act on."""
    low = message.lower()
    if (
        "macos permission" in low
        or "input monitoring" in low
        or "allow accessibility" in low
        or "accessibility is off" in low
    ):
        return f"{message}. {MAC_PERMISSIONS}"
    if sys.platform == "darwin" and ("frame held" in low or "did not send a screen" in low):
        return (
            f"{message}. What to do: if a password field or a web page being loaded is in front, ask the user to click "
            f"somewhere else and try again; otherwise run freefall_selftest. {MAC_PERMISSIONS}"
        )
    if "at-spi" in low or "accessibility" in low:
        return (
            f"{message}. What to do: run freefall_selftest for the full diagnosis; meanwhile "
            + (
                'the app still works by picture with mode="drive" (real mouse and keyboard). '
                if mode == "background"
                else ""
            )
            + "If the selftest also fails on accessibility, ask the user to close Claude Desktop completely "
            "and open it again, and to check that the at-spi2-core package is installed."
        )
    if "no graphical session" in low or "$display" in low:
        return (
            f"{message}. The extension found no screen: ask the user to close Claude Desktop completely and "
            "open it again from the desktop's menu (not from a terminal over SSH)."
        )
    if "composite" in low or "damage" in low:
        return f'{message}. Work on the full screen instead: freefall_target with no app and mode="drive".'
    return message


def _plain(text: str) -> str:
    """Lower case without accents, for finding a word in the element list."""
    import unicodedata

    text = unicodedata.normalize("NFKD", str(text).lower())
    return "".join(c for c in text if not unicodedata.combining(c))


_AT = re.compile(r"@(-?\d+),(-?\d+)\s*$")


def element_point(line: str) -> tuple[int, int] | None:
    """The @x,y an element line ends with."""
    m = _AT.search(line)
    return (int(m.group(1)), int(m.group(2))) if m else None


def _wants_image(image: ImageChoice) -> bool | None:
    """True, False, or None for auto."""
    if isinstance(image, bool):
        return image
    return {"true": True, "false": False}.get(str(image).strip().lower())


def acts(line: str) -> bool:
    """Whether a command line is meant to change something (not a wait)."""
    words = str(line).split()
    return bool(words) and words[0].lower() not in ("wait", "hold", "release")


def line_failed(result: str) -> bool:
    """A result line from the brain that did not run as written."""
    tail = result.rsplit("(", 1)[-1] if "(" in result else ""
    return not tail.startswith("ok")


class Desktop:
    """The tools' logic, separate from the MCP wiring so tests can call it."""

    def __init__(
        self,
        settings: Settings,
        supervisor: Supervisor,
        apps: Apps,
        log_path: str | None = None,
        files: Files | None = None,
    ):
        self.settings = settings
        self.sup = supervisor
        self.apps = apps
        self.log_path = log_path
        self.files = files or Files.for_user()
        # The floating bar; main() gives it a program on Linux with GTK.
        self.bar = Overlay(None, None)
        self.scope = Scope()  # what look uses when no target was chosen
        # Apps that listed no elements even after the wait: not waited for again.
        self.no_elements: set[str] = set()
        # The last picture sent to Claude, and for which scope: an unchanged
        # screen is not sent twice.
        self.last_picture: tuple[str, bytes] | None = None

    # --- shared ----------------------------------------------------------

    async def _session(self):
        if self.sup.halted:
            raise Halted()
        try:
            return await self.sup.ensure(self.scope)
        except Halted:
            self.scope = Scope()
            raise

    async def _settled_look(self, s) -> dict:
        """A look at an app that waits, at most OPEN_WAIT_S, for its first
        elements: newer frames until the list is no longer empty."""
        data = await s.call("look")
        app = data["target"]
        loop = asyncio.get_running_loop()
        end = loop.time() + (0.0 if app in self.no_elements else OPEN_WAIT_S)
        while app and not data["elements"] and loop.time() < end:
            seq = data["seq"]
            await s.ring.wait_for(lambda f, seq=seq: f.seq > seq, timeout=min(0.6, max(0.05, end - loop.time())))
            data = await s.call("look")
        if app:
            (self.no_elements.discard if data["elements"] else self.no_elements.add)(app)
        return data

    async def _fetch(self, s, image: bool | None) -> dict:
        """The newest look. For a picture of the full screen the floating
        bar first goes out of sight (Linux), so Claude never sees it over
        the page, and comes back as soon as the frame is taken."""
        hidden = False
        try:
            if image is not False and (self.sup.scope or self.scope).app is None:
                hidden = await self.bar.cloak()
                clock = getattr(s, "clock", None)
                if hidden and clock is not None:
                    since = clock.now() + CLOAK_MARGIN_S
                    await s.ring.wait_for(lambda f: f.t > since, timeout=CLOAK_WAIT_S)
            return await s.call("look")
        finally:
            await self.bar.uncloak()

    async def _observe(
        self,
        s,
        image: bool | None,
        note: dict | None = None,
        data: dict | None = None,
        region: list | None = None,
        find: str | None = None,
    ) -> list:
        data = data or await self._fetch(s, True if region else image)
        elements = data["elements"]
        total = len(elements)
        asked = image
        if image is None:
            # Elements are text and fast; a picture when there are none
            # (full screen, or an app without a readable tree).
            image = not elements
        jpeg = data["jpeg"]
        info = dict(
            scope=self.sup.scope.describe() if self.sup.scope else self.scope.describe(),
            mode=data["mode"],
            mode_name=MODE_NAMES.get(data["mode"], data["mode"]),
            target=data["target"],
            frame=data["seq"],
            size=[data["width"], data["height"]],
            image=bool(image),
            elements=total,
            truncated=data["truncated"],
        )
        if region:
            # A part of the picture, larger: small text, a crowded toolbar.
            box = vision.clamp_region(region, data["width"], data["height"])
            cut, zoom = await asyncio.to_thread(vision.cut, base64.b64decode(jpeg), box)
            jpeg, image = base64.b64encode(cut).decode("ascii"), True
            info.update(image=True, region=box, zoom=zoom)
            info["region_note"] = (
                "this picture is only the region, enlarged. To act on a point (px, py) of it, use the full "
                f"picture's pixels: x = {box[0]} + px / {zoom:g}, y = {box[1]} + py / {zoom:g}."
            )

            def inside(line: str) -> bool:
                at = element_point(line)
                return at is not None and box[0] <= at[0] < box[0] + box[2] and box[1] <= at[1] < box[1] + box[3]

            elements = [e for e in elements if inside(e)]
        if find and find.strip():
            words = _plain(find).split()
            elements = [e for e in elements if all(w in _plain(e) for w in words)]
            info["find"] = find
        if region or (find and find.strip()):
            info["elements"] = len(elements)
            info["elements_in_all"] = total
        if data["target"] and not total:
            if any(NO_ELEMENTS_MARK in e for e in self.sup.errors):
                info["elements_note"] = (
                    "this app's buttons and fields cannot be listed here (the accessibility bus did not answer): "
                    "work from the picture with coordinates and the keyboard, in drive mode. "
                    "freefall_selftest says why."
                )
            else:
                info["elements_note"] = (
                    "this app lists no buttons or fields (browsers and some other apps do not offer them; a "
                    "window that is still opening will after one more look). Without them only the picture "
                    "is left: use coordinates and the keyboard, which need drive mode."
                )
        if image and not region:
            # The same screen is not sent twice in a row unless asked for.
            scope_key = f"{info['scope']} {data['width']}x{data['height']}"
            raw = base64.b64decode(jpeg)
            last = self.last_picture
            same = (
                asked is None
                and last is not None
                and last[0] == scope_key
                and await asyncio.to_thread(vision.change, last[1], raw, self._ignored()) is None
            )
            if same:
                image = False
                info["image"] = "unchanged"
                info["image_note"] = (
                    "the screen shows the same as in the last picture you got, so none is sent again "
                    "(image=true sends one anyway)."
                )
            else:
                self.last_picture = (scope_key, raw)
        if note:
            info = {**note, **info}
        text = json.dumps(info, ensure_ascii=False)
        if elements:
            text += '\nelements (#N role "name" @x,y in image pixels):\n' + "\n".join(elements)
        out: list = [TextContent(type="text", text=text)]
        if image:
            out.append(ImageContent(type="image", data=jpeg, mimeType="image/jpeg"))
        return out

    def _ignored(self) -> list | None:
        """Where the floating bar is on a full-screen picture: left out when
        two pictures are compared (it shows in one and hides in the other)."""
        if (self.sup.scope or self.scope).app is None and self.bar.box:
            return [self.bar.box]
        return None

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

    async def look(self, image: ImageChoice = "auto", region: list | None = None, find: str | None = None) -> list:
        try:
            s = await self._session()
            return await self._observe(s, _wants_image(image), region=region, find=find)
        except (Halted, ClientFailed, ValueError) as exc:
            return self._error(str(exc))

    async def point(self, marks: list[dict], seconds: float = MARK_SECONDS) -> dict:
        """Marks on the user's screen for a few seconds: Claude showing
        where something is instead of clicking it. Nothing on the computer
        is touched, so it works in every mode."""
        self.sup.touch()
        if not isinstance(marks, list) or not marks:
            return dict(error="give at least one mark: {x, y, text} or {box: [x, y, width, height], text}")
        if len(marks) > MAX_MARKS:
            return dict(error=f"at most {MAX_MARKS} marks at a time")
        if sys.platform not in ("linux", "darwin"):
            return dict(error="marks on the screen are not available on this system yet")
        try:
            s = await self._session()
        except (Halted, ClientFailed, ValueError) as exc:
            return dict(error=str(exc))
        if (self.sup.scope or self.scope).app is not None:
            return dict(
                error="marks are placed on the full screen: choose it first (freefall_target with no app), "
                "look, and use that picture's pixels"
            )
        frame = s.ring.newest()
        if frame is None:
            return dict(error="no screen frame yet: look first")
        clean: list[dict] = []
        for i, m in enumerate(marks, 1):
            if not isinstance(m, dict):
                return dict(error=f"mark {i} is not an object")
            text = " ".join(str(m.get("text") or "").split())[:80]
            try:
                if m.get("box") is not None:
                    item: dict = dict(box=vision.clamp_region(m["box"], frame.width, frame.height))
                else:
                    x, y = float(m["x"]), float(m["y"])
                    if not (0 <= x <= frame.width and 0 <= y <= frame.height):
                        return dict(error=f"mark {i} is outside the picture ({frame.width}x{frame.height})")
                    item = dict(x=round(x), y=round(y))
            except (KeyError, TypeError, ValueError) as exc:
                return dict(error=f"mark {i}: give x and y, or box as [x, y, width, height] ({exc})")
            if text:
                item["text"] = text
            clean.append(item)
        seconds = max(2.0, min(30.0, float(seconds or MARK_SECONDS)))
        why = await self.bar.marks(clean, [frame.width, frame.height], seconds)
        if why:
            return dict(error=why)
        await self.bar.show("idle", "Mostrando na tela")
        return dict(
            shown=len(clean),
            seconds=seconds,
            note="the user sees the marks now; they go away by themselves, and when you act. "
            + ("" if sys.platform == "darwin" else "A picture taken meanwhile shows them too."),
        )

    async def list_apps(self, query: str | None = None) -> dict:
        self.sup.touch()
        out: dict = {}
        if not self.apps.supported:
            out["note"] = "app lists are not available on this system"
        try:
            out["windows"] = self.apps.windows()
        except Exception as exc:  # a helper that failed must not break the tool
            out["windows"] = []
            out["windows_error"] = str(exc)[:300]
        if query:
            try:
                out["installed"] = [
                    dict(name=a.name, app=a.exe, **({"store_app": a.exe is None} if self.apps.on_windows else {}))
                    for a in self.apps.find(query)
                ]
            except Exception as exc:
                out["installed"] = []
                out["installed_error"] = str(exc)[:300]
        return out

    async def _bind(self, app: str) -> str:
        """The process name the client binds to for `app`: an open window's
        program, else an installed app opened now. Where apps cannot be
        listed, `app` as given."""
        if not self.apps.supported:
            return app
        from .apps_win import fold

        q = self.apps.alias(app)

        def named(wins):
            for w in wins:
                if fold(w["exe"]) == q or fold(w.get("class") or "") == q:
                    return w
            for w in wins:
                if q and q in fold(w["title"]):
                    return w
            return None

        def first(wins, pred):
            visible = [x for x in wins if not x["minimized"]]
            return next((x for x in visible if pred(x)), None) or next((x for x in wins if pred(x)), None)

        # On a Mac, opening an app that runs brings its minimized or hidden
        # windows back, so those count as no window.
        mac = self.apps.platform == "darwin"

        def windows():
            return [x for x in self.apps.windows() if not (mac and x["minimized"])]

        before = windows()
        w = first(before, lambda x: named([x]) is not None)
        found = None
        if w is None:
            # "bloco de notas" names no window, but the text editor it finds
            # may already be open: use that window instead of a second one.
            found = self.apps.find(app)
            for a in found:
                w = first(before, lambda x, a=a: self.apps.fits(a, x))
                if w is not None:
                    break
        if w is not None:
            if w["elevated"]:
                raise ValueError(f"{w['exe']} runs as administrator: Freefall cannot act in it")
            if w["minimized"]:
                raise ValueError(
                    f"the {w['exe']} window is minimized: Freefall only works with visible windows. "
                    "Ask the user to restore it from the taskbar, then try again."
                )
            return w["exe"]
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
            wins = [x for x in windows() if not x["elevated"]]
            new = [x for x in wins if x["pid"] not in known]
            hit = (
                next((x for x in new if self.apps.fits(chosen, x)), None)
                or next((x for x in new if fold(chosen.name) in fold(x["title"])), None)
                or named(wins)
                or next((x for x in wins if self.apps.fits(chosen, x)), None)
                # One window of a new program and nothing else: the app just
                # opened, whatever its title says (File Explorer opens as "Início").
                or (new[0] if len({x["exe"] for x in new}) == 1 else None)
            )
            if hit is not None:
                return hit["exe"]
        raise ValueError(f"opened {chosen.name}, but no window of it appeared within 15 s")

    async def target(self, app: str | None = None, mode: Mode = "dry-run", image: ImageChoice = "auto") -> list:
        self.sup.touch()
        app = app_or_none(app)
        if refused := self.settings.refusal(mode):
            return self._error(refused)
        if mode == "background" and not app:
            return self._error("background acts inside one app: give app, or use drive for the full screen")
        if self.sup.halted and not await self.sup.resume():
            return self._error(str(Halted()))
        await self.bar.show("working", f"Abrindo {app}" if app else "Olhando a tela inteira", mode=mode, app=app)
        before = self.scope
        try:
            bound = await self._bind(app) if app else None
            self.scope = Scope(bound, mode)
            s = await self.sup.ensure(self.scope)
            out = await self._observe(s, _wants_image(image), data=await self._settled_look(s) if bound else None)
            await self.bar.show("idle", "Pronto", app=bound)
            return out
        except (Halted, ClientFailed, ValueError, RuntimeError) as exc:
            # A scope that never started is not the scope: the next look
            # must not retry it (and fail the same way) on its own.
            self.scope = Scope(before.app, "dry-run") if isinstance(exc, ClientFailed) else before
            await self.bar.show("idle", "Não deu certo", mode=self.scope.mode, app=self.scope.app)
            return self._error(explain(str(exc), mode))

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
        more = f" (+{len(lines) - 1})" if len(lines) > 1 else ""
        await self.bar.clear_marks()
        await self.bar.show("working", describe(lines[0]) + more, mode=s.mode, app=self.scope.app)
        before = s.ring.newest()
        self.sup.busy += 1
        try:
            results = await s.call("act", lines=lines)
        except ValueError as exc:
            if self.sup.halted:
                await self.bar.show("stopped", mode="dry-run")
                return self._error(str(Halted()))
            await self.bar.show("idle", "Não deu certo")
            return self._error(str(exc))
        except Exception as exc:
            # The client went away mid-batch (it crashed or was stopped):
            # say so with its own reason, never a raw socket error.
            if self.sup.halted:
                await self.bar.show("stopped", mode="dry-run")
                return self._error(str(Halted()))
            await self.bar.show("idle", "Não deu certo")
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
            await self.bar.show("stopped", mode="dry-run")
            return self._error(str(Halted()), results=results, not_run=not_run)
        await self.bar.show("idle", "Algo não saiu como pedido" if failed else "Pronto")
        await self._settle(s)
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
            data = await self._fetch(s, wants)
            if s.mode != "dry-run" and before is not None:
                # What the lines did to the screen, so a missed click shows
                # without another look.
                changed = await asyncio.to_thread(
                    vision.change, before.jpeg, base64.b64decode(data["jpeg"]), self._ignored()
                )
                if changed is None:
                    note["screen"] = "no change"
                    if any(acts(line) for line in lines[: len(results)]):
                        note["hint"] = (
                            "nothing changed on the screen after these lines. They may have missed (wrong "
                            "place, the window not in front, a page still loading): look before repeating them."
                        )
                else:
                    note["screen"] = "changed"
                    note["changed_box"] = changed["box"]
            return await self._observe(s, wants, note, data=data)
        except ValueError as exc:
            return self._error(str(exc), **note)

    async def _settle(self, s) -> None:
        """Wait until the screen stops changing after an action: at least
        SETTLE_FRAMES new frames, then a little longer while two frames in a
        row still differ (a page loading, a menu opening). A screen that
        never rests (a video playing) is not waited for beyond SETTLE_MORE_S."""
        loop = asyncio.get_running_loop()
        end = loop.time() + SETTLE_S
        last = s.ring.newest()
        if last is None:
            return
        first = last.seq
        enough_at = None
        while loop.time() < end:
            seq = last.seq
            if not await s.ring.wait_for(lambda f, seq=seq: f.seq > seq, timeout=max(0.05, end - loop.time())):
                return
            now = s.ring.newest()
            still = now.jpeg == last.jpeg or (
                await asyncio.to_thread(vision.change, last.jpeg, now.jpeg, self._ignored()) is None
            )
            last = now
            if now.seq >= first + SETTLE_FRAMES:
                enough_at = enough_at or loop.time()
                if still or loop.time() - enough_at >= SETTLE_MORE_S:
                    return

    async def stop(self) -> dict:
        self.sup.touch()
        await self.bar.clear_marks()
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
        await self.bar.show("stopped", "Parado", mode="dry-run")
        return dict(stopped=stopped, released=True, mode="dry-run", halted=self.sup.halted)

    async def stop_by_user(self) -> None:
        """Parar on the floating bar: the same as Esc twice. Everything stops
        and only the user can let Claude go on (a dialog on the computer)."""
        self.sup.halted = True
        await self.stop()
        await self.bar.show("stopped", "Parado por você", mode="dry-run")

    async def open(self, target: str) -> list:
        """A web link in the default browser, or a file or folder in its app."""
        self.sup.touch()
        if refused := self.settings.refusal("background"):
            return self._error("opening links and files acts on the computer. " + refused)
        try:
            done = self.files.open(target)
        except (ValueError, RuntimeError, OSError) as exc:
            return self._error(str(exc))
        short = target if len(target) <= 40 else target[:39] + "…"
        await self.bar.show("idle", f"Abriu {short}")
        done["next"] = "it opens in a moment: freefall_target the app (or freefall_apps) to work in it"
        return [TextContent(type="text", text=json.dumps(done, ensure_ascii=False))]

    async def write_file(self, path: str, text: str) -> dict:
        """A new text file in the home folder; nothing is ever replaced."""
        self.sup.touch()
        if refused := self.settings.refusal("background"):
            return dict(error="saving a file acts on the computer. " + refused)
        try:
            done = await asyncio.to_thread(self.files.write, path, text)
        except (ValueError, OSError) as exc:
            return dict(error=str(exc))
        await self.bar.show("idle", f"Salvou {done['saved'].rsplit('/', 1)[-1]}")
        done["next"] = "freefall_open with this path shows it to the user in its app"
        return done

    async def recent_files(self, folder: str = "downloads", query: str | None = None, limit: int = 20) -> dict:
        self.sup.touch()
        try:
            return self.files.recent(folder, query, limit)
        except (ValueError, OSError) as exc:
            return dict(error=str(exc))

    async def read_file(self, path: str, pages: str | None = None) -> list:
        self.sup.touch()
        web = self.files.as_link(path)
        if web and (refused := self.settings.refusal("background")):
            return self._error("reading a web page makes this computer contact a site. " + refused)
        name = web.split("//", 1)[-1].split("/", 1)[0] if web else path.rstrip("/").rsplit("/", 1)[-1]
        await self.bar.show("working", f"Lendo {name}")
        try:
            if web:
                got = await asyncio.to_thread(self.files.read_url, web, None, pages)
            else:
                got = await asyncio.to_thread(self.files.read, path, pages)
        except (ValueError, OSError, RuntimeError, zipfile_error()) as exc:
            return self._error(str(exc))
        await self.bar.show("idle", f"Leu {got['name']}")
        head = dict(name=got["name"], kind=got["kind"])
        for key in ("url", "note"):
            if key in got:
                head[key] = got[key]
        if got["kind"] == "text":
            head["format"] = got.get("format", "text")
            return [
                TextContent(type="text", text=json.dumps(head, ensure_ascii=False)),
                TextContent(type="text", text=got["text"]),
            ]
        if got["kind"] == "image":
            return [
                TextContent(type="text", text=json.dumps(head, ensure_ascii=False)),
                ImageContent(type="image", data=base64.b64encode(got["jpeg"]).decode(), mimeType="image/jpeg"),
            ]
        head["note"] = "no text could be pulled out here (a scanned PDF?): the PDF itself follows"
        return [
            TextContent(type="text", text=json.dumps(head, ensure_ascii=False)),
            EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(
                    uri=f"file:///{got['name']}",
                    mimeType="application/pdf",
                    blob=base64.b64encode(got["data"]).decode(),
                ),
            ),
        ]

    async def selftest(self) -> dict:
        """1. The full screen: the client starts and a frame comes back.
        2. The session: the display server, the window list and the
        accessibility bus that background mode needs (Linux), or the
        permissions the user gave (macOS), with what to do when one is
        missing.
        3. The test app packaged with the extension: its elements are read,
        its password field is not listed, and, when the user's "Permitir
        ações reais" switch is on, text typed by element reaches it in
        background mode without the real mouse. Only the test app is
        touched; it closes afterwards."""
        self.sup.touch()
        report: dict = dict(version=VERSION, client=self.sup.client[-1], platform=self.apps.platform)
        if self.sup.halted:
            report["result"] = "halted: stopped by the user (Esc twice or Parar)"
            return report
        before = self.scope
        failed = False
        advice: list[str] = []
        try:
            s = await self.sup.ensure(Scope(None, "dry-run"))
            data = await s.call("look")
            report["capture"] = dict(ok=True, frame=data["seq"], size=[data["width"], data["height"]])
        except (ClientFailed, ValueError) as exc:
            report["capture"] = dict(ok=False, error=str(exc))
            advice.append(explain(str(exc), "dry-run"))
            failed = True
        await self.sup.stop_client()
        session = await self.sup.doctor()
        accessible = True
        if session is not None:
            completed = os.environ.get("FREEFALL_DESKTOP_SESSION_NOTE")
            if completed:
                session["completed_by_the_extension"] = completed.split(",")
            report["session"] = session
            a11y = session.get("accessibility") or {}
            accessible = bool(a11y.get("ok"))
            if "error" in session:
                failed = True
            elif self.apps.platform == "darwin":
                if not all((session.get(k) or {}).get("ok") for k in ("screen_recording", "accessibility", "input")):
                    failed = True
                    if not any(MAC_PERMISSIONS in a for a in advice):
                        advice.append(MAC_PERMISSIONS)
            elif not accessible:
                failed = True
                advice.append(
                    "The accessibility bus did not answer, so background mode (acting inside one app, and "
                    "typing into it) will not work; drive mode and the direct tools do. Ask the user to close "
                    "Claude Desktop completely and open it again; if it stays like this, to run "
                    "`sudo apt install at-spi2-core` and log in again."
                )
            if session.get("display") == "wayland":
                advice.append(
                    "This is a Wayland session: the window list and background capture are limited. The X11 "
                    "session (chosen on the login screen) works fully."
                )
        fixture = self.sup.fixture()
        if fixture is None:
            report["test_app"] = "not packaged here: skipped"
        elif not accessible:
            report["test_app"] = "skipped: it needs accessibility"
        elif not failed:
            report["test_app"] = result = await self._selftest_fixture(fixture)
            failed = result.get("ok") is False
            if failed and not result.get("elements"):
                advice.append(
                    MAC_PERMISSIONS
                    if self.apps.platform == "darwin"
                    else "The test app opened but none of its buttons or fields could be read. Ask the user to turn "
                    "on accessibility support in the desktop's settings (or to run `gsettings set "
                    "org.gnome.desktop.interface toolkit-accessibility true`) and to log in again."
                )
        self.scope = Scope(before.app, "dry-run")
        await self.sup.stop_client()
        if advice:
            report["advice"] = advice
        report["result"] = "failed" if failed else "ok"
        return report

    async def _selftest_fixture(self, fixture: str | list[str]) -> dict:
        out: dict = {}
        proc = await asyncio.create_subprocess_exec(
            *([fixture] if isinstance(fixture, str) else fixture),
            # The test app must offer its elements whatever the session says.
            env={k: v for k, v in os.environ.items() if k not in ("NO_AT_BRIDGE", "GTK_A11Y")},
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


def zipfile_error():
    import zipfile

    return zipfile.BadZipFile


def build(desktop: Desktop, start_brain, stop_brain) -> FastMCP:
    @asynccontextmanager
    async def lifespan(server):
        await start_brain()
        try:
            yield {}
        finally:
            await desktop.bar.close()
            await desktop.sup.close()
            await stop_brain()

    MCPSettings.model_rebuild()
    m = FastMCP("freefall", instructions=instructions(desktop.apps.platform), lifespan=lifespan)

    @m.tool(annotations=READ_ONLY)
    async def freefall_status() -> dict:
        """Whether the client runs, the scope and mode, which modes the user's switches allow,
        whether Esc twice stopped everything, the last error and the log file."""
        return await desktop.status()

    @m.tool(annotations=READ_ONLY)
    async def freefall_look(image: ImageChoice = "auto", region: list[int] | None = None, find: str | None = None):
        """Look at the current scope: the target app's elements as #N lines, and a JPEG.
        image: "auto" (a picture only when there are no elements, and not again while the
        screen is unchanged), true or false.
        region: [x, y, width, height] in the picture's pixels gives only that part, enlarged up
        to 3x: use it to read small text or a crowded corner instead of guessing.
        find: keep only the elements whose line has these words (accents and case ignored)."""
        return await desktop.look(image, region, find)

    @m.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
    async def freefall_point(marks: list[dict], seconds: float = 8) -> dict:
        """Show the user where something is, without touching it: marks drawn over the screen
        for a few seconds. Each mark is {"x": .., "y": .., "text": ".."} (a ring around a point)
        or {"box": [x, y, width, height], "text": ".."}, in the pixels of the full-screen picture;
        text is optional and short ("Clique aqui"). Use it when the user wants to be guided or to
        do the step themselves. Full screen scope only."""
        return await desktop.point(marks, seconds)

    @m.tool(annotations=READ_ONLY)
    async def freefall_apps(query: str | None = None) -> dict:
        """Open windows (program, title, minimized, runs as administrator) and, with query,
        installed apps whose name matches (Start menu list)."""
        return await desktop.list_apps(query)

    @m.tool(annotations=CHANGES)
    async def freefall_target(app: str | None = None, mode: Mode = "dry-run", image: ImageChoice = "auto"):
        """Choose where to work and how. app: a program or app name (opened if not open); leave it
        out (or "none") for the full screen. mode: dry-run (touches nothing), background (inside the app,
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

    @m.tool(annotations=CHANGES)
    async def freefall_open(target: str):
        """Open a web link (http/https) in the user's default browser, or a file or folder of
        the home folder in its default app. Faster and surer than clicking through menus.
        Programs and scripts are never opened."""
        return await desktop.open(target)

    @m.tool(annotations=READ_ONLY)
    async def freefall_files(folder: str = "downloads", query: str | None = None, limit: int = 20) -> dict:
        """Newest files first in a folder of the home folder: downloads, desktop, documents,
        pictures, music, videos, home, or a path. query keeps names that contain it.
        Use it to find what was just downloaded or saved."""
        return await desktop.recent_files(folder, query, limit)

    @m.tool(annotations=READ_ONLY)
    async def freefall_read(path: str, pages: str | None = None):
        """Bring a file into the conversation: the text of a PDF, a text or office document
        (docx, odt, xlsx, pptx...), or an image. pages: "3" or "2-5" for a long PDF.
        Only files in the user's home folder, never hidden folders.
        path may also be a web address ("https://..." or just "site.com.br"): the whole text of
        that page at once, with its headings and links, far quicker than screenshots and
        scrolling. Public pages only (no login, no cookies); a page drawn by scripts comes back
        thin, with a note. A long text comes in parts: the answer's note says which pages value
        gives the next one."""
        return await desktop.read_file(path, pages)

    @m.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
    async def freefall_write(path: str, text: str) -> dict:
        """Save text as a new file in the user's home folder: notes, a summary, a list, a CSV
        (.txt, .md, .csv, .tsv, .json). A bare name ("resumo.md") goes to the documents folder.
        Never replaces a file: a taken name gets a number. Far surer than typing into an editor."""
        return await desktop.write_file(path, text)

    @m.tool(annotations=READ_ONLY)
    async def freefall_selftest() -> dict:
        """Check this installation: a screen frame comes back, the session's window list and
        accessibility bus answer, and the packaged test app can be read and typed into.
        `advice` says what to tell the user when something is missing."""
        return await desktop.selftest()

    return m
