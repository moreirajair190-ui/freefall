"""Installed apps and open windows on Linux, for freefall_apps and
freefall_target.

Installed apps come from the desktop entries (`*.desktop`) the menu shows:
the XDG data dirs, the user's own, Flatpak's and Snap's exports. An app is
opened only by the id of one of those entries, through `gio launch` (else
`gtk-launch`): never a path, a command line or anything Claude wrote. Open
windows come from the client (`freefall-linux --list-windows`).

Everything that runs a program goes through `runner`, so tests replay
recorded output on any OS.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable

from .apps_win import MAX_MATCHES, Runner, fold, parse_windows, run_quiet

CACHE_S = 300.0

# Names people use (Windows habits included) for a kind of app: the
# desktop entry's Categories finds the one this computer has (Mint's xed
# for "bloco de notas", GNOME's Text Editor elsewhere).
_CATEGORY_ALIASES = {
    "TextEditor": {
        "notepad",
        "bloco de notas",
        "editor de texto",
        "editor de textos",
        "text editor",
        "editor",
    },
    "FileManager": {
        "explorer",
        "explorador",
        "explorador de arquivos",
        "file explorer",
        "gerenciador de arquivos",
        "arquivos",
        "files",
        "file manager",
        "pastas",
    },
    "TerminalEmulator": {"terminal", "cmd", "prompt de comando", "powershell", "console"},
    "WebBrowser": {"navegador", "browser", "internet"},
    "Calculator": {"calculadora", "calculator", "calc"},
}
# Words that name a browser: the entry with that word in its name or program.
_BROWSERS = {"chrome", "google chrome", "chromium", "firefox", "edge", "microsoft edge", "brave", "opera"}


def category_alias(query: str) -> str | None:
    q = fold(query)
    for category, names in _CATEGORY_ALIASES.items():
        if q in names:
            return category
    return None


@dataclass(frozen=True)
class App:
    name: str
    # The desktop file id ("org.x.editor.desktop"): what open() accepts.
    app_id: str
    # The program, from Exec ("xed", "google-chrome-stable"), lowercase.
    exe: str | None = None
    wm_class: str | None = None
    generic: str = ""
    keywords: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    path: str = field(default="", compare=False)


def _locale_keys(lang: str | None) -> list[str]:
    """pt_BR.UTF-8 -> ["pt_BR", "pt"]: the localized keys to try, best first."""
    if not lang:
        return []
    base = lang.split(".", 1)[0].split("@", 1)[0]
    keys = [base]
    if "_" in base:
        keys.append(base.split("_", 1)[0])
    return keys


def parse_desktop_entry(text: str, lang: str | None = None, desktop: str | None = None) -> dict | None:
    """The [Desktop Entry] group of a .desktop file, with localized values
    picked for `lang`. None when the menu would not show it."""
    group: dict[str, str] = {}
    in_entry = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            in_entry = line == "[Desktop Entry]"
            continue
        if in_entry and "=" in line:
            k, v = line.split("=", 1)
            group.setdefault(k.strip(), v.strip())
    if group.get("Type", "Application") != "Application":
        return None
    if group.get("NoDisplay", "").lower() == "true" or group.get("Hidden", "").lower() == "true":
        return None
    current = {d.lower() for d in (desktop or "").split(":") if d}
    only = {d.lower() for d in group.get("OnlyShowIn", "").split(";") if d}
    never = {d.lower() for d in group.get("NotShowIn", "").split(";") if d}
    if only and current and not (only & current):
        return None
    if never & current:
        return None

    def localized(key: str) -> str:
        for loc in _locale_keys(lang):
            if f"{key}[{loc}]" in group:
                return group[f"{key}[{loc}]"]
        return group.get(key, "")

    name = localized("Name")
    exec_line = group.get("Exec", "")
    if not name or not exec_line:
        return None
    return dict(
        name=name,
        exe=exec_program(exec_line),
        generic=localized("GenericName"),
        keywords=tuple(k for k in localized("Keywords").split(";") if k),
        categories=tuple(c for c in group.get("Categories", "").split(";") if c),
        wm_class=group.get("StartupWMClass") or None,
    )


def exec_program(exec_line: str) -> str | None:
    """The program an Exec line runs, by file name: "env A=1 /usr/bin/xed %U"
    -> "xed"; "flatpak run org.gimp.GIMP" -> "org.gimp.gimp"."""
    words = [w.strip('"') for w in exec_line.split()]
    while words and (words[0] == "env" or "=" in words[0]):
        words.pop(0)
    if not words:
        return None
    prog = os.path.basename(words[0]).lower()
    if prog == "flatpak":
        ids = [w for w in words[1:] if not w.startswith("-") and w != "run" and "." in w]
        return ids[0].lower() if ids else prog
    return prog or None


def application_dirs(env: dict | None = None) -> list[str]:
    """Where desktop entries live, highest priority first (XDG)."""
    env = os.environ if env is None else env
    home = env.get("HOME") or os.path.expanduser("~")
    data_home = env.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share")
    data_dirs = (env.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    extra = [
        os.path.join(data_home, "flatpak", "exports", "share"),
        "/var/lib/flatpak/exports/share",
        "/var/lib/snapd/desktop",
    ]
    out = []
    for d in [data_home, *data_dirs, *extra]:
        if d:
            p = os.path.join(d, "applications")
            if p not in out:
                out.append(p)
    return out


def scan(dirs: Iterable[str], lang: str | None, desktop: str | None) -> list[App]:
    """Every desktop entry the menu shows; a user's entry hides a system one
    with the same id."""
    apps: list[App] = []
    seen: set[str] = set()
    for base in dirs:
        if not os.path.isdir(base):
            continue
        for root, _dirs, files in os.walk(base):
            for f in sorted(files):
                if not f.endswith(".desktop"):
                    continue
                path = os.path.join(root, f)
                app_id = os.path.relpath(path, base).replace(os.sep, "-")
                if app_id in seen:
                    continue
                seen.add(app_id)
                try:
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        entry = parse_desktop_entry(fh.read(), lang, desktop)
                except OSError:
                    continue
                if entry is None:
                    continue
                apps.append(App(app_id=app_id, path=path, **entry))
    return apps


def match(apps: list[App], query: str, limit: int = MAX_MATCHES) -> list[App]:
    """Apps whose name fits `query`, best first: the same name or program,
    a name that starts with it, a word that starts with it, then its generic
    name, keywords or any part of the name. Names for a kind of app
    ("bloco de notas", "explorador") find the apps of that kind."""
    q = fold(query)
    if not q:
        return []
    category = category_alias(query)
    if category:
        kind = [a for a in apps if category in a.categories]
        if kind:
            return kind[:limit]
    ranked = []
    for i, app in enumerate(apps):
        name = fold(app.name)
        words = name.replace("-", " ").split()
        exe = app.exe or ""
        if name == q or exe == q or (q in _BROWSERS and q.split()[-1] in exe):
            rank = 0
        elif name.startswith(q):
            rank = 1
        elif any(w.startswith(q) for w in words):
            rank = 2
        elif q in name or (exe and q in exe):
            rank = 3
        elif q in fold(app.generic) or any(q in fold(k) for k in app.keywords):
            rank = 4
        else:
            continue
        ranked.append((rank, len(name), i, app))
    ranked.sort(key=lambda r: r[:3])
    return [r[3] for r in ranked[:limit]]


def window_fits(app: App, window: dict) -> bool:
    """Whether an open window belongs to `app` (program, WM class or the
    name in its title)."""
    exe = fold(window.get("exe") or "")
    cls = fold(window.get("class") or "")
    names = {n for n in (app.exe, fold(app.wm_class or "")) if n}
    if exe in names or (cls and cls in names):
        return True
    # google-chrome-stable starts /opt/google/chrome/chrome.
    if app.exe and exe and (exe in app.exe or app.exe in exe):
        return True
    return bool(cls) and fold(app.name).replace(" ", "-") == cls


class Apps:
    """The Linux side of freefall_apps / freefall_target (same interface as
    apps_win.Apps)."""

    platform = "linux"

    def __init__(
        self,
        client: str | None,
        runner: Runner = run_quiet,
        clock: Callable[[], float] = time.monotonic,
        dirs: list[str] | None = None,
        lang: str | None = None,
        desktop: str | None = None,
        launcher: Callable[[list[str]], None] | None = None,
    ):
        self.client = client
        self.runner = runner
        self.clock = clock
        self.dirs = dirs
        self.lang = lang if lang is not None else (os.environ.get("LC_MESSAGES") or os.environ.get("LANG"))
        self.desktop = desktop if desktop is not None else os.environ.get("XDG_CURRENT_DESKTOP")
        self.launcher = launcher or _detach
        self._cache: tuple[float, list[App]] | None = None

    @property
    def supported(self) -> bool:
        return True

    on_windows = False

    def alias(self, query: str) -> str:
        return fold(query)

    def installed(self, refresh: bool = False) -> list[App]:
        now = self.clock()
        if not refresh and self._cache and now - self._cache[0] < CACHE_S:
            return self._cache[1]
        apps = scan(self.dirs if self.dirs is not None else application_dirs(), self.lang, self.desktop)
        self._cache = (now, apps)
        return apps

    def find(self, query: str) -> list[App]:
        return match(self.installed(), query)

    def fits(self, app: App, window: dict) -> bool:
        return window_fits(app, window)

    def windows(self) -> list[dict]:
        if not self.client:
            return []
        return parse_windows(self.runner([self.client, "--list-windows"], 10.0))

    def open(self, app_id: str) -> None:
        """Open an installed app by its desktop file id. Only an id from the
        scanned entries is accepted: never a path or a command line."""
        by_id = {a.app_id: a for a in self.installed()}
        if app_id not in by_id:
            by_id = {a.app_id: a for a in self.installed(refresh=True)}
        app = by_id.get(app_id)
        if app is None:
            raise ValueError("unknown app: use a name from freefall_apps")
        self.launcher(launch_argv(app))


def launch_argv(app: App, which: Callable[[str], str | None] = shutil.which) -> list[str]:
    """How to start a desktop entry: `gio launch FILE` (GLib 2.67+), else
    `gtk-launch ID`."""
    if which("gio"):
        return ["gio", "launch", app.path]
    if which("gtk-launch"):
        return ["gtk-launch", app.app_id.removesuffix(".desktop")]
    raise RuntimeError("cannot open apps: neither gio nor gtk-launch is installed")


def _detach(argv: list[str]) -> None:
    """Start the app on its own: its own session, nothing inherited from the
    MCP stream."""
    subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
