"""Installed apps and open windows for Freefall for Claude Desktop, from
recorded PowerShell and client output: runs on any OS."""

import json

import pytest

from freefall.desktop.apps_win import START_APPS_COMMAND, App, Apps, fold, match, parse_start_apps, parse_windows

# Recorded from Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress
# on a Windows 11 in Portuguese (trimmed).
START_APPS = json.dumps(
    [
        {"Name": "Bloco de Notas", "AppID": "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"},
        {"Name": "Calculadora", "AppID": "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"},
        {
            "Name": "Configurações",
            "AppID": "windows.immersivecontrolpanel_cw5n1h2txyewy!microsoft.windows.immersivecontrolpanel",
        },
        {"Name": "Google Chrome", "AppID": "Chrome"},
        {"Name": "Chrome", "AppID": "C:\\Users\\x\\AppData\\Local\\Old\\chrome.exe"},
        {"Name": "Visual Studio Code", "AppID": "{6D809377-6AF0-444B-8957-A3773F02200E}\\Microsoft VS Code\\Code.exe"},
        {"Name": "Paint", "AppID": "Microsoft.Paint_8wekyb3d8bbwe!App"},
        {"Name": "Visualizador de Eventos", "AppID": "{D65231B0-B2F1-4857-A4CE-A8E7C6EA7D27}\\eventvwr.msc"},
        {"Name": "Notepad++", "AppID": "{6D809377-6AF0-444B-8957-A3773F02200E}\\Notepad++\\notepad++.exe"},
        {"Name": "Internet Explorer", "AppID": "Microsoft.InternetExplorer.Default"},
        {"Name": "Explorador de Arquivos", "AppID": "Microsoft.Windows.Explorer"},
        {"Name": "Calculadora", "AppID": "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"},
        {"Name": "", "AppID": "blank"},
        "junk",
    ],
    ensure_ascii=False,
)


def test_start_apps_parse_one_or_many_and_drop_junk():
    apps = parse_start_apps(START_APPS)
    names = [a.name for a in apps]
    assert names.count("Calculadora") == 1, "the same AppID twice is one app"
    assert "" not in names and len(apps) == 11
    one = parse_start_apps('{"Name": "Paint", "AppID": "Microsoft.Paint_8wekyb3d8bbwe!App"}')
    assert one == [App("Paint", "Microsoft.Paint_8wekyb3d8bbwe!App")]
    assert parse_start_apps("  ") == []
    with pytest.raises(ValueError):
        parse_start_apps('"text"')


def test_exe_names_come_from_path_app_ids_only():
    apps = {a.name: a for a in parse_start_apps(START_APPS)}
    assert apps["Visual Studio Code"].exe == "code"
    assert apps["Notepad++"].exe == "notepad++"
    assert apps["Bloco de Notas"].exe is None, "a Store app has no program path"
    assert apps["Visualizador de Eventos"].exe is None


def test_names_match_without_case_or_accents_best_first():
    apps = parse_start_apps(START_APPS)
    assert fold("Configurações") == "configuracoes"
    assert [a.name for a in match(apps, "configuracoes")] == ["Configurações"]
    assert [a.name for a in match(apps, "calc")] == ["Calculadora"]
    assert [a.name for a in match(apps, "notas")] == ["Bloco de Notas"], "a word of the name"
    assert [a.name for a in match(apps, "code")] == ["Visual Studio Code"]
    # The same name first, then a name that starts with it.
    assert [a.name for a in match(apps, "notepad++")][0] == "Notepad++"
    assert match(apps, "") == [] and match(apps, "zzz") == []


def test_installed_apps_are_cached_and_read_only_on_windows():
    calls = []
    now = [0.0]

    def runner(argv, timeout):
        calls.append(argv)
        return START_APPS

    apps = Apps("C:\\ext\\freefall-windows.exe", runner=runner, clock=lambda: now[0], platform="win32")
    assert [a.name for a in apps.find("paint")] == ["Paint"]
    apps.find("calc")
    assert calls == [START_APPS_COMMAND], "one PowerShell call for both"
    now[0] = 1000.0
    apps.find("calc")
    assert len(calls) == 2, "read again after the cache expires"
    assert Apps(None, runner=runner, platform="linux").installed() == []
    assert len(calls) == 2


def test_windows_come_from_the_client_and_keep_the_admin_mark():
    out = json.dumps(
        [
            {
                "exe": "notepad",
                "title": "Sem título - Bloco de Notas",
                "pid": 10,
                "minimized": False,
                "elevated": False,
            },
            {"exe": "mmc", "title": "Visualizador de Eventos", "pid": 11, "minimized": False, "elevated": True},
            {"title": "no exe"},
        ],
        ensure_ascii=False,
    )
    seen = []

    def runner(argv, timeout):
        seen.append(argv)
        return out

    wins = Apps("C:\\ext\\freefall-windows.exe", runner=runner, platform="win32").windows()
    assert seen == [["C:\\ext\\freefall-windows.exe", "--list-windows"]]
    assert [w["exe"] for w in wins] == ["notepad", "mmc"]
    assert wins[1]["elevated"] is True and wins[0]["title"].startswith("Sem título")
    assert parse_windows("") == []
    assert Apps(None, runner=runner, platform="win32").windows() == []


def test_only_an_app_id_from_the_list_is_opened(monkeypatch):
    opened = []
    monkeypatch.setattr("freefall.desktop.apps_win.subprocess.Popen", lambda argv, **kw: opened.append(argv))
    apps = Apps(None, runner=lambda argv, timeout: START_APPS, platform="win32")
    apps.open("Microsoft.WindowsCalculator_8wekyb3d8bbwe!App")
    assert opened == [["explorer.exe", "shell:AppsFolder\\Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"]]
    for bad in ("calc.exe & del C:\\x", "C:\\Windows\\System32\\cmd.exe", "Chrome --remote-debugging-port=1"):
        with pytest.raises(ValueError):
            apps.open(bad)
    assert len(opened) == 1
    with pytest.raises(RuntimeError):
        Apps(None, runner=lambda a, t: START_APPS, platform="linux").open("Chrome")


def test_file_explorer_is_never_internet_explorer():
    from freefall.desktop.apps_win import app_alias

    apps = parse_start_apps(START_APPS)
    for asked in ("explorer", "Explorer.exe", "explorador de arquivos", "Explorador", "file explorer"):
        assert app_alias(asked) == "explorer", asked
        assert [a.name for a in match(apps, asked)][0] == "Explorador de Arquivos", asked
    assert app_alias("paint") is None
    assert [a.name for a in match(apps, "internet explorer")] == ["Internet Explorer"]


def test_target_explorer_opens_file_explorer_and_binds_its_window(monkeypatch):
    import asyncio

    from freefall.desktop.server import Desktop
    from freefall.desktop.settings import Settings

    opened = []
    monkeypatch.setattr("freefall.desktop.apps_win.subprocess.Popen", lambda argv, **kw: opened.append(argv))
    real_sleep = asyncio.sleep
    monkeypatch.setattr("freefall.desktop.server.asyncio.sleep", lambda s: real_sleep(0))
    windows = ["[]", "[]", json.dumps([{"exe": "explorer", "title": "Início", "pid": 900}])]

    def runner(argv, timeout):
        if argv[-1] == "--list-windows":
            return windows.pop(0) if len(windows) > 1 else windows[0]
        return START_APPS

    apps = Apps("C:\\ext\\freefall-windows.exe", runner=runner, platform="win32")
    d = Desktop(Settings(), None, apps)
    assert asyncio.run(d._bind("explorer")) == "explorer"
    assert opened == [["explorer.exe", "shell:AppsFolder\\Microsoft.Windows.Explorer"]]


def test_chrome_is_the_browsers_own_entry_not_a_lookalike_shortcut():
    apps = parse_start_apps(START_APPS)
    for asked in ("chrome", "Chrome", "google chrome"):
        assert [a.app_id for a in match(apps, asked)] == ["Chrome"], asked


def test_an_installer_running_as_administrator_is_never_bound(monkeypatch):
    import asyncio

    from freefall.desktop.server import Desktop
    from freefall.desktop.settings import Settings

    monkeypatch.setattr("freefall.desktop.apps_win.subprocess.Popen", lambda argv, **kw: None)
    real_sleep = asyncio.sleep
    monkeypatch.setattr("freefall.desktop.server.asyncio.sleep", lambda s: real_sleep(0))
    updater = {"exe": "GoogleUpdate", "title": "Instalador do Google Chrome", "pid": 5, "elevated": True}
    browser = {"exe": "chrome", "title": "Nova guia - Google Chrome", "pid": 6}
    windows = ["[]", "[]", json.dumps([updater]), json.dumps([updater, browser])]

    def runner(argv, timeout):
        if argv[-1] == "--list-windows":
            return windows.pop(0) if len(windows) > 1 else windows[0]
        return START_APPS

    d = Desktop(Settings(), None, Apps("C:\\ext\\freefall-windows.exe", runner=runner, platform="win32"))
    assert asyncio.run(d._bind("chrome")) == "chrome"


def test_a_minimized_window_is_named_plainly():
    import asyncio

    import pytest as _pytest

    from freefall.desktop.server import Desktop
    from freefall.desktop.settings import Settings

    chrome = {"exe": "chrome", "title": "Google Chrome", "pid": 6, "minimized": True}
    apps = Apps("C:\\ext\\freefall-windows.exe", runner=lambda a, t: json.dumps([chrome]), platform="win32")
    with _pytest.raises(ValueError, match="minimized"):
        asyncio.run(Desktop(Settings(), None, apps)._bind("chrome"))
