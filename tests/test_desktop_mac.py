"""The macOS side of Freefall for Claude Desktop that needs no Mac: finding
apps, opening them, the file rules, the instructions and the advice."""

from __future__ import annotations

import plistlib
import subprocess
from pathlib import Path

import pytest

from freefall.desktop import overlay, server
from freefall.desktop.apps import make_apps
from freefall.desktop.apps_mac import Apps, match, scan, user_languages
from freefall.desktop.files import Files
from freefall.desktop.instructions import instructions
from freefall.desktop.supervisor import client_name


def bundle(folder: Path, name: str, ident: str, exe: str | None = None, **local) -> Path:
    app = folder / f"{name}.app"
    (app / "Contents" / "Resources").mkdir(parents=True)
    info = dict(CFBundleIdentifier=ident, CFBundleName=name, CFBundleExecutable=exe or name)
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps(info))
    if local:
        table = {k: dict(CFBundleDisplayName=v) for k, v in local.items()}
        (app / "Contents" / "Resources" / "InfoPlist.loctable").write_bytes(plistlib.dumps(table))
    return app


@pytest.fixture
def mac(tmp_path):
    apps = tmp_path / "Applications"
    bundle(apps, "TextEdit", "com.apple.TextEdit", pt_BR="Editor de Texto")
    bundle(apps, "Calculator", "com.apple.calculator", pt_BR="Calculadora")
    bundle(apps, "Safari", "com.apple.Safari")
    bundle(apps, "Google Chrome", "com.google.Chrome")
    bundle(apps / "Microsoft", "Word", "com.microsoft.Word")
    (apps / "Broken.app" / "Contents").mkdir(parents=True)
    core = tmp_path / "CoreServices"
    bundle(core, "Finder", "com.apple.finder")
    bundle(core, "Installer Progress", "com.apple.InstallerProgress")
    return [str(apps), str(core)]


def test_apps_are_found_by_the_names_people_use(mac):
    found = scan(mac, ["pt-BR"])
    assert {a.name for a in found} == {"Editor de Texto", "Calculadora", "Safari", "Google Chrome", "Word", "Finder"}
    for query, ident in {
        "bloco de notas": "com.apple.TextEdit",
        "TextEdit": "com.apple.TextEdit",
        "calculadora": "com.apple.calculator",
        "Calculator": "com.apple.calculator",
        "explorador de arquivos": "com.apple.finder",
        "navegador": "com.google.Chrome",
        "chrome": "com.google.Chrome",
        "word": "com.microsoft.Word",
        "com.apple.Safari": "com.apple.Safari",
    }.items():
        assert match(found, query)[0].bundle == ident, query
    assert match(found, "photoshop") == [] and match(found, "") == []


def test_only_a_scanned_app_is_opened(mac):
    ran = []
    apps = Apps(None, dirs=mac, languages=["pt-BR"], launcher=ran.append)
    app = apps.find("calculadora")[0]
    apps.open(app.app_id)
    assert ran == [["/usr/bin/open", "-a", app.app_id]]
    for bad in ("/bin/sh", "/tmp/Evil.app", "-n"):
        with pytest.raises(ValueError):
            apps.open(bad)
    assert len(ran) == 1


def test_windows_match_their_app(mac):
    text = (
        '[{"exe":"Calculadora","title":"","pid":7,"class":"com.apple.calculator","minimized":false,"elevated":false}]'
    )
    apps = Apps("/x/freefall-mac", runner=lambda argv, t: text, dirs=mac, languages=[])
    w = apps.windows()[0]
    assert apps.fits(apps.find("calc")[0], w) and not apps.fits(apps.find("safari")[0], w)
    assert apps.alias("calculadora") == "com.apple.calculator" == w["class"]
    assert make_apps(None, "darwin").platform == "darwin" and client_name("darwin") == "freefall-mac"


def test_the_users_languages():
    assert user_languages(lambda argv, t: '(\n    "pt-BR",\n    "en-BR"\n)\n') == ["pt-BR", "en-BR"]

    def broken(argv, t):
        raise OSError

    assert user_languages(broken) == []


def test_files_on_a_mac(tmp_path):
    ran = []
    files = Files(tmp_path, platform="darwin", launcher=ran.append)
    for d in ("Documents", "Movies", "Library/Mail", "Library/Mobile Documents/com~apple~CloudDocs"):
        (tmp_path / d).mkdir(parents=True)
    assert files.folder("vídeos") == tmp_path / "Movies"
    cloud = tmp_path / "Library/Mobile Documents/com~apple~CloudDocs/a.txt"
    cloud.write_text("nuvem")
    assert files.read(str(cloud))["text"] == "nuvem"
    (tmp_path / "Library/Mail/x.txt").write_text("privado")
    for raw in ("Library/Mail/x.txt", "library/mail/x.txt", "Library"):
        with pytest.raises(ValueError, match="not reachable"):
            files.inside(raw)
    files.open("Documents")
    assert ran == [["/usr/bin/open", str(tmp_path / "Documents")]]


def test_programs_are_not_opened_on_a_mac(tmp_path):
    files = Files(tmp_path, platform="darwin", launcher=lambda argv: pytest.fail("opened"))
    bundle(tmp_path / "Downloads", "Evil", "x.evil")
    (tmp_path / "Downloads" / "setup.command").write_text("echo")
    for raw in ("Downloads/Evil.app", "Downloads/Evil.app/Contents", "Downloads/setup.command"):
        with pytest.raises(ValueError, match="does not run programs"):
            files.open(raw)


def test_a_folder_macos_keeps_closed_says_so(tmp_path, monkeypatch):
    (tmp_path / "Downloads").mkdir()

    def denied(_p):
        raise PermissionError

    monkeypatch.setattr("freefall.desktop.files.os.listdir", denied)
    with pytest.raises(ValueError, match="Arquivos e Pastas"):
        Files(tmp_path, platform="darwin").recent("downloads")


def test_pdf_text_comes_from_the_client(tmp_path, monkeypatch):
    (tmp_path / "a.pdf").write_bytes(b"%PDF-1.4")
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "página dois".encode())

    monkeypatch.setattr("freefall.desktop.files.subprocess.run", run)
    out = Files(tmp_path, platform="darwin", pdf_client="/x/freefall-mac").read("a.pdf", "2")
    assert out["text"] == "página dois" and seen == [
        ["/x/freefall-mac", "--pdf-text", str(tmp_path / "a.pdf"), "2", "2"]
    ]


def test_instructions_speak_mac():
    text = instructions("darwin")
    assert "operate this Mac computer" in text and "cmd+s" in text and "Dock" in text
    assert "ctrl+s" not in text and "{" not in text.split("freefall_act runs")[0]


def test_a_missing_permission_says_what_to_do():
    text = server.explain("macOS permission missing: Acessibilidade (Accessibility). Turn it on", "background")
    assert "cmd+Q" in text and "at-spi2" not in text


def test_the_bar_is_the_client_itself(tmp_path, monkeypatch):
    client = tmp_path / "freefall-mac"
    client.write_text("")
    monkeypatch.setattr(overlay.sys, "platform", "darwin")
    monkeypatch.setenv(overlay.PYTHON_ENV, "")
    monkeypatch.setenv(overlay.SCRIPT_ENV, "")
    assert overlay.setup(str(client), True, lambda s: None) == (str(client), overlay.NATIVE)
    assert overlay.setup(str(client), False, lambda s: None) == (None, None)
    assert overlay.Overlay._argv(str(client), overlay.NATIVE, "bar") == [str(client), "bar"]
    assert overlay.Overlay._argv("py", "s.py", "marks") == ["py", "-I", "s.py", "marks"]
