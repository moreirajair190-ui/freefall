"""Installed apps and open windows on macOS, for freefall_apps and
freefall_target.

Installed apps are the .app bundles of the Applications folders (the
system's, the computer's and the user's). An app is opened only by the path
of one of those bundles, through `/usr/bin/open -a`: never a path, a command
line or anything Claude wrote. `open` also brings back an app whose windows
are minimized, hidden or closed. Open windows come from the client
(`freefall-mac --list-windows`).

Everything that runs a program goes through `runner` or `launcher`, so tests
work on any OS.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .apps_win import MAX_MATCHES, Runner, fold, parse_windows, run_quiet

CACHE_S = 300.0

# Names people use (Windows habits and Portuguese included) -> bundle ids.
_ALIASES = {
    "com.apple.TextEdit": {
        "notepad", "bloco de notas", "editor de texto", "editor de textos", "text editor", "editor",
    },
    "com.apple.finder": {
        "explorer", "explorador", "explorador de arquivos", "file explorer", "gerenciador de arquivos",
        "arquivos", "files", "file manager", "pastas",
    },
    "com.apple.Terminal": {"terminal", "cmd", "prompt de comando", "powershell", "console"},
    "com.apple.calculator": {"calculadora", "calculator", "calc"},
    "com.apple.systempreferences": {
        "configuracoes", "ajustes", "ajustes do sistema", "preferencias do sistema", "settings",
        "system settings", "system preferences", "painel de controle",
    },
    "com.apple.Notes": {"notas", "notes"},
    "com.apple.iCal": {"calendario", "calendar", "agenda"},
    "com.apple.mail": {"mail", "correio"},
    "com.apple.Photos": {"fotos", "photos"},
    "com.apple.Preview": {"pre visualizacao", "pre-visualizacao", "preview"},
    "com.apple.reminders": {"lembretes", "reminders"},
    "com.apple.ActivityMonitor": {"monitor de atividade", "gerenciador de tarefas", "task manager", "activity monitor"},
}  # fmt: skip
_BROWSER_WORDS = {"navegador", "browser", "internet"}
# Which browser "navegador" means, best first, when none is running.
_BROWSERS = ("com.google.Chrome", "com.apple.Safari", "org.mozilla.firefox", "com.microsoft.edgemac")
_BY_ALIAS = {name: bundle for bundle, names in _ALIASES.items() for name in names}


def alias_bundle(query: str) -> str | None:
    return _BY_ALIAS.get(fold(query))


@dataclass(frozen=True)
class App:
    name: str
    # The bundle's path ("/Applications/Safari.app"): what open() accepts.
    app_id: str
    bundle: str = ""
    # The program inside the bundle, lowercase ("google chrome").
    exe: str | None = None
    # Its other names: the file's, the Info.plist's, the user's language's.
    names: tuple[str, ...] = field(default=(), compare=False)


def application_dirs(home: str | None = None) -> list[str]:
    home = home or os.path.expanduser("~")
    return [
        "/Applications",
        "/Applications/Utilities",
        "/System/Applications",
        "/System/Applications/Utilities",
        "/System/Cryptexes/App/System/Applications",  # Safari
        "/System/Library/CoreServices",  # the Finder; nothing else there (scan)
        os.path.join(home, "Applications"),
    ]


def _plist(path: Path) -> dict:
    try:
        with open(path, "rb") as f:
            data = plistlib.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # a broken bundle is just not listed
        return {}


def _localized(app: Path, langs: Iterable[str]) -> str | None:
    """The bundle's name in the user's language ("Calculadora")."""
    resources = app / "Contents" / "Resources"
    table = _plist(resources / "InfoPlist.loctable")  # one file for all languages, on Apple's apps
    for lang in langs:
        for code in (lang.replace("-", "_"), lang.split("-")[0].split("_")[0]):
            strings = table.get(code)
            if not isinstance(strings, dict):
                strings = _plist(resources / f"{code}.lproj" / "InfoPlist.strings")
            name = strings.get("CFBundleDisplayName") or strings.get("CFBundleName")
            if isinstance(name, str) and name:
                return name
    return None


def read_app(path: Path, langs: Iterable[str] = ()) -> App | None:
    info = _plist(path / "Contents" / "Info.plist")
    if not info:
        return None
    stem = path.name.removesuffix(".app")
    local = _localized(path, langs)
    names = [local, stem, info.get("CFBundleDisplayName"), info.get("CFBundleName")]
    names = [n for n in names if isinstance(n, str) and n]
    exe = info.get("CFBundleExecutable")
    return App(
        name=names[0],
        app_id=str(path),
        bundle=str(info.get("CFBundleIdentifier") or ""),
        exe=fold(exe) if isinstance(exe, str) else None,
        names=tuple(dict.fromkeys(names)),
    )


def scan(dirs: Iterable[str], langs: Iterable[str] = ()) -> list[App]:
    """Every app of those folders and of the folders right inside them
    (Adobe, Microsoft and others keep theirs in one)."""
    langs = list(langs)
    out: list[App] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        app = read_app(path, langs)
        key = app.bundle or app.app_id if app else ""
        if app and key not in seen:
            seen.add(key)
            out.append(app)

    for d in dirs:
        base = Path(d)
        core = base.name == "CoreServices"
        try:
            entries = sorted(base.iterdir())
        except OSError:
            continue
        for p in entries:
            if p.name.startswith("."):
                continue
            if p.suffix == ".app":
                if not core or p.name == "Finder.app":
                    add(p)
            elif not core and p.name != "Utilities" and p.is_dir():
                try:
                    inner = sorted(p.glob("*.app"))
                except OSError:
                    continue
                for q in inner:
                    add(q)
    return out


def match(apps: list[App], query: str, limit: int = MAX_MATCHES) -> list[App]:
    """Apps whose name fits `query`, best first."""
    q = fold(query).removesuffix(".app")
    if not q:
        return []
    if q in _BROWSER_WORDS:
        found = [a for b in _BROWSERS for a in apps if a.bundle == b]
        if found:
            return found[:limit]
    bundle = alias_bundle(query)
    ranked = []
    for i, app in enumerate(apps):
        names = [fold(n) for n in app.names or (app.name,)]
        if (bundle and app.bundle == bundle) or q in names or q == fold(app.bundle) or q == app.exe:
            rank = 0
        elif any(n.startswith(q) for n in names):
            rank = 1
        elif any(w.startswith(q) for n in names for w in n.replace("-", " ").split()):
            rank = 2
        elif any(q in n for n in names):
            rank = 3
        else:
            continue
        ranked.append((rank, len(names[0]), i, app))
    ranked.sort(key=lambda r: r[:3])
    return [r[3] for r in ranked[:limit]]


def user_languages(runner: Runner = run_quiet) -> list[str]:
    """The user's languages in order (["pt-BR", "en-BR"]), from the
    system's settings."""
    try:
        text = runner(["/usr/bin/defaults", "read", "-g", "AppleLanguages"], 5.0)
    except Exception:
        return []
    return [w.strip().strip('",') for w in text.splitlines() if w.strip() not in ("", "(", ")")]


class Apps:
    """The Mac side of freefall_apps / freefall_target (same interface as
    apps_win.Apps)."""

    platform = "darwin"
    supported = True
    on_windows = False

    def __init__(
        self,
        client: str | None,
        runner: Runner = run_quiet,
        clock: Callable[[], float] = time.monotonic,
        dirs: list[str] | None = None,
        languages: list[str] | None = None,
        launcher: Callable[[list[str]], None] | None = None,
    ):
        self.client = client
        self.runner = runner
        self.clock = clock
        self.dirs = dirs
        self.languages = languages
        self.launcher = launcher or _open
        self._cache: tuple[float, list[App]] | None = None

    def alias(self, query: str) -> str:
        """What a window is matched against: a bundle id for the names
        people use, else the name itself."""
        return fold(alias_bundle(query) or query).removesuffix(".app")

    def installed(self, refresh: bool = False) -> list[App]:
        now = self.clock()
        if not refresh and self._cache and now - self._cache[0] < CACHE_S:
            return self._cache[1]
        if self.languages is None:
            self.languages = user_languages(self.runner)
        apps = scan(self.dirs if self.dirs is not None else application_dirs(), self.languages)
        self._cache = (now, apps)
        return apps

    def find(self, query: str) -> list[App]:
        return match(self.installed(), query)

    def fits(self, app: App, window: dict) -> bool:
        cls = window.get("class") or ""
        if app.bundle and cls:
            return fold(cls) == fold(app.bundle)
        return fold(window.get("exe") or "") in {fold(n) for n in app.names or (app.name,)}

    def windows(self) -> list[dict]:
        if not self.client:
            return []
        return parse_windows(self.runner([self.client, "--list-windows"], 10.0))

    def open(self, app_id: str) -> None:
        """Open an installed app, or bring its windows back. Only the path
        of a scanned bundle is accepted."""
        if app_id not in {a.app_id for a in self.installed()} and app_id not in {
            a.app_id for a in self.installed(refresh=True)
        }:
            raise ValueError("unknown app: use a name from freefall_apps")
        self.launcher(["/usr/bin/open", "-a", app_id])


def _open(argv: list[str]) -> None:
    """`open` hands the app to launchd and returns: nothing is inherited
    from the MCP stream."""
    subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
