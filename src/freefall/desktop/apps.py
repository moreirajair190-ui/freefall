"""The app list for this computer's system."""

from __future__ import annotations

import sys


def make_apps(client: str | None, platform: str = sys.platform):
    if platform == "linux":
        from .apps_linux import Apps as LinuxApps

        return LinuxApps(client)
    if platform == "darwin":
        from .apps_mac import Apps as MacApps

        return MacApps(client)
    from .apps_win import Apps as WinApps

    return WinApps(client, platform=platform)
