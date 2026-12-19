#!/usr/bin/env python3
"""Freefall para Claude: the floating bar and the confirmation card (Linux).

Runs on the system's own Python with PyGObject and GTK 3 (on Linux Mint,
Ubuntu and Debian desktops they come with the system), never the brain's
Python.

    freefall_overlay.py bar
        A pill at the top of the screen that shows what Claude is doing.
        Reads one JSON object per line on stdin:
          {"state": "working"|"idle"|"confirm"|"stopped"|"off",
           "mode": "dry-run"|"background"|"drive", "app": "xed",
           "text": "Digitando no Editor de texto"}
        Writes "stop" on stdout when the user presses Parar. It never takes
        the keyboard focus, so it never gets in the way of typing.

    freefall_overlay.py ask TEXT
        A card with the question, Não (the default: Enter and Esc answer
        it) and Sim, and a countdown. Exit 0 for Sim, 1 for Não or no
        answer in time, 2 when it cannot be shown.

    freefall_overlay.py demo
        The bar cycling through its states, for a look at it.
"""

from __future__ import annotations

import json
import math
import sys
import time
import warnings

warnings.filterwarnings("ignore", category=DeprecationWarning)

try:
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_foreign("cairo")  # the orb is drawn with cairo (python3-gi-cairo)
    from gi.repository import Gdk, GLib, Gtk, Pango
except (ImportError, ValueError) as exc:  # no PyGObject / GTK 3 here
    print(f"freefall-overlay: GTK 3 is not available: {exc}", file=sys.stderr)
    sys.exit(2)

ASK_TIMEOUT_S = 55
IDLE_HIDE_S = 12.0
TITLE = "Freefall para Claude"

MODE_NAMES = {"dry-run": "Teste", "background": "Segundo plano", "drive": "Mouse real"}
# Orb colors per state: (inner, outer) RGB.
COLORS = {
    "working": ((0.85, 0.47, 0.34), (0.98, 0.72, 0.45)),  # Claude's coral to amber
    "idle": ((0.36, 0.62, 0.52), (0.58, 0.82, 0.70)),
    "confirm": ((0.95, 0.70, 0.20), (1.00, 0.86, 0.45)),
    "stopped": ((0.80, 0.27, 0.27), (0.95, 0.48, 0.42)),
}

CSS = b"""
.ff-pill {
  background-color: rgba(28, 26, 24, 0.92);
  border-radius: 26px;
  border: 1px solid rgba(255, 255, 255, 0.10);
  padding: 6px 8px 6px 10px;
}
.ff-card {
  background-color: rgba(28, 26, 24, 0.96);
  border-radius: 22px;
  border: 1px solid rgba(255, 255, 255, 0.12);
  padding: 20px 22px 18px 22px;
}
.ff-title { color: rgba(255, 255, 255, 0.62); font-size: 10.5px; font-weight: 600; letter-spacing: 0.4px; }
.ff-text { color: #f6f1ea; font-size: 13px; font-weight: 600; }
.ff-chip {
  color: #1c1a18; background-color: #e9c46a; border-radius: 9px;
  padding: 1px 8px; font-size: 10px; font-weight: 700;
}
.ff-chip.drive { background-color: #f4a261; }
.ff-chip.dry-run { background-color: #a8dadc; }
.ff-stop {
  color: #fff; background-image: none; background-color: #c8553d;
  border: none; border-radius: 16px; padding: 4px 14px; font-weight: 700; font-size: 12px;
  box-shadow: none; text-shadow: none;
}
.ff-stop:hover { background-color: #d9664d; }
.ff-stop:disabled { background-color: rgba(255, 255, 255, 0.10); color: rgba(255, 255, 255, 0.45); }
.ff-question { color: #f6f1ea; font-size: 14px; }
.ff-heading { color: #ffffff; font-size: 16px; font-weight: 700; }
.ff-no, .ff-yes {
  background-image: none; border: none; border-radius: 14px; padding: 8px 22px;
  font-weight: 700; font-size: 13px; box-shadow: none; text-shadow: none;
}
.ff-no { color: #1c1a18; background-color: #f6f1ea; }
.ff-no:focus { box-shadow: 0 0 0 3px rgba(233, 196, 106, 0.9); }
.ff-yes { color: #ffffff; background-color: rgba(255, 255, 255, 0.14); }
.ff-yes:hover { background-color: #c8553d; }
.ff-count { color: rgba(255, 255, 255, 0.55); font-size: 11px; }
"""


def question_text(text: str) -> str:
    """The client's question without its closing "Permitir? Sem resposta
    em 55 segundos..." line: the card asks with its buttons and counts down."""
    text = text.strip()
    cut = text.rfind("\n\nPermitir?")
    return text[:cut].rstrip() if cut > 0 else text


def load_css() -> None:
    provider = Gtk.CssProvider()
    provider.load_from_data(CSS)
    Gtk.StyleContext.add_provider_for_screen(
        Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )


def transparent(win: Gtk.Window) -> None:
    """Rounded corners need an RGBA visual and a compositor (Cinnamon has one)."""
    screen = win.get_screen()
    visual = screen.get_rgba_visual()
    if visual is not None and screen.is_composited():
        win.set_visual(visual)
    win.set_app_paintable(True)

    def clear(_w, cr):
        cr.set_source_rgba(0, 0, 0, 0)
        cr.set_operator(0)  # CLEAR
        cr.paint()
        cr.set_operator(2)  # OVER
        return False

    win.connect("draw", clear)


class Orb(Gtk.DrawingArea):
    """The animated dot: a breathing glow and, while working, a turning arc."""

    def __init__(self, size: int = 30):
        super().__init__()
        self.size = size
        self.state = "idle"
        self.t0 = time.monotonic()
        self.set_size_request(size, size)
        self.connect("draw", self.on_draw)
        GLib.timeout_add(33, self.tick)

    def tick(self) -> bool:
        self.queue_draw()
        return True

    def on_draw(self, _w, cr) -> bool:
        t = time.monotonic() - self.t0
        s = self.size
        cx = cy = s / 2
        inner, outer = COLORS.get(self.state, COLORS["idle"])
        speed = {"working": 2.6, "confirm": 4.0, "stopped": 0.0}.get(self.state, 1.0)
        pulse = 0.5 + 0.5 * math.sin(t * speed) if speed else 1.0
        # Glow.
        r_glow = s * (0.36 + 0.10 * pulse)
        for i in range(6, 0, -1):
            cr.set_source_rgba(*outer, 0.05 * i * (0.6 + 0.4 * pulse))
            cr.arc(cx, cy, r_glow * (0.55 + i * 0.09), 0, 2 * math.pi)
            cr.fill()
        # Core.
        cr.set_source_rgb(*inner)
        cr.arc(cx, cy, s * 0.22, 0, 2 * math.pi)
        cr.fill()
        if self.state in ("working", "confirm"):
            start = (t * (3.2 if self.state == "working" else 1.6)) % (2 * math.pi)
            cr.set_line_width(2.2)
            cr.set_source_rgba(*outer, 0.95)
            cr.arc(cx, cy, s * 0.40, start, start + math.pi * 0.9)
            cr.stroke()
        return False


class Bar:
    def __init__(self, demo: bool = False):
        self.win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        w = self.win
        w.set_title(TITLE)
        w.set_wmclass("freefall-overlay", "Freefall-overlay")
        w.set_decorated(False)
        w.set_resizable(False)
        w.set_keep_above(True)
        w.set_skip_taskbar_hint(True)
        w.set_skip_pager_hint(True)
        w.set_accept_focus(False)
        w.set_focus_on_map(False)
        w.set_type_hint(Gdk.WindowTypeHint.UTILITY)
        w.stick()
        transparent(w)

        pill = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        pill.get_style_context().add_class("ff-pill")
        self.orb = Orb(30)
        pill.pack_start(self.orb, False, False, 0)

        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.title = Gtk.Label(label="Claude")
        self.title.get_style_context().add_class("ff-title")
        self.title.set_xalign(0)
        self.chip = Gtk.Label(label="Teste")
        self.chip.get_style_context().add_class("ff-chip")
        top.pack_start(self.title, False, False, 0)
        top.pack_start(self.chip, False, False, 0)
        self.text = Gtk.Label(label="Pronto")
        self.text.get_style_context().add_class("ff-text")
        self.text.set_xalign(0)
        self.text.set_ellipsize(Pango.EllipsizeMode.END)
        self.text.set_max_width_chars(34)
        self.text.set_width_chars(34)
        texts.pack_start(top, False, False, 0)
        texts.pack_start(self.text, False, False, 0)
        pill.pack_start(texts, True, True, 0)

        self.stop = Gtk.Button(label="Parar")
        self.stop.get_style_context().add_class("ff-stop")
        self.stop.set_can_focus(False)
        self.stop.set_tooltip_text("Para tudo, como Esc duas vezes")
        self.stop.connect("clicked", self.on_stop)
        pill.pack_start(self.stop, False, False, 0)

        outer = Gtk.Box()
        outer.set_border_width(6)
        outer.add(pill)
        w.add(outer)
        w.connect("realize", lambda *_: self.place())
        self.shown = False
        self.opacity = 0.0
        self.target_opacity = 0.0
        self.last_activity = time.monotonic()
        self.state = "idle"
        GLib.timeout_add(30, self.fade)
        GLib.timeout_add(1000, self.idle_check)
        if demo:
            self.demo_steps = [
                dict(state="working", mode="background", app="xed", text="Abrindo o Editor de textos"),
                dict(state="working", mode="background", app="xed", text="Digitando o resumo da Hipocrática"),
                dict(state="confirm", mode="drive", text="Esperando sua resposta: enviar o e-mail?"),
                dict(state="working", mode="drive", text="Clicando em Enviar"),
                dict(state="idle", mode="drive", text="Pronto"),
                dict(state="stopped", mode="dry-run", text="Parado por você"),
            ]
            GLib.timeout_add(1800, self.demo)
        else:
            GLib.io_add_watch(sys.stdin.fileno(), GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self.on_stdin)

    def place(self) -> None:
        display = Gdk.Display.get_default()
        mon = display.get_primary_monitor() or display.get_monitor(0)
        geo = mon.get_workarea() if hasattr(mon, "get_workarea") else mon.get_geometry()
        width, _h = self.win.get_size()
        self.win.move(geo.x + (geo.width - width) // 2, geo.y + 10)

    def demo(self) -> bool:
        if not self.demo_steps:
            Gtk.main_quit()
            return False
        self.update(self.demo_steps.pop(0))
        return True

    def on_stdin(self, fd, cond) -> bool:
        if cond & (GLib.IO_HUP | GLib.IO_ERR):
            line = sys.stdin.readline()
            if not line:
                Gtk.main_quit()
                return False
        line = sys.stdin.readline()
        if not line:
            Gtk.main_quit()
            return False
        try:
            msg = json.loads(line)
        except ValueError:
            return True
        if isinstance(msg, dict):
            self.update(msg)
        return True

    def update(self, msg: dict) -> None:
        state = msg.get("state", "working")
        if state == "off":
            self.target_opacity = 0.0
            return
        self.state = state
        self.orb.state = state
        mode = msg.get("mode") or "dry-run"
        self.chip.set_text(MODE_NAMES.get(mode, mode))
        ctx = self.chip.get_style_context()
        for m in MODE_NAMES:
            ctx.remove_class(m)
        ctx.add_class(mode)
        app = msg.get("app")
        self.title.set_text(f"Claude · {app}" if app else "Claude")
        text = msg.get("text") or {"idle": "Pronto", "stopped": "Parado por você"}.get(state, "Trabalhando…")
        self.text.set_text(text)
        self.stop.set_sensitive(state != "stopped")
        self.last_activity = time.monotonic()
        self.target_opacity = 1.0
        if not self.shown:
            Gtk.Widget.set_opacity(self.win, 0.0)
            self.win.show_all()
            self.place()
            self.shown = True

    def idle_check(self) -> bool:
        if self.state in ("idle", "stopped") and time.monotonic() - self.last_activity > IDLE_HIDE_S:
            self.target_opacity = 0.0
        return True

    def fade(self) -> bool:
        if not self.shown:
            return True
        step = 0.12
        if abs(self.opacity - self.target_opacity) > 0.01:
            self.opacity += step if self.target_opacity > self.opacity else -step
            self.opacity = min(1.0, max(0.0, self.opacity))
            Gtk.Widget.set_opacity(self.win, self.opacity)
            if self.opacity <= 0.0:
                self.win.hide()
                self.shown = False
        return True

    def on_stop(self, _b) -> None:
        print("stop", flush=True)
        self.update(dict(state="stopped", mode="dry-run", text="Parado por você"))


class Ask:
    """The confirmation card. Não is the default; no answer is a Não."""

    def __init__(self, question: str):
        self.answer = 1
        self.deadline = time.monotonic() + ASK_TIMEOUT_S
        w = self.win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        w.set_title(TITLE)
        w.set_wmclass("freefall-overlay", "Freefall-overlay")
        w.set_decorated(False)
        w.set_resizable(False)
        w.set_keep_above(True)
        w.set_skip_taskbar_hint(True)
        w.set_position(Gtk.WindowPosition.CENTER_ALWAYS)
        w.set_type_hint(Gdk.WindowTypeHint.DIALOG)
        w.stick()
        transparent(w)

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        card.get_style_context().add_class("ff-card")
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.orb = Orb(34)
        self.orb.state = "confirm"
        heading = Gtk.Label(label="O Claude pede sua permissão")
        heading.get_style_context().add_class("ff-heading")
        heading.set_xalign(0)
        head.pack_start(self.orb, False, False, 0)
        head.pack_start(heading, True, True, 0)
        card.pack_start(head, False, False, 0)

        q = Gtk.Label(label=question)
        q.get_style_context().add_class("ff-question")
        q.set_xalign(0)
        q.set_line_wrap(True)
        q.set_max_width_chars(52)
        q.set_selectable(False)
        card.pack_start(q, False, False, 0)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.count = Gtk.Label(label="")
        self.count.get_style_context().add_class("ff-count")
        self.count.set_xalign(0)
        no = Gtk.Button(label="Não")
        no.get_style_context().add_class("ff-no")
        yes = Gtk.Button(label="Sim")
        yes.get_style_context().add_class("ff-yes")
        yes.set_can_default(False)
        no.connect("clicked", lambda *_: self.done(1))
        yes.connect("clicked", lambda *_: self.done(0))
        row.pack_start(self.count, True, True, 0)
        row.pack_start(no, False, False, 0)
        row.pack_start(yes, False, False, 0)
        card.pack_start(row, False, False, 0)

        outer = Gtk.Box()
        outer.set_border_width(8)
        outer.add(card)
        w.add(outer)
        w.connect("key-press-event", self.on_key)
        w.connect("delete-event", lambda *_: self.done(1) or True)
        w.show_all()
        no.grab_focus()
        w.present()
        GLib.timeout_add(200, self.tick)

    def on_key(self, _w, ev) -> bool:
        if ev.keyval in (Gdk.KEY_Escape,):
            self.done(1)
            return True
        return False

    def tick(self) -> bool:
        left = self.deadline - time.monotonic()
        if left <= 0:
            self.done(1)
            return False
        self.count.set_text(f"Sem resposta em {math.ceil(left)} s, vale Não")
        return True

    def done(self, answer: int) -> None:
        self.answer = answer
        Gtk.main_quit()


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("bar", "ask", "demo"):
        print(__doc__, file=sys.stderr)
        return 2
    if Gdk.Display.get_default() is None:
        print("freefall-overlay: no display", file=sys.stderr)
        return 2
    load_css()
    if argv[0] == "ask":
        if len(argv) != 2 or not argv[1].strip():
            return 2
        ask = Ask(question_text(argv[1])[:600])
        Gtk.main()
        return ask.answer
    Bar(demo=argv[0] == "demo")
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
