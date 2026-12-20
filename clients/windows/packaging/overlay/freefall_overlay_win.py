"""Freefall para Claude: the floating capsule on Windows.

The same capsule as on Linux (clients/linux/packaging/overlay): a dot, one
line saying what Claude is doing, the mode in a quieter tone and a round
stop button. Its width follows the text, text changes cross-fade, a band of
light crosses it while Claude works, and with nothing new to say it shrinks
to the dot and then fades out. The user drags it anywhere and the place is
remembered; a double click sends it back to the bottom center.

Runs on the extension's own Python: the picture is drawn with Pillow and
shown in a layered window through ctypes (no other dependency). The window
never takes the keyboard focus, lets clicks through around the capsule and,
where Windows allows it, stays out of screen captures, so Claude does not
see it in its own screenshots.

    freefall_overlay_win.py bar
        Reads one JSON object per line on stdin:
          {"state": "working"|"idle"|"confirm"|"stopped"|"off",
           "mode": "dry-run"|"background"|"drive", "app": "notepad",
           "text": "Digitando no Bloco de Notas"}
        Writes "stop" on stdout when the user presses the stop button.

    freefall_overlay_win.py demo        the capsule cycling through its states
    freefall_overlay_win.py selfcheck   a few frames on screen, then "ok"
    freefall_overlay_win.py render OUT.png   the states drawn to a picture (any OS)
"""

from __future__ import annotations

import json
import math
import os
import queue
import sys
import threading
import time

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

IDLE_SHRINK_S = 3.5
IDLE_HIDE_S = 14.0
TITLE = "Freefall para Claude"
MODE_NAMES = {"dry-run": "Teste", "background": "Segundo plano", "drive": "Mouse real"}
MODE_TINT = {"drive": (245, 163, 97), "background": (232, 196, 107), "dry-run": (168, 217, 219)}
# Dot colors per state: (inner, outer).
COLORS = {
    "working": ((217, 120, 87), (250, 184, 115)),
    "idle": ((92, 158, 133), (148, 209, 179)),
    "confirm": ((242, 179, 51), (255, 219, 115)),
    "stopped": ((204, 69, 69), (242, 122, 107)),
}
BODY = (22, 20, 19)
TEXT = (246, 241, 234)
STOP_HOT = (219, 92, 66)

HEIGHT = 40.0
MIN_WIDTH = 150.0
MAX_WIDTH = 440.0
WIN_W = int(MAX_WIDTH) + 28
WIN_H = int(HEIGHT) + 30
# Shapes are drawn this many times larger and scaled down: smooth edges.
SMOOTH = 3


def ease(current: float, target: float, dt: float, speed: float = 14.0) -> float:
    if abs(target - current) < 0.002:
        return target
    return current + (target - current) * (1.0 - math.exp(-dt * speed))


def mix(a, b, k: float):
    return tuple(x + (y - x) * k for x, y in zip(a, b))


def font(size: float, bold: bool):
    """Segoe UI (every Windows has it); elsewhere whatever Pillow finds."""
    px = max(6, round(size))
    key = (px, bold)
    if key not in _FONTS:
        windir = os.environ.get("WINDIR", r"C:\Windows")
        names = ["seguisb.ttf", "segoeuib.ttf"] if bold else ["segoeui.ttf"]
        names = [os.path.join(windir, "Fonts", n) for n in names]
        names += ["DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf", "arial.ttf"]
        for name in names:
            try:
                _FONTS[key] = ImageFont.truetype(name, px)
                break
            except OSError:
                continue
        else:
            _FONTS[key] = ImageFont.load_default()
    return _FONTS[key]


_FONTS: dict = {}


def fit(text: str, face, room: float) -> str:
    """`text`, cut with "…" when it is wider than `room`."""
    if face.getlength(text) <= room:
        return text
    while text and face.getlength(text + "…") > room:
        text = text[:-1]
    return text.rstrip() + "…"


class Capsule:
    """The capsule's state, motion and picture (no window: drawn anywhere)."""

    def __init__(self):
        self.state = "idle"
        self.mode = "dry-run"
        self.text = "Pronto"
        self.old_text = ""
        self.text_k = 1.0
        self.width = HEIGHT
        self.open_k = 0.0
        self.show_k = 0.0
        self.stop_k = 0.0
        self.stop_show = 1.0
        self.pressed = False
        self.inner, self.outer = COLORS["idle"]
        self.t = 0.0
        self.visible = False
        self.hover = False
        self.hover_stop = False
        self.last_activity = 0.0
        # Shapes that only change with the capsule's width and place.
        self.kept: dict = {}
        self.kept_for = None

    # --- what it shows -----------------------------------------------------

    def set(self, state: str, mode: str, text: str) -> None:
        if not self.visible:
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

    # --- layout (logical pixels) -------------------------------------------

    def main_room(self) -> float:
        return MAX_WIDTH - 40 - 12 - font(11.5, False).getlength(self.secondary()) - 10 - 34

    def open_width(self) -> float:
        main = font(13, True).getlength(fit(self.text, font(13, True), self.main_room()))
        mode = font(11.5, False).getlength(self.secondary())
        stop = 34 if self.state != "stopped" else 8
        return max(MIN_WIDTH, min(MAX_WIDTH, 40 + main + 12 + mode + 10 + stop))

    def origin(self) -> tuple[float, float]:
        """The capsule's top-left corner inside the window: centered."""
        return (WIN_W - self.width) / 2, (WIN_H - HEIGHT) / 2 - 2

    def stop_center(self) -> tuple[float, float]:
        x, y = self.origin()
        return x + self.width - HEIGHT / 2, y + HEIGHT / 2

    def over_stop(self, px: float, py: float) -> bool:
        if self.state == "stopped" or self.open_k < 0.6:
            return False
        cx, cy = self.stop_center()
        return math.hypot(px - cx, py - cy) <= 15

    def inside(self, px: float, py: float) -> bool:
        x, y = self.origin()
        return x <= px <= x + self.width and y <= py <= y + HEIGHT

    # --- motion ------------------------------------------------------------

    def step(self, dt: float) -> None:
        self.t += dt
        full = max(self.open_width(), HEIGHT + 1)
        self.width = ease(self.width, full if self.wants_open() else HEIGHT, dt, 13.0)
        self.open_k = max(0.0, min(1.0, (self.width - HEIGHT) / (full - HEIGHT)))
        self.show_k = ease(self.show_k, 1.0 if self.wants_shown() else 0.0, dt, 9.0)
        self.text_k = ease(self.text_k, 1.0, dt, 11.0)
        self.stop_k = ease(self.stop_k, 1.0 if self.hover_stop else 0.0, dt, 18.0)
        self.stop_show = ease(self.stop_show, 0.0 if self.state == "stopped" else 1.0, dt, 12.0)
        inner, outer = COLORS.get(self.state, COLORS["idle"])
        k = 1.0 - math.exp(-dt * 8.0)
        self.inner, self.outer = mix(self.inner, inner, k), mix(self.outer, outer, k)

    # --- drawing -----------------------------------------------------------

    def render(self, scale: float = 1.0) -> Image.Image:
        """The whole window as an RGBA picture, `scale` device pixels per
        logical pixel. Transparent wherever the capsule is not."""
        w, h = round(WIN_W * scale), round(WIN_H * scale)
        out = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        a = self.show_k
        if a <= 0.01:
            return out
        big = scale * SMOOTH
        ox, oy = self.origin()
        oy += (1.0 - a) * 8.0  # rises into place as it appears
        cw, ch = self.width, HEIGHT

        def mask(draw_on) -> Image.Image:
            """A shape drawn large on black, scaled down: its coverage."""
            m = Image.new("L", (w * SMOOTH, h * SMOOTH), 0)
            draw_on(ImageDraw.Draw(m))
            return m.reduce(SMOOTH)

        # While the capsule keeps its width and place (most frames), its
        # body, shadow, edge, dot and button are the same pictures.
        shape = (round(cw * 4), round(ox * 4), round(oy * 4), scale)
        if shape != self.kept_for:
            self.kept, self.kept_for = {}, shape

        def keep(name: str, make) -> Image.Image:
            if name not in self.kept:
                self.kept[name] = make()
            return self.kept[name]

        def paint(color, coverage: Image.Image, alpha: float) -> None:
            if alpha <= 0.003:
                return
            layer = Image.new("RGBA", (w, h), tuple(round(c) for c in color) + (0,))
            layer.putalpha(coverage.point(lambda v: round(v * alpha)))
            out.alpha_composite(layer)

        def box(x, y, bw, bh):
            return [x * big, y * big, (x + bw) * big, (y + bh) * big]

        body = keep(
            "body", lambda: mask(lambda d: d.rounded_rectangle(box(ox, oy, cw, ch), radius=ch / 2 * big, fill=255))
        )
        # A soft shadow under it.
        shadow = keep(
            "shadow",
            lambda: ImageChops.offset(body, 0, round(3 * scale)).filter(ImageFilter.GaussianBlur(5 * scale)),
        )
        paint((0, 0, 0), shadow, 0.30 * a)
        paint(BODY, body, 0.95 * a)

        # A faint light on the upper half.
        def make_sheen() -> Image.Image:
            light = Image.linear_gradient("L").rotate(180).resize((w, max(1, round(ch * 0.55 * scale))))
            sheen = Image.new("L", (w, h), 0)
            sheen.paste(light, (0, round(oy * scale)))
            return ImageChops.multiply(sheen, body)

        paint((255, 255, 255), keep("sheen", make_sheen), 0.055 * a)
        # A band of light that crosses the capsule while Claude works.
        if self.state in ("working", "confirm") and self.open_k > 0.2:
            span = cw + 160
            pos = ox - 80 + (self.t * 150) % span
            half = max(2, round(70 * scale))
            ramp = Image.linear_gradient("L").rotate(90, expand=True).resize((half, h))
            band = Image.new("L", (w, h), 0)
            band.paste(ramp, (round(pos * scale) - half, 0))
            band.paste(ramp.transpose(Image.FLIP_LEFT_RIGHT), (round(pos * scale), 0))
            paint(self.outer, ImageChops.multiply(band, body), 0.10 * a * self.open_k)
        edge = keep(
            "edge",
            lambda: mask(
                lambda d: d.rounded_rectangle(
                    box(ox + 0.5, oy + 0.5, cw - 1, ch - 1), radius=ch / 2 * big, outline=255, width=max(1, round(big))
                )
            ),
        )
        paint((255, 255, 255), edge, 0.10 * a)

        # The dot: a breathing glow, a core and, while working, a turning arc.
        cx, cy, size = ox + ch / 2, oy + ch / 2, 28.0
        speed = {"working": 2.6, "confirm": 4.0, "stopped": 0.0}.get(self.state, 1.0)
        pulse = 0.5 + 0.5 * math.sin(self.t * speed) if speed else 1.0

        def circle(r):
            return lambda d: d.ellipse(box(cx - r, cy - r, 2 * r, 2 * r), fill=255)

        # The glow breathes by its strength, so its picture can be kept.
        glow = keep("glow", lambda: mask(circle(size * 0.42)).filter(ImageFilter.GaussianBlur(2.2 * scale)))
        paint(self.outer, glow, 0.55 * (0.45 + 0.55 * pulse) * a)
        paint(self.inner, keep("core", lambda: mask(circle(size * 0.22))), a)
        if self.state in ("working", "confirm"):
            start = math.degrees((self.t * (3.2 if self.state == "working" else 1.6)) % (2 * math.pi))
            r = size * 0.40
            side = math.ceil((2 * r + 4) * scale)
            small = Image.new("L", (side * SMOOTH, side * SMOOTH), 0)
            pad = 2 * big
            ImageDraw.Draw(small).arc(
                [pad, pad, pad + 2 * r * big, pad + 2 * r * big], start, start + 162, fill=255, width=round(2 * big)
            )
            ring = Image.new("L", (w, h), 0)
            ring.paste(small.reduce(SMOOTH), (round((cx - r - 2) * scale), round((cy - r - 2) * scale)))
            paint(self.outer, ring, 0.95 * a)

        k = self.open_k
        if k > 0.02:
            # The text: the new line rises in while the old one fades out.
            text_x = ox + 40
            stop_room = 34 * self.stop_show + 8 * (1 - self.stop_show)
            room = max(0.0, cw - 40 - stop_room)
            words = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            d = ImageDraw.Draw(words)
            main_face, mode_face = font(13 * scale, True), font(11.5 * scale, False)
            mid = (oy + ch / 2) * scale
            main_w = 0.0
            for text, alpha, dy in (
                (self.old_text, 1 - self.text_k, -7 * self.text_k),
                (self.text, self.text_k, 7 * (1 - self.text_k)),
            ):
                if not text or alpha <= 0.01:
                    continue
                shown = fit(text, font(13, True), self.main_room())
                if text is self.text:
                    main_w = font(13, True).getlength(shown)
                d.text(
                    (text_x * scale, mid + dy * scale), shown, font=main_face, anchor="lm",
                    fill=TEXT + (round(255 * alpha * a * k),),
                )  # fmt: skip
            tint = MODE_TINT.get(self.mode, MODE_TINT["dry-run"])
            d.text(
                ((text_x + main_w + 12) * scale, mid + 0.5 * scale), self.secondary(), font=mode_face, anchor="lm",
                fill=tint + (round(255 * 0.80 * a * k * self.text_k),),
            )  # fmt: skip
            # Only inside the capsule, and never under the stop button.
            clip = Image.new("L", (w, h), 0)
            ImageDraw.Draw(clip).rectangle([text_x * scale, 0, (text_x + room) * scale, h], fill=255)
            words.putalpha(ImageChops.multiply(words.getchannel("A"), ImageChops.multiply(clip, body)))
            out.alpha_composite(words)

            # The stop button: a round one with a small square.
            s = self.stop_show * k * a
            if s > 0.02:
                sx, sy = self.stop_center()
                sy += (1.0 - a) * 8.0
                r = 12.5 + (1.0 if self.stop_k > 0.5 else 0.0) - (1.5 if self.pressed else 0.0)
                paint(
                    mix((255, 255, 255), STOP_HOT, self.stop_k),
                    keep(f"stop{r}", lambda: mask(lambda d: d.ellipse(box(sx - r, sy - r, 2 * r, 2 * r), fill=255))),
                    (0.10 + 0.90 * self.stop_k) * s,
                )
                q = 4.2
                square = keep(
                    "square",
                    lambda: mask(
                        lambda d: d.rounded_rectangle(box(sx - q, sy - q, 2 * q, 2 * q), radius=1.6 * big, fill=255)
                    ),
                )
                paint((255, 255, 255), square, (0.78 + 0.22 * self.stop_k) * s)
        return out


def state_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "FreefallClaude")


POSITION_FILE = "bar-position.json"


# --- the window (Windows only) ----------------------------------------------


class Window:
    """A layered, always-on-top window that never takes the focus. Each
    frame is the capsule's picture with its own transparency, so clicks
    around the capsule go to whatever is underneath."""

    def __init__(self, capsule: Capsule, on_stop):
        import ctypes
        from ctypes import wintypes

        self.c = capsule
        self.on_stop = on_stop
        self.ct = ctypes
        self.wt = wintypes
        self.user32 = u = ctypes.WinDLL("user32", use_last_error=True)
        self.gdi32 = g = ctypes.WinDLL("gdi32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        try:  # sharp on screens scaled to 125 %, 150 %...
            u.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except (AttributeError, OSError):
            pass
        try:
            self.scale = max(1.0, u.GetDpiForSystem() / 96.0)
        except (AttributeError, OSError):
            self.scale = 1.0
        self.w, self.h = round(WIN_W * self.scale), round(WIN_H * self.scale)

        LRESULT = ctypes.c_ssize_t
        self.WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        u.DefWindowProcW.restype = LRESULT
        u.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u.CreateWindowExW.restype = wintypes.HWND
        u.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]  # fmt: skip
        u.LoadCursorW.restype = wintypes.HANDLE
        u.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        u.SetCursor.argtypes = [wintypes.HANDLE]
        u.GetDC.restype = wintypes.HDC
        u.GetDC.argtypes = [wintypes.HWND]
        u.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        u.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT,
        ]  # fmt: skip
        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u.SetCapture.argtypes = [wintypes.HWND]
        u.DestroyWindow.argtypes = [wintypes.HWND]
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.MonitorFromPoint.restype = wintypes.HANDLE
        u.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
        u.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        g.CreateCompatibleDC.restype = wintypes.HDC
        g.CreateCompatibleDC.argtypes = [wintypes.HDC]
        g.CreateDIBSection.restype = wintypes.HANDLE
        g.CreateDIBSection.argtypes = [
            wintypes.HDC, ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE,
            wintypes.DWORD,
        ]  # fmt: skip
        g.SelectObject.restype = wintypes.HANDLE
        g.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
        g.DeleteObject.argtypes = [wintypes.HANDLE]
        g.DeleteDC.argtypes = [wintypes.HDC]
        self.kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
        self.kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", self.WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HANDLE), ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HANDLE),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR), ("hIconSm", wintypes.HANDLE),
            ]  # fmt: skip

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD),
            ]  # fmt: skip

        class BLENDFUNCTION(ctypes.Structure):
            _fields_ = [
                ("BlendOp", ctypes.c_byte), ("BlendFlags", ctypes.c_byte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_byte),
            ]  # fmt: skip

        self.BLENDFUNCTION = BLENDFUNCTION
        u.UpdateLayeredWindow.argtypes = [
            wintypes.HWND, wintypes.HDC, ctypes.POINTER(wintypes.POINT), ctypes.POINTER(wintypes.SIZE), wintypes.HDC,
            ctypes.POINTER(wintypes.POINT), wintypes.DWORD, ctypes.POINTER(BLENDFUNCTION), wintypes.DWORD,
        ]  # fmt: skip

        self.proc = self.WNDPROC(self.wndproc)  # kept: Windows calls it for the window's life
        hinst = self.kernel32.GetModuleHandleW(None)
        cls = WNDCLASSEXW()
        cls.cbSize = ctypes.sizeof(WNDCLASSEXW)
        cls.lpfnWndProc = self.proc
        cls.hInstance = hinst
        cls.lpszClassName = "FreefallClaudeCapsule"
        if not u.RegisterClassExW(ctypes.byref(cls)):
            raise OSError(f"RegisterClassExW failed: {ctypes.get_last_error()}")
        # Layered, on top, out of the taskbar and Alt+Tab, never activated.
        ex = 0x00080000 | 0x00000008 | 0x00000080 | 0x08000000
        self.x, self.y = self.load_position() or self.default_position()
        self.hwnd = u.CreateWindowExW(
            ex, cls.lpszClassName, TITLE, 0x80000000, self.x, self.y, self.w, self.h, None, None, hinst, None
        )
        if not self.hwnd:
            raise OSError(f"CreateWindowExW failed: {ctypes.get_last_error()}")
        # Out of screen captures (Windows 10 2004 and later): Claude's own
        # screenshots then never show the capsule. Older Windows: no matter.
        self.hidden_from_capture = bool(u.SetWindowDisplayAffinity(self.hwnd, 0x11))

        # One 32-bit bitmap for the window's life; each frame is copied in.
        header = BITMAPINFOHEADER()
        header.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        header.biWidth, header.biHeight = self.w, -self.h  # top-down
        header.biPlanes, header.biBitCount = 1, 32
        self.bits = ctypes.c_void_p()
        screen = u.GetDC(None)
        self.dc = g.CreateCompatibleDC(screen)
        self.bitmap = g.CreateDIBSection(screen, ctypes.byref(header), 0, ctypes.byref(self.bits), None, 0)
        u.ReleaseDC(None, screen)
        if not self.dc or not self.bitmap or not self.bits:
            raise OSError("cannot create the capsule's bitmap")
        g.SelectObject(self.dc, self.bitmap)

        self.shown = False
        self.drag = None  # (cursor x, cursor y, window x, window y) when dragging
        self.moved = False
        self.press_on_stop = False
        self.last_down = 0.0
        self.tracking = False
        self.frames = 0
        self.failed = 0

    # --- where it sits -----------------------------------------------------

    def default_position(self) -> tuple[int, int]:
        """Bottom center of the main screen's work area."""
        rect = self.wt.RECT()
        if not self.user32.SystemParametersInfoW(0x0030, 0, self.ct.byref(rect), 0):
            rect.left, rect.top, rect.right, rect.bottom = 0, 0, 1280, 720
        return (
            rect.left + (rect.right - rect.left - self.w) // 2,
            rect.bottom - self.h - round(18 * self.scale),
        )

    def load_position(self) -> tuple[int, int] | None:
        """Where the user left the capsule, if that place is still on a screen."""
        try:
            with open(os.path.join(state_dir(), POSITION_FILE), encoding="utf-8") as f:
                saved = json.load(f)
            x, y = int(saved["x"]), int(saved["y"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        center = self.wt.POINT(x + self.w // 2, y + self.h // 2)
        return (x, y) if self.user32.MonitorFromPoint(center, 0) else None

    def save_position(self) -> None:
        try:
            os.makedirs(state_dir(), exist_ok=True)
            with open(os.path.join(state_dir(), POSITION_FILE), "w", encoding="utf-8") as f:
                json.dump(dict(x=self.x, y=self.y), f)
        except OSError:
            pass

    def move(self, x: int, y: int) -> None:
        self.x, self.y = x, y
        self.user32.SetWindowPos(self.hwnd, None, x, y, 0, 0, 0x0001 | 0x0004 | 0x0010)  # no size, z or activation

    # --- the pointer -------------------------------------------------------

    def cursor(self) -> tuple[int, int]:
        p = self.wt.POINT()
        self.user32.GetCursorPos(self.ct.byref(p))
        return p.x, p.y

    def wndproc(self, hwnd, msg, wparam, lparam):
        c = self.c
        if msg in (0x0200, 0x0201, 0x0202):  # mouse move, left down, left up
            px = self.ct.c_short(lparam & 0xFFFF).value / self.scale
            py = self.ct.c_short((lparam >> 16) & 0xFFFF).value / self.scale
            if msg == 0x0200:
                if self.drag:
                    cx, cy = self.cursor()
                    x, y = self.drag[2] + cx - self.drag[0], self.drag[3] + cy - self.drag[1]
                    if (x, y) != (self.x, self.y):
                        self.moved = True
                        self.move(x, y)
                else:
                    c.hover, c.hover_stop = c.inside(px, py), c.over_stop(px, py)
                    if not self.tracking:
                        self.track_leave()
            elif msg == 0x0201 and c.inside(px, py):
                if c.over_stop(px, py):
                    self.press_on_stop = c.pressed = True
                else:
                    now = time.monotonic()
                    if now - self.last_down < 0.4 and not self.moved:
                        # Twice on the capsule: back to its usual place.
                        try:
                            os.remove(os.path.join(state_dir(), POSITION_FILE))
                        except OSError:
                            pass
                        self.move(*self.default_position())
                        self.last_down = 0.0
                    else:
                        self.last_down = now
                        self.moved = False
                        self.drag = (*self.cursor(), self.x, self.y)
                self.user32.SetCapture(hwnd)
            elif msg == 0x0202:
                self.user32.ReleaseCapture()
                if self.press_on_stop and c.over_stop(px, py):
                    self.on_stop()
                if self.drag and self.moved:
                    self.save_position()
                self.drag, self.press_on_stop, c.pressed = None, False, False
            return 0
        if msg == 0x02A3:  # the pointer left the window
            self.tracking = False
            if not self.drag:
                c.hover = c.hover_stop = False
            return 0
        if msg == 0x0020:  # which cursor
            name = 32649 if c.hover_stop else (32646 if c.hover else 32512)  # hand, move, arrow
            self.user32.SetCursor(self.user32.LoadCursorW(None, self.ct.c_void_p(name)))
            return 1
        if msg == 0x0021:  # a click must not activate the window
            return 3
        if msg == 0x0002:  # destroyed
            self.user32.PostQuitMessage(0)
            return 0
        return self.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def track_leave(self) -> None:
        class TRACKMOUSEEVENT(self.ct.Structure):
            _fields_ = [
                ("cbSize", self.wt.DWORD), ("dwFlags", self.wt.DWORD),
                ("hwndTrack", self.wt.HWND), ("dwHoverTime", self.wt.DWORD),
            ]  # fmt: skip

        t = TRACKMOUSEEVENT(self.ct.sizeof(TRACKMOUSEEVENT), 0x00000002, self.hwnd, 0)
        self.tracking = bool(self.user32.TrackMouseEvent(self.ct.byref(t)))

    # --- frames ------------------------------------------------------------

    def pump(self) -> bool:
        """Handle waiting window messages; False once the window is gone."""
        msg = self.wt.MSG()
        while self.user32.PeekMessageW(self.ct.byref(msg), None, 0, 0, 1):
            if msg.message == 0x0012:
                return False
            self.user32.TranslateMessage(self.ct.byref(msg))
            self.user32.DispatchMessageW(self.ct.byref(msg))
        return True

    def present(self) -> None:
        """Draw the capsule and hand the picture to Windows."""
        picture = self.c.render(self.scale)
        # Windows wants blue, green, red, alpha with the colors already
        # multiplied by the alpha.
        data = picture.convert("RGBa").tobytes("raw", "BGRa")
        self.ct.memmove(self.bits, data, len(data))
        size = self.wt.SIZE(self.w, self.h)
        zero = self.wt.POINT(0, 0)
        place = self.wt.POINT(self.x, self.y)
        blend = self.BLENDFUNCTION(0, 0, 255, 1)
        ok = self.user32.UpdateLayeredWindow(
            self.hwnd, None, self.ct.byref(place), self.ct.byref(size), self.dc, self.ct.byref(zero), 0,
            self.ct.byref(blend), 2,
        )  # fmt: skip
        self.frames += 1
        if not ok:
            self.failed += 1
        if not self.shown:
            self.user32.ShowWindow(self.hwnd, 4)  # shown without being activated
            self.user32.SetWindowPos(self.hwnd, self.ct.c_void_p(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
            self.shown = True

    def hide(self) -> None:
        if self.shown:
            self.user32.ShowWindow(self.hwnd, 0)
            self.shown = False

    def close(self) -> None:
        self.user32.DestroyWindow(self.hwnd)
        self.gdi32.DeleteObject(self.bitmap)
        self.gdi32.DeleteDC(self.dc)


def update(capsule: Capsule, msg: dict) -> None:
    state = msg.get("state", "working")
    if state == "off":
        capsule.visible = False
        return
    mode = msg.get("mode") or "dry-run"
    text = msg.get("text") or {"idle": "Pronto", "stopped": "Parado por você"}.get(state, "Trabalhando…")
    capsule.set(state, mode, " ".join(str(text).split()))


DEMO = [
    dict(state="working", mode="background", app="notepad", text="Abrindo o Bloco de Notas"),
    dict(state="working", mode="background", app="notepad", text="Digitando o resumo da Hipocrática"),
    dict(state="confirm", mode="drive", text="Esperando sua resposta"),
    dict(state="working", mode="drive", text="Clicando em Enviar"),
    dict(state="idle", mode="drive", text="Pronto"),
    dict(state="stopped", mode="dry-run", text="Parado por você"),
]


def run(kind: str) -> int:
    capsule = Capsule()
    lines: queue.Queue = queue.Queue()

    def on_stop() -> None:
        print("stop", flush=True)
        update(capsule, dict(state="stopped", mode="dry-run", text="Parado por você"))

    window = Window(capsule, on_stop)
    if kind == "bar":

        def read() -> None:
            for line in sys.stdin:
                lines.put(line)
            lines.put(None)  # the server closed the pipe: the bar goes too

        threading.Thread(target=read, daemon=True).start()
    steps = list(DEMO) if kind == "demo" else []
    next_step = 0.0
    if kind == "selfcheck":
        update(capsule, DEMO[0])
    started = last = time.monotonic()
    while window.pump():
        now = time.monotonic()
        dt, last = min(0.1, now - last), now
        try:
            while True:
                line = lines.get_nowait()
                if line is None:
                    window.close()
                    return 0
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    update(capsule, msg)
        except queue.Empty:
            pass
        if kind == "demo" and now >= next_step:
            if not steps:
                break
            update(capsule, steps.pop(0))
            next_step = now + 1.5
        capsule.step(dt)
        if capsule.show_k > 0.01 or capsule.wants_shown():
            window.present()
            time.sleep(max(0.0, 1 / 60 - (time.monotonic() - now)))
        else:
            window.hide()
            time.sleep(0.05)
        if kind == "selfcheck" and now - started > 1.5:
            break
    ok = window.frames > 0 and window.failed == 0
    if kind == "selfcheck":
        word = "ok" if ok else "failed"
        print(
            f"{word}: {window.frames} frames, {window.failed} refused, {window.w}x{window.h} at scale "
            f"{window.scale:g}, hidden from capture: {window.hidden_from_capture}",
            flush=True,
        )
    window.close()
    return 0 if ok or kind != "selfcheck" else 1


def render_states(path: str) -> int:
    """Every state drawn over a backdrop, to look at on any system."""
    rows = [
        ("working", "background", "Abrindo o Bloco de Notas", 0.9),
        ("working", "drive", "Clicando em Enviar", 1.4),
        ("confirm", "drive", "Esperando sua resposta", 1.0),
        ("idle", "background", "Pronto", 1.0),
        ("idle", "background", "Pronto", 5.0),
        ("stopped", "dry-run", "Parado por você", 1.0),
        ("working", "background", "Digitando “Teste do Freefall no Windows: ação, coração…”", 1.2),
    ]
    scale = 2.0
    w, h = round(WIN_W * scale), round(WIN_H * scale)
    sheet = Image.linear_gradient("L").rotate(90, expand=True).resize((w, h * len(rows))).convert("RGBA")
    for i, (state, mode, text, seconds) in enumerate(rows):
        c = Capsule()
        c.set(state, mode, text)
        for _ in range(int(seconds * 60)):
            c.step(1 / 60)
        sheet.alpha_composite(c.render(scale), (0, i * h))
    sheet.save(path)
    return 0


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "render":
        return render_states(argv[1])
    if len(argv) != 1 or argv[0] not in ("bar", "demo", "selfcheck"):
        print(__doc__, file=sys.stderr)
        return 2
    if sys.platform != "win32":
        print("freefall-overlay: this bar runs on Windows only", file=sys.stderr)
        return 2
    # The server writes UTF-8, whatever this computer's code page is.
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    try:
        return run(argv[0])
    except OSError as exc:
        print(f"freefall-overlay: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
