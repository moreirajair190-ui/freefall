#!/usr/bin/env python3
"""Freefall para Claude: the floating bar and the confirmation card (Linux).

Runs on the system's own Python with PyGObject and GTK 3 (on Linux Mint,
Ubuntu and Debian desktops they come with the system), never the brain's
Python.

    freefall_overlay.py bar
        A small floating capsule that shows what Claude is doing. The user
        drags it anywhere (the place is remembered); after a moment with
        nothing to say it shrinks to a dot, then fades out.
        Reads one JSON object per line on stdin:
          {"state": "working"|"idle"|"confirm"|"stopped"|"off",
           "mode": "dry-run"|"background"|"drive", "app": "xed",
           "text": "Digitando no Editor de texto"}
        Writes "stop" on stdout when the user presses the stop button. It
        never takes the keyboard focus, so it never gets in the way of typing.
        {"cloak": true} makes it invisible at once, for a screenshot that
        must not show it, and answers "cloaked yes X Y W H" (or "cloaked no
        ..." when nothing was showing; the numbers say where the bar is, as
        fractions of the main screen); {"cloak": false} brings it back.

    freefall_overlay.py marks
        Draws marks over the screen for a few seconds: a ring around a
        point, a box, each with an optional short text. Clicks pass through.
        Reads one JSON object on stdin:
          {"frame": [1600, 900], "seconds": 8,
           "marks": [{"x": 800, "y": 300, "text": "Clique aqui"},
                     {"box": [100, 200, 300, 80], "text": "Este campo"}]}
        Coordinates are in the pixels of a frame that shows the main screen.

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
import os
import sys
import time
import warnings

warnings.filterwarnings("ignore", category=DeprecationWarning)

try:
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("PangoCairo", "1.0")
    gi.require_foreign("cairo")  # the capsule is drawn with cairo (python3-gi-cairo)
    import cairo
    from gi.repository import Gdk, GLib, Gtk, Pango, PangoCairo
except (ImportError, ValueError) as exc:  # no PyGObject / GTK 3 here
    print(f"freefall-overlay: GTK 3 is not available: {exc}", file=sys.stderr)
    sys.exit(2)

ASK_TIMEOUT_S = 55
# With nothing new to say the capsule shrinks to its dot, then fades out.
IDLE_SHRINK_S = 3.5
IDLE_HIDE_S = 14.0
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
.ff-card {
  background-color: rgba(28, 26, 24, 0.96);
  border-radius: 22px;
  border: 1px solid rgba(255, 255, 255, 0.12);
  padding: 20px 22px 18px 22px;
}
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


def ease(current: float, target: float, dt: float, speed: float = 14.0) -> float:
    """Move `current` toward `target`, fast at first and soft at the end,
    the same at any frame rate."""
    if abs(target - current) < 0.002:
        return target
    return current + (target - current) * (1.0 - math.exp(-dt * speed))


def mix(a, b, k: float):
    return tuple(x + (y - x) * k for x, y in zip(a, b))


def rounded(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    r = min(r, w / 2, h / 2)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def draw_orb(cr, cx: float, cy: float, size: float, state: str, t: float, inner=None, outer=None) -> None:
    """The animated dot: a breathing glow and, while working, a turning arc."""
    base_inner, base_outer = COLORS.get(state, COLORS["idle"])
    inner = inner or base_inner
    outer = outer or base_outer
    speed = {"working": 2.6, "confirm": 4.0, "stopped": 0.0}.get(state, 1.0)
    pulse = 0.5 + 0.5 * math.sin(t * speed) if speed else 1.0
    r_glow = size * (0.36 + 0.10 * pulse)
    for i in range(6, 0, -1):
        cr.set_source_rgba(*outer, 0.05 * i * (0.6 + 0.4 * pulse))
        cr.arc(cx, cy, r_glow * (0.55 + i * 0.09), 0, 2 * math.pi)
        cr.fill()
    cr.set_source_rgb(*inner)
    cr.arc(cx, cy, size * 0.22, 0, 2 * math.pi)
    cr.fill()
    if state in ("working", "confirm"):
        start = (t * (3.2 if state == "working" else 1.6)) % (2 * math.pi)
        cr.set_line_width(2.0)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_source_rgba(*outer, 0.95)
        cr.arc(cx, cy, size * 0.40, start, start + math.pi * 0.9)
        cr.stroke()


class Orb(Gtk.DrawingArea):
    """The dot as a widget, for the confirmation card."""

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
        draw_orb(cr, self.size / 2, self.size / 2, self.size, self.state, time.monotonic() - self.t0)
        return False


class Capsule:
    """The floating capsule's look and motion, apart from its window so it
    can be drawn anywhere (the tests draw it to a picture).

    One line: the dot, what Claude is doing, the mode in a quieter tone and a
    round stop button. Its width follows the text; with nothing new to say it
    shrinks to the dot alone, and it opens again under the pointer."""

    HEIGHT = 40.0
    MIN_WIDTH = 150.0
    MAX_WIDTH = 440.0
    FONT = "Inter, Ubuntu, Noto Sans, Cantarell, Sans"

    def __init__(self):
        self.state = "idle"
        self.mode = "dry-run"
        self.text = "Pronto"
        self.old_text = ""
        self.text_k = 1.0  # 0: the old text shows, 1: the new one
        self.width = self.HEIGHT
        self.open_k = 0.0  # 0: the dot alone, 1: fully open
        self.show_k = 0.0  # 0: invisible, 1: shown
        self.stop_k = 0.0  # the stop button's hover glow
        self.stop_show = 1.0
        self.inner, self.outer = COLORS["idle"]
        self.t = 0.0
        self.visible = False
        self.hover = False
        self.hover_stop = False
        self.last_activity = 0.0
        self.pressed_k = 0.0

    # --- what it shows -----------------------------------------------------

    def set(self, state: str, mode: str, text: str) -> None:
        if not self.visible:
            # Appearing: the text is simply there, with nothing to fade from.
            self.old_text, self.text, self.text_k = "", text, 1.0
        elif text != self.text:
            self.old_text, self.text, self.text_k = self.text, text, 0.0
        self.state, self.mode = state, mode
        self.last_activity = self.t
        self.visible = True

    def wants_open(self) -> bool:
        if self.hover or self.state in ("working", "confirm"):
            return True
        return self.t - self.last_activity < IDLE_SHRINK_S

    def wants_shown(self) -> bool:
        if not self.visible:
            return False
        if self.hover or self.state in ("working", "confirm"):
            return True
        return self.t - self.last_activity < IDLE_HIDE_S

    def secondary(self) -> str:
        return MODE_NAMES.get(self.mode, self.mode)

    # --- layout ------------------------------------------------------------

    def _layout(self, cr, text: str, weight, size: float):
        layout = PangoCairo.create_layout(cr)
        font = Pango.FontDescription(self.FONT)
        font.set_absolute_size(size * Pango.SCALE)
        font.set_weight(weight)
        layout.set_font_description(font)
        layout.set_text(text, -1)
        layout.set_single_paragraph_mode(True)
        return layout

    def _main(self, cr, text: str):
        """The main line, cut with "…" so the mode and the stop button
        always fit beside it."""
        mode = self._layout(cr, self.secondary(), Pango.Weight.NORMAL, 11.5).get_pixel_size()[0]
        layout = self._layout(cr, text, Pango.Weight.SEMIBOLD, 13)
        layout.set_ellipsize(Pango.EllipsizeMode.END)
        layout.set_width(int(self.MAX_WIDTH - 40 - 12 - mode - 10 - 34) * Pango.SCALE)
        return layout

    def open_width(self, cr) -> float:
        """How wide the open capsule is for the current text."""
        main = self._main(cr, self.text).get_pixel_size()[0]
        mode = self._layout(cr, self.secondary(), Pango.Weight.NORMAL, 11.5).get_pixel_size()[0]
        stop = 34 if self.state != "stopped" else 8
        return max(self.MIN_WIDTH, min(self.MAX_WIDTH, 40 + main + 12 + mode + 10 + stop))

    def stop_center(self, x: float, y: float) -> tuple[float, float]:
        return x + self.width - self.HEIGHT / 2, y + self.HEIGHT / 2

    def over_stop(self, px: float, py: float, x: float, y: float) -> bool:
        if self.state == "stopped" or self.open_k < 0.6:
            return False
        cx, cy = self.stop_center(x, y)
        return math.hypot(px - cx, py - cy) <= 15

    def inside(self, px: float, py: float, x: float, y: float) -> bool:
        return x <= px <= x + self.width and y <= py <= y + self.HEIGHT

    # --- motion ------------------------------------------------------------

    def step(self, dt: float, cr) -> None:
        self.t += dt
        target = self.open_width(cr) if self.wants_open() else self.HEIGHT
        self.width = ease(self.width, target, dt, 13.0)
        full = max(self.open_width(cr), self.HEIGHT + 1)
        self.open_k = max(0.0, min(1.0, (self.width - self.HEIGHT) / (full - self.HEIGHT)))
        self.show_k = ease(self.show_k, 1.0 if self.wants_shown() else 0.0, dt, 9.0)
        self.text_k = ease(self.text_k, 1.0, dt, 11.0)
        self.stop_k = ease(self.stop_k, 1.0 if self.hover_stop else 0.0, dt, 18.0)
        self.stop_show = ease(self.stop_show, 0.0 if self.state == "stopped" else 1.0, dt, 12.0)
        inner, outer = COLORS.get(self.state, COLORS["idle"])
        k = 1.0 - math.exp(-dt * 8.0)
        self.inner, self.outer = mix(self.inner, inner, k), mix(self.outer, outer, k)

    # --- drawing -----------------------------------------------------------

    def draw(self, cr, x: float, y: float) -> None:
        """The capsule with its top-left corner at (x, y)."""
        h, w = self.HEIGHT, self.width
        a = self.show_k
        if a <= 0.01:
            return
        y += (1.0 - a) * 8.0  # rises into place as it appears
        # A soft shadow under it.
        for i in range(5, 0, -1):
            cr.set_source_rgba(0, 0, 0, 0.035 * a)
            rounded(cr, x - i, y - i + 3, w + 2 * i, h + 2 * i, (h + 2 * i) / 2)
            cr.fill()
        rounded(cr, x, y, w, h, h / 2)
        cr.set_source_rgba(0.085, 0.080, 0.075, 0.94 * a)
        cr.fill_preserve()
        cr.save()
        cr.clip()
        # A faint light on the upper half, and a band of light that crosses
        # the capsule while Claude works.
        glow = cairo.LinearGradient(0, y, 0, y + h)
        glow.add_color_stop_rgba(0, 1, 1, 1, 0.055 * a)
        glow.add_color_stop_rgba(0.55, 1, 1, 1, 0.0)
        cr.set_source(glow)
        cr.paint()
        if self.state in ("working", "confirm") and self.open_k > 0.2:
            span = w + 160
            pos = x - 80 + (self.t * 150) % span
            band = cairo.LinearGradient(pos - 70, 0, pos + 70, 0)
            band.add_color_stop_rgba(0, *self.outer, 0.0)
            band.add_color_stop_rgba(0.5, *self.outer, 0.10 * a * self.open_k)
            band.add_color_stop_rgba(1, *self.outer, 0.0)
            cr.set_source(band)
            cr.paint()
        cr.restore()
        rounded(cr, x + 0.5, y + 0.5, w - 1, h - 1, h / 2)
        cr.set_line_width(1.0)
        cr.set_source_rgba(1, 1, 1, 0.10 * a)
        cr.stroke()

        cr.push_group()
        draw_orb(cr, x + h / 2, y + h / 2, 28, self.state, self.t, self.inner, self.outer)
        cr.pop_group_to_source()
        cr.paint_with_alpha(a)

        k = self.open_k
        if k <= 0.02:
            return
        cr.save()
        rounded(cr, x, y, w, h, h / 2)
        cr.clip()
        text_x = x + 40
        stop_room = 34 * self.stop_show + 8 * (1 - self.stop_show)
        room = max(0.0, w - 40 - stop_room)
        cr.rectangle(text_x, y, room, h)
        cr.clip()
        main_w = 0
        for text, alpha, dy in (
            (self.old_text, (1 - self.text_k), -7 * self.text_k),
            (self.text, self.text_k, 7 * (1 - self.text_k)),
        ):
            if not text or alpha <= 0.01:
                continue
            layout = self._main(cr, text)
            tw, th = layout.get_pixel_size()
            if text is self.text:
                main_w = tw
            cr.move_to(text_x, y + (h - th) / 2 + dy)
            cr.set_source_rgba(0.965, 0.945, 0.918, alpha * a * k)
            PangoCairo.show_layout(cr, layout)
        mode = self._layout(cr, self.secondary(), Pango.Weight.NORMAL, 11.5)
        _mw, mh = mode.get_pixel_size()
        tint = {"drive": (0.96, 0.64, 0.38), "background": (0.91, 0.77, 0.42)}.get(self.mode, (0.66, 0.85, 0.86))
        cr.move_to(text_x + main_w + 12, y + (h - mh) / 2 + 0.5)
        cr.set_source_rgba(*tint, 0.80 * a * k * self.text_k)
        PangoCairo.show_layout(cr, mode)
        cr.restore()

        # The stop button: a round one with a small square.
        s = self.stop_show * k * a
        if s > 0.02:
            cx, cy = self.stop_center(x, y)
            r = 12.5 + 1.0 * self.stop_k - 1.5 * self.pressed_k
            base, hot = (1, 1, 1), (0.86, 0.36, 0.26)
            cr.arc(cx, cy, r, 0, 2 * math.pi)
            cr.set_source_rgba(*mix(base, hot, self.stop_k), (0.10 + 0.90 * self.stop_k) * s)
            cr.fill()
            q = 4.2
            rounded(cr, cx - q, cy - q, 2 * q, 2 * q, 1.6)
            cr.set_source_rgba(1, 1, 1, (0.78 + 0.22 * self.stop_k) * s)
            cr.fill()


def state_dir() -> str:
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "FreefallClaude")


class Bar:
    """The capsule's window: transparent, always on top, never focused. The
    window keeps one size; the capsule changes width inside it, so nothing
    jumps. Only the capsule itself takes the pointer: around it, clicks go
    to whatever is underneath."""

    WIDTH = int(Capsule.MAX_WIDTH) + 28
    HEIGHT = int(Capsule.HEIGHT) + 30
    POSITION_FILE = "bar-position.json"

    def __init__(self, demo: bool = False):
        self.capsule = Capsule()
        # Text is measured here, off screen, between frames.
        self.measure = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))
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
        w.set_default_size(self.WIDTH, self.HEIGHT)
        w.set_size_request(self.WIDTH, self.HEIGHT)
        w.stick()
        screen = w.get_screen()
        visual = screen.get_rgba_visual()
        self.composited = visual is not None and screen.is_composited()
        if self.composited:
            w.set_visual(visual)
        w.set_app_paintable(True)
        w.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
            | Gdk.EventMask.ENTER_NOTIFY_MASK
        )
        w.connect("draw", self.on_draw)
        w.connect("button-press-event", self.on_press)
        w.connect("button-release-event", self.on_release)
        w.connect("motion-notify-event", self.on_motion)
        w.connect("leave-notify-event", self.on_leave)
        w.connect("configure-event", self.on_configure)
        self.shown = False
        self.cloaked = False
        self.last_frame = None
        self.shape_key = None
        self.dragged = False
        self.press_on_stop = False
        self.save_timer = 0
        self.position = self.load_position()
        if demo:
            self.demo_steps = [
                dict(state="working", mode="background", app="xed", text="Abrindo o Editor de texto"),
                dict(state="working", mode="background", app="xed", text="Digitando o resumo da Hipocrática"),
                dict(state="confirm", mode="drive", text="Esperando sua resposta"),
                dict(state="working", mode="drive", text="Clicando em Enviar"),
                dict(state="idle", mode="drive", text="Pronto"),
                dict(state="stopped", mode="dry-run", text="Parado por você"),
            ]
            GLib.timeout_add(1500, self.demo)
        else:
            GLib.io_add_watch(sys.stdin.fileno(), GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self.on_stdin)

    # --- where it sits -----------------------------------------------------

    def origin(self) -> tuple[float, float]:
        """The capsule's top-left corner inside the window: centered."""
        return (self.WIDTH - self.capsule.width) / 2, (self.HEIGHT - Capsule.HEIGHT) / 2 - 2

    def monitors(self) -> list:
        display = Gdk.Display.get_default()
        out = []
        for i in range(display.get_n_monitors()):
            mon = display.get_monitor(i)
            out.append(mon.get_workarea() if hasattr(mon, "get_workarea") else mon.get_geometry())
        return out

    def default_position(self) -> tuple[int, int]:
        """Bottom center of the main screen, clear of tabs and title bars."""
        display = Gdk.Display.get_default()
        mon = display.get_primary_monitor() or display.get_monitor(0)
        geo = mon.get_workarea() if hasattr(mon, "get_workarea") else mon.get_geometry()
        return geo.x + (geo.width - self.WIDTH) // 2, geo.y + geo.height - self.HEIGHT - 18

    def load_position(self) -> tuple[int, int] | None:
        """Where the user left the capsule, if that place is still on a screen."""
        try:
            with open(os.path.join(state_dir(), self.POSITION_FILE), encoding="utf-8") as f:
                saved = json.load(f)
            x, y = int(saved["x"]), int(saved["y"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        cx, cy = x + self.WIDTH // 2, y + self.HEIGHT // 2
        for geo in self.monitors():
            if geo.x <= cx <= geo.x + geo.width and geo.y <= cy <= geo.y + geo.height:
                return x, y
        return None

    def save_position(self) -> bool:
        self.save_timer = 0
        x, y = self.win.get_position()
        self.position = (x, y)
        try:
            os.makedirs(state_dir(), exist_ok=True)
            with open(os.path.join(state_dir(), self.POSITION_FILE), "w", encoding="utf-8") as f:
                json.dump(dict(x=x, y=y), f)
        except OSError:
            pass
        return False

    def place(self) -> None:
        self.win.move(*(self.position or self.default_position()))

    def on_configure(self, _w, _ev) -> bool:
        # Only a move the user made is remembered.
        if self.dragged:
            if self.save_timer:
                GLib.source_remove(self.save_timer)
            self.save_timer = GLib.timeout_add(500, self.save_position)
        return False

    # --- the pointer -------------------------------------------------------

    def on_press(self, _w, ev) -> bool:
        ox, oy = self.origin()
        c = self.capsule
        if ev.button != 1 or not c.inside(ev.x, ev.y, ox, oy):
            return False
        if ev.type == Gdk.EventType.DOUBLE_BUTTON_PRESS and not c.over_stop(ev.x, ev.y, ox, oy):
            # Twice on the capsule: back to its usual place.
            self.position = None
            self.dragged = False
            try:
                os.remove(os.path.join(state_dir(), self.POSITION_FILE))
            except OSError:
                pass
            self.place()
            return True
        if c.over_stop(ev.x, ev.y, ox, oy):
            self.press_on_stop = True
            c.pressed_k = 1.0
            return True
        # Anywhere else on it: the user carries it to another place.
        self.dragged = True
        self.win.begin_move_drag(1, int(ev.x_root), int(ev.y_root), ev.time)
        return True

    def on_release(self, _w, ev) -> bool:
        ox, oy = self.origin()
        c = self.capsule
        c.pressed_k = 0.0
        if self.press_on_stop and c.over_stop(ev.x, ev.y, ox, oy):
            self.on_stop()
        self.press_on_stop = False
        return True

    def on_motion(self, _w, ev) -> bool:
        ox, oy = self.origin()
        c = self.capsule
        c.hover = c.inside(ev.x, ev.y, ox, oy)
        c.hover_stop = c.over_stop(ev.x, ev.y, ox, oy)
        window = self.win.get_window()
        if window is not None:
            name = "pointer" if c.hover_stop else ("grab" if c.hover else "default")
            window.set_cursor(Gdk.Cursor.new_from_name(window.get_display(), name))
        return False

    def on_leave(self, _w, _ev) -> bool:
        self.capsule.hover = self.capsule.hover_stop = False
        return False

    def on_stop(self) -> None:
        print("stop", flush=True)
        self.update(dict(state="stopped", mode="dry-run", text="Parado por você"))

    # --- messages ----------------------------------------------------------

    def demo(self) -> bool:
        if not self.demo_steps:
            Gtk.main_quit()
            return False
        self.update(self.demo_steps.pop(0))
        return True

    def on_stdin(self, fd, cond) -> bool:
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

    def cloak(self, on: bool) -> None:
        """Out of sight at once (and back): the window stays where it is and
        keeps its state, only its opacity changes, so nothing animates."""
        showing = self.shown and self.capsule.show_k > 0.02
        if on:
            self.cloaked = True
            self.win.set_opacity(0.0)
            # The X server must have it before the answer goes out.
            Gdk.Display.get_default().sync()
            # Where the window is, as fractions of the main screen: the
            # server leaves that part out when it compares two screenshots.
            display = Gdk.Display.get_default()
            mon = (display.get_primary_monitor() or display.get_monitor(0)).get_geometry()
            x, y = self.win.get_position()
            where = "%.4f %.4f %.4f %.4f" % (
                (x - mon.x) / mon.width, (y - mon.y) / mon.height, self.WIDTH / mon.width, self.HEIGHT / mon.height,
            )  # fmt: skip
            print(("cloaked yes " if showing else "cloaked no ") + where, flush=True)
        elif self.cloaked:
            self.cloaked = False
            self.win.set_opacity(1.0)

    def update(self, msg: dict) -> None:
        if "cloak" in msg:
            self.cloak(bool(msg["cloak"]))
            return
        state = msg.get("state", "working")
        c = self.capsule
        if state == "off":
            c.visible = False
            return
        mode = msg.get("mode") or "dry-run"
        text = msg.get("text") or {"idle": "Pronto", "stopped": "Parado por você"}.get(state, "Trabalhando…")
        c.set(state, mode, " ".join(str(text).split()))
        if not self.shown:
            self.win.show_all()
            self.place()
            self.shown = True
            self.last_frame = None
            self.win.add_tick_callback(self.on_tick)

    # --- frames ------------------------------------------------------------

    def on_tick(self, _w, clock) -> bool:
        now = clock.get_frame_time() / 1e6
        dt = 0.016 if self.last_frame is None else max(0.0, min(0.1, now - self.last_frame))
        self.last_frame = now
        c = self.capsule
        window = self.win.get_window()
        if window is None:
            return True
        c.step(dt, self.measure)
        if c.show_k <= 0.01 and not c.wants_shown():
            self.win.hide()
            self.shown = False
            return False
        self.reshape()
        self.win.queue_draw()
        return True

    def reshape(self) -> None:
        """Only the capsule takes the pointer; without a compositor it is
        also the only part of the window that exists."""
        ox, oy = self.origin()
        key = (round(ox), round(self.capsule.width))
        if key == self.shape_key:
            return
        self.shape_key = key
        rect = cairo.RectangleInt(int(ox) - 2, int(oy) - 2, int(self.capsule.width) + 4, int(Capsule.HEIGHT) + 4)
        region = cairo.Region(rect)
        self.win.input_shape_combine_region(region)
        if not self.composited:
            self.win.shape_combine_region(region)

    def on_draw(self, _w, cr) -> bool:
        cr.set_operator(cairo.OPERATOR_SOURCE)
        if self.composited:
            cr.set_source_rgba(0, 0, 0, 0)
        else:
            cr.set_source_rgb(0.085, 0.080, 0.075)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        ox, oy = self.origin()
        self.capsule.draw(cr, ox, oy)
        return True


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


class Marks:
    """Marks over the main screen for a few seconds: Claude pointing at
    things for the user. One transparent window the size of the screen that
    takes no click and no key; it fades in, each ring breathes, and it
    fades out and ends by itself."""

    MAX_MARKS = 12
    MAX_SECONDS = 30.0
    COLOR = (0.98, 0.52, 0.36)

    def __init__(self, spec: dict):
        frame = spec.get("frame") or [0, 0]
        self.fw, self.fh = max(1.0, float(frame[0])), max(1.0, float(frame[1]))
        self.seconds = max(1.0, min(self.MAX_SECONDS, float(spec.get("seconds") or 8)))
        self.marks = [m for m in (spec.get("marks") or []) if isinstance(m, dict)][: self.MAX_MARKS]
        display = Gdk.Display.get_default()
        mon = display.get_primary_monitor() or display.get_monitor(0)
        self.geo = mon.get_geometry()
        self.win = Gtk.Window(type=Gtk.WindowType.POPUP)
        w = self.win
        w.set_title(TITLE)
        w.set_wmclass("freefall-overlay", "Freefall-overlay")
        w.set_decorated(False)
        w.set_keep_above(True)
        w.set_accept_focus(False)
        w.set_skip_taskbar_hint(True)
        w.set_skip_pager_hint(True)
        screen = w.get_screen()
        visual = screen.get_rgba_visual()
        self.composited = visual is not None and screen.is_composited()
        if self.composited:
            w.set_visual(visual)
        w.set_app_paintable(True)
        w.connect("draw", self.on_draw)
        w.move(self.geo.x, self.geo.y)
        w.resize(self.geo.width, self.geo.height)
        w.show_all()
        # No click and no pointer ever lands on it.
        w.input_shape_combine_region(cairo.Region())
        if not self.composited:
            # Without a compositor only the marks' own rectangles exist.
            region = cairo.Region()
            for x, y, bw, bh in self.extents():
                region.union(cairo.RectangleInt(int(x), int(y), int(bw), int(bh)))
            w.shape_combine_region(region)
        self.t0 = time.monotonic()
        GLib.timeout_add(33, self.tick)

    def to_screen(self, x: float, y: float) -> tuple[float, float]:
        return x * self.geo.width / self.fw, y * self.geo.height / self.fh

    def extents(self) -> list[tuple[float, float, float, float]]:
        out = []
        for m in self.marks:
            if isinstance(m.get("box"), list) and len(m["box"]) == 4:
                x, y = self.to_screen(m["box"][0], m["box"][1])
                bw, bh = self.to_screen(m["box"][2], m["box"][3])
                out.append((x - 6, y - 40, max(bw, 260) + 12, bh + 46))
            elif "x" in m and "y" in m:
                x, y = self.to_screen(float(m["x"]), float(m["y"]))
                out.append((x - 40, y - 40, 360, 80))
        return out

    def tick(self) -> bool:
        if time.monotonic() - self.t0 >= self.seconds:
            Gtk.main_quit()
            return False
        self.win.queue_draw()
        return True

    def label(self, cr, text: str, x: float, y: float, alpha: float) -> None:
        """A dark pill with the text, kept inside the screen."""
        layout = PangoCairo.create_layout(cr)
        font = Pango.FontDescription(Capsule.FONT)
        font.set_absolute_size(14 * Pango.SCALE)
        font.set_weight(Pango.Weight.SEMIBOLD)
        layout.set_font_description(font)
        layout.set_text(" ".join(str(text).split())[:80], -1)
        tw, th = layout.get_pixel_size()
        w, h = tw + 24, th + 12
        x = max(6.0, min(x, self.geo.width - w - 6))
        y = max(6.0, min(y, self.geo.height - h - 6))
        rounded(cr, x, y, w, h, h / 2)
        cr.set_source_rgba(0.085, 0.080, 0.075, 0.94 * alpha)
        cr.fill_preserve()
        cr.set_line_width(1.5)
        cr.set_source_rgba(*self.COLOR, 0.9 * alpha)
        cr.stroke()
        cr.move_to(x + 12, y + 6)
        cr.set_source_rgba(0.965, 0.945, 0.918, alpha)
        PangoCairo.show_layout(cr, layout)

    def on_draw(self, _w, cr) -> bool:
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        t = time.monotonic() - self.t0
        alpha = max(0.0, min(1.0, t / 0.25, (self.seconds - t) / 0.4))
        pulse = 0.5 + 0.5 * math.sin(t * 4.0)
        for m in self.marks:
            text = m.get("text")
            if isinstance(m.get("box"), list) and len(m["box"]) == 4:
                x, y = self.to_screen(m["box"][0], m["box"][1])
                bw, bh = self.to_screen(m["box"][2], m["box"][3])
                grow = 3 + 2 * pulse
                cr.new_path()
                rounded(cr, x - grow, y - grow, bw + 2 * grow, bh + 2 * grow, 8)
                cr.set_source_rgba(*self.COLOR, 0.10 * alpha)
                cr.fill_preserve()
                cr.set_line_width(3)
                cr.set_source_rgba(*self.COLOR, 0.95 * alpha)
                cr.stroke()
                if text:
                    self.label(cr, text, x, y - 38 if y > 46 else y + bh + 10, alpha)
            elif "x" in m and "y" in m:
                x, y = self.to_screen(float(m["x"]), float(m["y"]))
                for radius, strength in ((22 + 10 * pulse, 0.35), (16, 0.95)):
                    cr.new_path()  # no line from whatever was drawn before
                    cr.arc(x, y, radius, 0, 2 * math.pi)
                    cr.set_line_width(3)
                    cr.set_source_rgba(*self.COLOR, strength * alpha)
                    cr.stroke()
                cr.new_path()
                cr.arc(x, y, 3.5, 0, 2 * math.pi)
                cr.set_source_rgba(*self.COLOR, alpha)
                cr.fill()
                if text:
                    self.label(cr, text, x + 30, y - 14, alpha)
        return True


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("bar", "ask", "demo", "marks"):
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
    if argv[0] == "marks":
        try:
            spec = json.loads(sys.stdin.read())
        except ValueError:
            return 2
        if not isinstance(spec, dict) or not spec.get("marks"):
            return 2
        Marks(spec)
        Gtk.main()
        return 0
    Bar(demo=argv[0] == "demo")
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
