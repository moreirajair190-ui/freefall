"""Freefall for Claude on Linux: desktop entries, window matching, the file
shortcuts (open, recent, read) and the per-system instructions. Pure: no
display, no real launches."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import zipfile
from pathlib import Path

import pytest

from freefall.desktop.apps_linux import (
    App,
    Apps,
    application_dirs,
    category_alias,
    exec_program,
    launch_argv,
    parse_desktop_entry,
    window_fits,
)
from freefall.desktop.files import Files, parse_user_dirs
from freefall.desktop.instructions import instructions

# Linux paths, desktop entries and POSIX file modes: these run where the
# Linux extension runs.
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Linux behavior")

XED = """[Desktop Entry]
Name=Text Editor
Name[pt_BR]=Editor de textos
GenericName=Text Editor
Comment=Edit text files
Exec=xed %U
Icon=accessories-text-editor
Type=Application
Categories=GTK;Utility;TextEditor;
Keywords=text;editor;notepad;

[Desktop Action new-window]
Name=New Window
Exec=xed --new-window
"""
NEMO = """[Desktop Entry]
Name=Files
Name[pt]=Arquivos
Exec=nemo %U
Type=Application
Categories=GNOME;GTK;Utility;Core;FileManager;
"""
CHROME = """[Desktop Entry]
Version=1.0
Name=Google Chrome
Exec=/usr/bin/google-chrome-stable %U
StartupWMClass=Google-chrome
Type=Application
Categories=Network;WebBrowser;
"""
HIDDEN = """[Desktop Entry]
Name=Helper
Exec=helper
NoDisplay=true
"""
GNOME_ONLY = """[Desktop Entry]
Name=GNOME Settings
Exec=gnome-control-center
OnlyShowIn=GNOME;
"""


def write_apps(tmp_path: Path) -> Path:
    d = tmp_path / "applications"
    d.mkdir()
    for name, text in {
        "org.x.editor.desktop": XED,
        "nemo.desktop": NEMO,
        "google-chrome.desktop": CHROME,
        "helper.desktop": HIDDEN,
        "gnome-control-center.desktop": GNOME_ONLY,
    }.items():
        (d / name).write_text(text, encoding="utf-8")
    return d


def test_desktop_entries_are_read_as_the_menu_shows_them():
    entry = parse_desktop_entry(XED, "pt_BR.UTF-8", "X-Cinnamon")
    assert entry["name"] == "Editor de textos"
    assert entry["exe"] == "xed"
    assert "TextEditor" in entry["categories"]
    assert "notepad" in entry["keywords"]
    assert parse_desktop_entry(NEMO, "pt_BR.UTF-8", "X-Cinnamon")["name"] == "Arquivos"
    assert parse_desktop_entry(HIDDEN, None, None) is None
    assert parse_desktop_entry(GNOME_ONLY, None, "X-Cinnamon") is None
    assert parse_desktop_entry(GNOME_ONLY, None, "ubuntu:GNOME") is not None


def test_the_program_of_an_exec_line():
    assert exec_program("xed %U") == "xed"
    assert exec_program("env BAMF=1 /usr/bin/google-chrome-stable %U") == "google-chrome-stable"
    assert exec_program('"/opt/My App/app" --x') == "my"  # quoted spaces: best effort
    assert exec_program("/usr/bin/flatpak run --branch=stable org.gimp.GIMP @@u %U @@") == "org.gimp.gimp"
    assert exec_program("") is None


def test_windows_names_find_the_linux_app(tmp_path):
    apps = Apps(None, dirs=[str(write_apps(tmp_path))], lang="pt_BR.UTF-8", desktop="X-Cinnamon")
    names = [a.name for a in apps.installed()]
    assert "Helper" not in names and "GNOME Settings" not in names
    assert [a.exe for a in apps.find("bloco de notas")] == ["xed"]
    assert [a.exe for a in apps.find("Notepad")] == ["xed"]
    assert [a.exe for a in apps.find("explorador de arquivos")] == ["nemo"]
    assert [a.exe for a in apps.find("navegador")] == ["google-chrome-stable"]
    assert apps.find("chrome")[0].name == "Google Chrome"
    assert apps.find("editor")[0].exe == "xed"
    assert apps.find("zzz") == []
    assert category_alias("Calculadora") == "Calculator"


def test_an_app_is_opened_only_by_a_listed_entry(tmp_path):
    launched = []
    apps = Apps(None, dirs=[str(write_apps(tmp_path))], launcher=launched.append, lang="", desktop="")
    xed = apps.find("xed")[0]
    apps.open(xed.app_id)
    assert launched and launched[0][-1] in (xed.path, "org.x.editor")
    with pytest.raises(ValueError):
        apps.open("/usr/bin/rm")
    with pytest.raises(ValueError):
        apps.open("evil.desktop")


def test_launch_prefers_gio_then_gtk_launch():
    app = App(name="X", app_id="org.x.editor.desktop", exe="xed", path="/usr/share/applications/org.x.editor.desktop")
    assert launch_argv(app, lambda n: "/usr/bin/gio") == ["gio", "launch", app.path]
    assert launch_argv(app, lambda n: "/usr/bin/gtk-launch" if n == "gtk-launch" else None) == [
        "gtk-launch",
        "org.x.editor",
    ]
    with pytest.raises(RuntimeError):
        launch_argv(app, lambda n: None)


def test_a_window_belongs_to_its_app():
    chrome = App(
        name="Google Chrome", app_id="google-chrome.desktop", exe="google-chrome-stable", wm_class="Google-chrome"
    )
    assert window_fits(chrome, dict(exe="chrome", class_="", title="x", **{"class": "Google-chrome"}))
    assert window_fits(chrome, {"exe": "chrome", "title": "Nova guia"})
    xed = App(name="Editor de textos", app_id="org.x.editor.desktop", exe="xed")
    assert window_fits(xed, {"exe": "xed", "title": "Sem título"})
    assert not window_fits(xed, {"exe": "nemo", "title": "Pasta pessoal", "class": "Nemo"})


def test_xdg_dirs(tmp_path):
    dirs = application_dirs({"HOME": "/home/j", "XDG_DATA_DIRS": "/usr/share/cinnamon:/usr/share"})
    assert dirs[0] == "/home/j/.local/share/applications"
    assert "/usr/share/cinnamon/applications" in dirs
    assert "/var/lib/flatpak/exports/share/applications" in dirs


def test_the_desktop_binds_an_open_editor_for_bloco_de_notas(tmp_path):
    from freefall.desktop.server import Desktop
    from freefall.desktop.settings import Settings

    windows = [
        {"exe": "xed", "title": "Sem título 1 - Editor de textos", "pid": 7, "minimized": False, "elevated": False}
    ]
    apps = Apps(
        "client",
        runner=lambda argv, t: json.dumps(windows),
        dirs=[str(write_apps(tmp_path))],
        launcher=lambda argv: pytest.fail("must not open a second editor"),
        lang="pt_BR.UTF-8",
        desktop="X-Cinnamon",
    )
    d = Desktop(Settings(allow_actions=True), sup=None, apps=apps, files=Files(tmp_path)) if False else None
    d = Desktop.__new__(Desktop)
    d.apps = apps
    assert asyncio.run(d._bind("bloco de notas")) == "xed"
    windows[0]["elevated"] = True
    with pytest.raises(ValueError, match="administrator"):
        asyncio.run(d._bind("bloco de notas"))


# --- files ---------------------------------------------------------------


def home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    (h / "Transferências").mkdir(parents=True)
    (h / "Documentos").mkdir()
    (h / ".ssh").mkdir()
    (h / ".ssh" / "id_ed25519").write_text("secret")
    (h / ".config").mkdir()
    (h / ".config" / "user-dirs.dirs").write_text(
        '# comment\nXDG_DOWNLOAD_DIR="$HOME/Transferências"\nXDG_DOCUMENTS_DIR="$HOME/Documentos"\n',
        encoding="utf-8",
    )
    return h


def test_user_dirs_follow_the_system_language(tmp_path):
    h = home(tmp_path)
    dirs = parse_user_dirs((h / ".config" / "user-dirs.dirs").read_text(encoding="utf-8"), h)
    assert dirs["XDG_DOWNLOAD_DIR"] == h / "Transferências"
    f = Files(h, platform="linux")
    assert f.folder("downloads") == h / "Transferências"
    assert f.folder("documents") == h / "Documentos"
    with pytest.raises(ValueError):
        f.folder("music")


def test_only_the_home_folder_and_never_hidden_folders(tmp_path):
    h = home(tmp_path)
    f = Files(h, platform="linux")
    for bad in ["/etc/passwd", str(h / ".ssh" / "id_ed25519"), "~/../x", ".config/user-dirs.dirs", "../../etc"]:
        with pytest.raises(ValueError):
            f.inside(bad)
    (h / "Documentos" / "a.txt").write_text("oi")
    assert f.inside("Documentos/a.txt") == (h / "Documentos" / "a.txt").resolve()
    os.symlink("/etc", h / "Documentos" / "link")
    with pytest.raises(ValueError):
        f.inside("Documentos/link/passwd")


def test_recent_files_newest_first(tmp_path):
    h = home(tmp_path)
    dl = h / "Transferências"
    for i, name in enumerate(["velho.pdf", "novo.pdf", "foto.png", "baixando.pdf.crdownload", ".oculto"]):
        p = dl / name
        p.write_bytes(b"x" * 10)
        os.utime(p, (1_700_000_000 + i * 100, 1_700_000_000 + i * 100))
    f = Files(h, platform="linux")
    got = f.recent("downloads")
    assert [x["name"] for x in got["files"]] == ["foto.png", "novo.pdf", "velho.pdf"]
    assert [x["name"] for x in f.recent("downloads", query="PDF")["files"]] == ["novo.pdf", "velho.pdf"]
    assert f.recent("downloads", limit=1)["more"] == 2


def test_reading_text_office_images_and_pdfs(tmp_path):
    h = home(tmp_path)
    docs = h / "Documentos"
    f = Files(h, platform="linux", which=lambda n: None)
    (docs / "nota.md").write_text("# Hipocrática\nresumo", encoding="utf-8")
    got = f.read("Documentos/nota.md")
    assert got["kind"] == "text" and "Hipocrática" in got["text"]
    with zipfile.ZipFile(docs / "carta.docx", "w") as z:
        z.writestr(
            "word/document.xml",
            "<w:document><w:p><w:r><w:t>Olá &amp; até</w:t></w:r></w:p><w:p><w:t>linha 2</w:t></w:p></w:document>",
        )
    assert f.read(str(docs / "carta.docx"))["text"].splitlines()[:2] == ["Olá & até", "linha 2"]
    from PIL import Image

    Image.new("RGB", (3000, 1000), "red").save(docs / "grande.png")
    img = f.read("Documentos/grande.png")
    assert img["kind"] == "image" and img["jpeg"][:2] == b"\xff\xd8"
    with Image.open(__import__("io").BytesIO(img["jpeg"])) as im:
        assert max(im.size) == 1568
    (docs / "scan.pdf").write_bytes(b"%PDF-1.4 not really")
    pdf = f.read("Documentos/scan.pdf")
    assert pdf["kind"] in ("pdf", "text")
    (docs / "prog.bin").write_bytes(b"\0\1\2")
    with pytest.raises(ValueError, match="cannot be read"):
        f.read("Documentos/prog.bin")
    with pytest.raises(ValueError):
        f.read("/etc/hostname")


def test_pdf_text_comes_from_pdftotext(tmp_path):
    h = home(tmp_path)
    (h / "Documentos" / "laudo.pdf").write_bytes(b"%PDF-1.4")
    f = Files(h, platform="linux", which=lambda n: "/usr/bin/pdftotext" if n == "pdftotext" else None)
    import subprocess

    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="Página 1\fPágina 2".encode(), stderr=b"")

    import freefall.desktop.files as files_mod

    orig = files_mod.subprocess.run
    files_mod.subprocess.run = fake_run
    try:
        got = f.read("Documentos/laudo.pdf", pages="2-3")
    finally:
        files_mod.subprocess.run = orig
    assert got["text"].startswith("Página 1")
    assert calls[0][calls[0].index("-f") + 1] == "2" and calls[0][calls[0].index("-l") + 1] == "3"
    with pytest.raises(ValueError):
        f.read("Documentos/laudo.pdf", pages="5-2")


def test_open_links_files_and_folders_but_never_programs(tmp_path):
    h = home(tmp_path)
    launched = []
    f = Files(h, platform="linux", launcher=launched.append, which=lambda n: f"/usr/bin/{n}")
    assert f.open("https://hipocratica.com.br")["kind"] == "link"
    assert launched[-1] == ["xdg-open", "https://hipocratica.com.br"]
    assert f.open("Documentos")["kind"] == "folder"
    (h / "Documentos" / "a.pdf").write_bytes(b"%PDF")
    assert f.open("~/Documentos/a.pdf".replace("~", str(h)))["kind"] == "file"
    for bad in ["javascript:alert(1)", "file:///etc/passwd", "ftp://x", "smb://server/share", "Documentos/nada.pdf"]:
        with pytest.raises(ValueError):
            f.open(bad)
    (h / "Documentos" / "instala.sh").write_text("echo hi")
    with pytest.raises(ValueError, match="program"):
        f.open("Documentos/instala.sh")
    prog = h / "Documentos" / "programa"
    prog.write_text("x")
    prog.chmod(0o755)
    with pytest.raises(ValueError, match="program"):
        f.open("Documentos/programa")


def test_open_needs_the_actions_switch(tmp_path):
    from freefall.desktop.server import Desktop
    from freefall.desktop.settings import Settings

    launched = []

    class Sup:
        def touch(self):
            pass

    d = Desktop(
        Settings(allow_actions=False),
        Sup(),
        apps=None,
        files=Files(home(tmp_path), platform="linux", launcher=launched.append, which=lambda n: n),
    )
    out = json.loads(asyncio.run(d.open("https://example.com"))[0].text)
    assert "Permitir ações reais" in out["error"] and not launched
    d.settings = Settings(allow_actions=True)
    out = json.loads(asyncio.run(d.open("https://example.com"))[0].text)
    assert out["kind"] == "link" and launched


def test_read_file_returns_text_then_content(tmp_path):
    from freefall.desktop.server import Desktop
    from freefall.desktop.settings import Settings

    class Sup:
        def touch(self):
            pass

    h = home(tmp_path)
    (h / "Documentos" / "n.txt").write_text("conteúdo")
    d = Desktop(Settings(), Sup(), apps=None, files=Files(h, platform="linux"))
    out = asyncio.run(d.read_file("Documentos/n.txt"))
    assert json.loads(out[0].text)["kind"] == "text" and out[1].text == "conteúdo"
    err = json.loads(asyncio.run(d.read_file("/etc/passwd"))[0].text)
    assert "home folder" in err["error"]


def test_instructions_follow_the_system():
    linux, win = instructions("linux"), instructions("win32")
    assert "Linux" in linux and "xed" in linux and "ctrl+escape" not in linux
    assert "Windows" in win and "ctrl+escape" in win
    for text in (linux, win):
        assert "freefall_open" in text and "freefall_read" in text and "freefall_act" in text
        assert "Claude in Chrome" in text


# --- reading a web page as text ------------------------------------------------

PAGE = """<!doctype html><html><head><title>Hipocrática — ferramentas</title>
<style>.x{color:red}</style><script>var segredo = 1;</script></head><body>
<nav><a href="/ferramentas">Ferramentas</a> <a href="#topo">Topo</a></nav>
<h1>Facilitamos o caminho do cuidado.</h1>
<p>Ferramentas digitais que <b>simplificam</b> processos.</p>
<ul><li>LME Online<li>SINAN Fácil</ul>
<div hidden>não aparece</div><p hidden>parágrafo sem fim
<p>Depois do oculto.</p>
<a href="https://lme.example/app">Acessar ferramenta</a>
<input type="password" value="senha123"><input placeholder="Buscar">
</body></html>"""


def test_a_page_becomes_reading_text_with_headings_lists_and_links():
    from freefall.desktop.files import page_text

    title, text = page_text(PAGE, "https://hipocratica.com.br/")
    assert title == "Hipocrática — ferramentas"
    assert "# Facilitamos o caminho do cuidado." in text
    assert "Ferramentas digitais que simplificam processos." in text
    assert "- LME Online" in text and "- SINAN Fácil" in text
    assert "[Ferramentas](https://hipocratica.com.br/ferramentas)" in text
    assert "[Acessar ferramenta](https://lme.example/app)" in text
    assert "Depois do oculto." in text and "[campo: Buscar]" in text
    for gone in ("segredo", "color:red", "não aparece", "senha123", "#topo"):
        assert gone not in text, gone


def test_only_public_hosts_are_read():
    from freefall.desktop.files import check_public, fetch_public

    def to(address):
        return lambda host, port: [(2, 1, 6, "", (address, 0))]

    check_public("example.com", to("93.184.215.14"))
    for local in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1", "fe80::1"):
        with pytest.raises(ValueError, match="public internet"):
            check_public("x.test", to(local))
    for bad in ("file:///etc/passwd", "ftp://example.com/x", "https://user:pw@example.com/", "http://127.0.0.1:8080/"):
        with pytest.raises(ValueError):
            fetch_public(bad)


def test_read_url_gives_the_text_and_says_when_a_page_is_thin(tmp_path):
    from freefall.desktop.files import Files

    files = Files(tmp_path, platform="linux")
    got = files.read_url(
        "https://hipocratica.com.br", lambda url: (url + "/", "text/html; charset=utf-8", PAGE.encode())
    )
    assert got["kind"] == "text" and got["format"] == "web" and got["url"].endswith(".br/")
    assert got["name"].startswith("Hipocrática") and "LME Online" in got["text"] and "note" not in got
    thin = files.read_url(
        "https://app.example", lambda url: (url, "text/html", b"<html><body><div id=root></div></body></html>")
    )
    assert "scripts" in thin["note"]
    with pytest.raises(ValueError, match="not a page"):
        files.read_url("https://x.example/a.zip", lambda url: (url, "application/zip", b"PK"))


def test_page_text_keeps_words_apart_and_reads_what_sites_hide():
    from freefall.desktop.files import cf_email, page_text

    def hidden(address, key=42):
        return bytes([key] + [c ^ key for c in address.encode()]).hex()

    code = hidden("contato@hipocratica.com.br")
    page = f"""<html><body><h1><a href="/"><img alt="Hipocrática"></a></h1>
    <h2><span>Facilitamos o caminho do cuidado.</span><span>Menos burocracia.</span></h2>
    <ul><li><strong>LME Online</strong><span>lme.hipocratica.com.br</span><p>Laudo.</p></li><li><p>Segundo</p></li></ul>
    <p>H<sub>2</sub>O e CO<span>2</span>; escreva para
    <a href="/cdn-cgi/l/email-protection#{code}"><span class="__cf_email__" data-cfemail="{code}">[email&#160;protected]</span></a>.</p>
    <table><tr><th>Onde</th><th>O que</th></tr><tr><td>LME</td><td>Dados</td></tr></table></body></html>"""
    text = page_text(page, "https://hipocratica.com.br/")[1]
    assert text.startswith("[imagem: Hipocrática](https://hipocratica.com.br/)")
    assert "## Facilitamos o caminho do cuidado. Menos burocracia." in text
    assert "- LME Online lme.hipocratica.com.br" in text and "\n- Segundo" in text
    assert "H2O e CO2; escreva para contato@hipocratica.com.br" in text and "protected" not in text
    assert "| Onde | O que\n| LME | Dados" in text
    assert "\n#\n" not in text and "[[" not in text
    assert cf_email(code) == "contato@hipocratica.com.br" and cf_email("zz") is None and cf_email("2a") is None


def test_site_names_folders_in_portuguese_and_long_texts(tmp_path):
    from freefall.desktop.files import TEXT_PART_CHARS, Files

    (tmp_path / "Documentos").mkdir()
    (tmp_path / "Área de trabalho").mkdir()
    (tmp_path / "site.com.br").write_text("um arquivo com nome de site")
    files = Files(tmp_path, platform="linux")
    assert files.as_link("hipocratica.com.br") == "https://hipocratica.com.br"
    assert files.as_link("www.gov.br/saude?x=1") == "https://www.gov.br/saude?x=1"
    assert files.as_link("http://a.example/x") == "http://a.example/x"
    for not_a_site in (
        "notas.txt",
        "relatorio.final.docx",
        "Documentos/a.pdf",
        "~/x.com",
        "localhost",
        "site.com.br",
        "a b.com",
    ):
        assert files.as_link(not_a_site) is None, not_a_site
    assert files.folder("documentos") == files.folder("Documents") == tmp_path / "Documentos"
    assert files.folder("ÁREA DE TRABALHO") == files.folder("desktop") == tmp_path / "Área de trabalho"
    long = tmp_path / "Documentos" / "longo.txt"
    long.write_text("linha de texto\n" * 5000, encoding="utf-8")
    first = files.read(str(long))
    assert len(first["text"]) <= TEXT_PART_CHARS and first["text"].endswith("\n")
    assert first["note"].startswith("part 1 of 4") and 'pages="2"' in first["note"]
    last = files.read(str(long), "4")
    assert last["note"].startswith("part 4 of 4") and "next" not in last["note"]
    assert "".join(files.read(str(long), str(n))["text"] for n in range(1, 5)) == long.read_text(encoding="utf-8")
    assert "note" not in files.read(str(tmp_path / "site.com.br"))
