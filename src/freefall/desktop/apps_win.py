"""Installed apps and open windows on Windows, for freefall_apps and
freefall_target.

Installed apps come from PowerShell's Get-StartApps (the Start menu's own
list, Store apps included), cached for a few minutes. An app is opened only by
an AppID taken from that list, through `explorer.exe shell:AppsFolder\\<AppID>`:
never a path, a command line or anything Claude wrote. Open windows come from
the client (`freefall-windows --list-windows`), which already enumerates them
for Private mode and marks windows that run as administrator.

Everything that runs a program goes through `runner`, so tests replay
recorded output on any OS.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass
from typing import Callable

# UTF-8 out, so accented app names survive (the console's code page would not).
START_APPS_SCRIPT = (
    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
    "Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress"
)
START_APPS_COMMAND = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", START_APPS_SCRIPT]
CACHE_S = 300.0
MAX_MATCHES = 10

# runner(argv, timeout) -> stdout as text; raises on failure.
Runner = Callable[[list[str], float], str]


def run_quiet(argv: list[str], timeout: float) -> str:
    """Run a helper without a console window and without inheriting this
    process's stdout (the MCP stream)."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    done = subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
        creationflags=flags,
    )
    if done.returncode != 0:
        err = done.stderr.decode("utf-8", "replace").strip()[-300:]
        raise RuntimeError(f"{argv[0]} exited with {done.returncode}: {err}")
    return done.stdout.decode("utf-8-sig", "replace")


@dataclass(frozen=True)
class App:
    name: str
    app_id: str

    @property
    def exe(self) -> str | None:
        """The program file for a desktop app whose AppID is a path
        (`{GUID}\\notepad.exe`, `C:\\...\\code.exe`), lowercase, without .exe:
        the name freefall_target binds to. None for Store apps."""
        tail = self.app_id.replace("/", "\\").rsplit("\\", 1)[-1]
        if tail.lower().endswith(".exe"):
            return tail[:-4].lower()
        return None


def parse_start_apps(text: str) -> list[App]:
    """Get-StartApps as JSON: one object when there is a single app, a list
    otherwise, nothing at all when there are none."""
    text = text.strip()
    if not text:
        return []
    data = json.loads(text)
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        raise ValueError("Get-StartApps: expected a list")
    apps, seen = [], set()
    for item in data:
        if not isinstance(item, dict):
            continue
        name, app_id = item.get("Name"), item.get("AppID")
        if not isinstance(name, str) or not isinstance(app_id, str) or not name.strip() or not app_id.strip():
            continue
        if app_id in seen:
            continue
        seen.add(app_id)
        apps.append(App(name.strip(), app_id.strip()))
    return apps


def fold(text: str) -> str:
    """Lowercase without accents: "Calculadora" matches "calculadora",
    "Configurações" matches "configuracoes"."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c)).strip()


# Names people use for File Explorer (its program is explorer.exe). Without
# this, "explorer" matched Internet Explorer by a word of its name, which
# Windows opens in Edge (seen on Windows 18/12/2026).
_EXPLORER_NAMES = {
    "explorer",
    "explorer.exe",
    "explorador",
    "explorador de arquivos",
    "explorador de arquivo",
    "file explorer",
    "windows explorer",
}
EXPLORER_APP_ID = "Microsoft.Windows.Explorer"
# Browsers whose own Start entry has a registered AppID. A PC can also list
# an old shortcut named "Chrome" that points at another chrome.exe: opening
# it started Google's installer instead of the browser (seen 18/12/2026).
_PREFERRED_APP_IDS = {
    "chrome": "Chrome",
    "google chrome": "Chrome",
    "edge": "MSEdge",
    "microsoft edge": "MSEdge",
    "firefox": "308046B0AF4A39CB",
}


def app_alias(query: str) -> str | None:
    """The program a well-known name stands for, when the Start menu name
    would mislead: "explorer" for File Explorer. None otherwise."""
    return "explorer" if fold(query) in _EXPLORER_NAMES else None


def match(apps: list[App], query: str, limit: int = MAX_MATCHES) -> list[App]:
    """Apps whose name fits `query`, best first: the same name, a name that
    starts with it, a word that starts with it, then any part of the name
    or the program file. File Explorer's names find File Explorer only."""
    q = fold(query)
    if not q:
        return []
    if app_alias(query) == "explorer":
        return [a for a in apps if a.app_id == EXPLORER_APP_ID][:limit]
    preferred = _PREFERRED_APP_IDS.get(q)
    if preferred and any(a.app_id == preferred for a in apps):
        return [a for a in apps if a.app_id == preferred][:limit]
    ranked = []
    for i, app in enumerate(apps):
        name = fold(app.name)
        words = name.replace("-", " ").split()
        if name == q or app.exe == q:
            rank = 0
        elif name.startswith(q):
            rank = 1
        elif any(w.startswith(q) for w in words):
            rank = 2
        elif q in name or (app.exe and q in app.exe):
            rank = 3
        else:
            continue
        ranked.append((rank, len(name), i, app))
    ranked.sort(key=lambda r: r[:3])
    return [r[3] for r in ranked[:limit]]


def parse_windows(text: str) -> list[dict]:
    """The client's `--list-windows` JSON: a list of
    {exe, title, pid, minimized, elevated}. Anything malformed is dropped."""
    data = json.loads(text) if text.strip() else []
    if not isinstance(data, list):
        raise ValueError("--list-windows: expected a list")
    out = []
    for w in data:
        if not isinstance(w, dict) or not isinstance(w.get("exe"), str):
            continue
        out.append(
            dict(
                exe=w["exe"],
                title=w.get("title") if isinstance(w.get("title"), str) else "",
                pid=w.get("pid") if isinstance(w.get("pid"), int) else None,
                minimized=w.get("minimized") is True,
                elevated=w.get("elevated") is True,
                **({"class": w["class"]} if isinstance(w.get("class"), str) else {}),
            )
        )
    return out


class Apps:
    def __init__(
        self,
        client: str | None,
        runner: Runner = run_quiet,
        clock: Callable[[], float] = time.monotonic,
        platform: str = sys.platform,
    ):
        self.client = client
        self.runner = runner
        self.clock = clock
        self.platform = platform
        self._cache: tuple[float, list[App]] | None = None

    @property
    def on_windows(self) -> bool:
        return self.platform == "win32"

    @property
    def supported(self) -> bool:
        return self.on_windows

    def alias(self, query: str) -> str:
        """What a window's program is matched against for `query`."""
        return app_alias(query) or fold(query).removesuffix(".exe")

    def fits(self, app: App, window: dict) -> bool:
        return bool(app.exe) and fold(window.get("exe") or "") == app.exe

    def installed(self, refresh: bool = False) -> list[App]:
        if not self.on_windows:
            return []
        now = self.clock()
        if not refresh and self._cache and now - self._cache[0] < CACHE_S:
            return self._cache[1]
        apps = parse_start_apps(self.runner(START_APPS_COMMAND, 20.0))
        self._cache = (now, apps)
        return apps

    def find(self, query: str) -> list[App]:
        return match(self.installed(), query)

    def windows(self) -> list[dict]:
        if not self.on_windows or not self.client:
            return []
        return parse_windows(self.runner([self.client, "--list-windows"], 10.0))

    def open(self, app_id: str) -> None:
        """Open an installed app by its AppID. Only an AppID from
        Get-StartApps is accepted: never a path or a command line."""
        if not self.on_windows:
            raise RuntimeError("opening apps works on Windows only")
        known = {a.app_id for a in self.installed()}
        if app_id not in known:
            known = {a.app_id for a in self.installed(refresh=True)}
        if app_id not in known:
            raise ValueError("unknown app: use a name from freefall_apps")
        # explorer.exe returns at once (often with exit code 1); the app
        # starts on its own. Nothing is passed through a shell.
        subprocess.Popen(
            ["explorer.exe", "shell:AppsFolder\\" + app_id],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
