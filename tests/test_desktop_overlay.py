"""The floating bar's server side: plain-language lines, finding a GTK
Python, and a bar that is absent doing nothing."""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
from pathlib import Path

from freefall.desktop.overlay import Overlay, describe, gtk_python, overlay_script

ROOT = Path(__file__).resolve().parents[1]


def test_lines_in_plain_portuguese():
    assert describe('type #3 "\\nResumo da   Hipocrática"') == "Digitando “Resumo da Hipocrática”"
    assert describe('type "' + "x" * 50 + '"').endswith("…”")
    assert describe("press #4") == "Clicando num botão"
    assert describe("press return") == "Apertando Enter"
    assert describe("press ctrl+s") == "Apertando ctrl+s"
    assert describe("click 10 20") == "Clicando"
    assert describe("scroll 1 2 0 3") == "Rolando a tela"
    assert describe("") == "Trabalhando…"


def test_the_first_python_with_gtk_is_used(tmp_path):
    a, b = tmp_path / "python3", tmp_path / "python3.12"
    a.write_text("")
    b.write_text("")
    calls = []

    def run(argv, **kw):
        calls.append(argv[0])
        return subprocess.CompletedProcess(argv, 0 if argv[0] == str(b) else 1)

    assert gtk_python([str(a), str(b), str(tmp_path / "missing")], run=run) == str(b)
    assert calls == [str(a), str(b)]
    assert gtk_python([str(a)], run=run) is None


def test_the_script_is_found_next_to_the_client(tmp_path):
    (tmp_path / "runtime" / "bin").mkdir(parents=True)
    (tmp_path / "runtime" / "overlay").mkdir()
    script = tmp_path / "runtime" / "overlay" / "freefall_overlay.py"
    script.write_text("")
    assert overlay_script(str(tmp_path / "runtime" / "bin" / "freefall-linux")) == str(script)
    assert overlay_script(str(tmp_path / "elsewhere" / "client")) is None


def test_no_bar_means_nothing_happens():
    bar = Overlay(None, None)
    assert not bar.available

    async def go():
        await bar.show("working", "Digitando", mode="background", app="xed")
        await bar.close()

    asyncio.run(go())
    assert bar.mode == "background" and bar.app == "xed"


def test_the_card_drops_the_closing_line():
    spec = importlib.util.spec_from_file_location(
        "ov", ROOT / "clients" / "linux" / "packaging" / "overlay" / "freefall_overlay.py"
    )
    src = spec.loader.get_source("ov")
    # Only the pure helper: the module itself needs GTK.
    ns: dict = {}
    start = src.index("def question_text")
    end = src.index("def load_css")
    exec(src[start:end], ns)
    q = "O Claude quer fazer isto no seu computador:\n\npress return\n\nPermitir? Sem resposta em 55 segundos, a resposta é Não."
    assert ns["question_text"](q) == "O Claude quer fazer isto no seu computador:\n\npress return"
    assert ns["question_text"]("Retomar?") == "Retomar?"


# --- the capsule on Windows (drawn with Pillow) --------------------------------


def windows_overlay():
    spec = importlib.util.spec_from_file_location(
        "ov_win", ROOT / "clients" / "windows" / "packaging" / "overlay" / "freefall_overlay_win.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_for(capsule, seconds: float) -> None:
    for _ in range(int(seconds * 60)):
        capsule.step(1 / 60)


def test_the_windows_capsule_opens_shrinks_and_fades():
    ov = windows_overlay()
    c = ov.Capsule()
    assert c.render(1.0).getbbox() is None  # nothing to show yet: fully transparent
    ov.update(c, dict(state="working", mode="background", text="Abrindo o   Bloco de Notas"))
    assert c.text == "Abrindo o Bloco de Notas" and c.text_k == 1.0  # appears with no cross-fade
    run_for(c, 1.5)
    assert c.show_k > 0.99 and abs(c.width - c.open_width()) < 1 and c.open_k > 0.99
    # Working never shrinks or hides, however long it takes.
    run_for(c, 20)
    assert c.wants_open() and c.wants_shown()
    # A new text cross-fades; a longer one is cut so the mode and the button fit.
    ov.update(c, dict(state="working", mode="drive", text="x" * 200))
    assert c.text_k == 0.0 and c.old_text == "Abrindo o Bloco de Notas"
    run_for(c, 1)
    assert c.width <= ov.MAX_WIDTH and ov.fit(c.text, ov.font(13, True), c.main_room()).endswith("…")
    # Idle: open for a moment, then the dot alone, then gone.
    ov.update(c, dict(state="idle", mode="drive", text="Pronto"))
    run_for(c, 1)
    assert c.wants_open()
    run_for(c, ov.IDLE_SHRINK_S + 1)
    assert not c.wants_open() and abs(c.width - ov.HEIGHT) < 1 and c.wants_shown()
    c.hover = True  # the pointer over the dot opens it again
    run_for(c, 1)
    assert c.width > ov.HEIGHT + 50
    c.hover = False
    run_for(c, ov.IDLE_HIDE_S + 2)
    assert c.show_k < 0.01 and c.render(1.0).getbbox() is None
    ov.update(c, dict(state="off"))
    assert not c.visible


def test_the_windows_capsule_draws_inside_its_window_at_any_scale():
    ov = windows_overlay()
    c = ov.Capsule()
    ov.update(c, dict(state="working", mode="background", text="Digitando o resumo"))
    run_for(c, 1.5)
    for scale in (1.0, 1.25, 1.5, 2.0):
        picture = c.render(scale)
        assert picture.size == (round(ov.WIN_W * scale), round(ov.WIN_H * scale)) and picture.mode == "RGBA"
        left, top, right, bottom = picture.getbbox()
        # Transparent around the capsule (clicks pass there), solid on it.
        assert left > 0 and top > 0 and right < picture.width and bottom < picture.height
        ox, oy = c.origin()
        assert picture.getpixel((round((ox + c.width / 2) * scale), round((oy + ov.HEIGHT / 2) * scale)))[3] > 200
        assert picture.getpixel((2, 2))[3] == 0
        # What Windows is given: blue, green, red, alpha, four bytes a pixel.
        assert len(picture.convert("RGBa").tobytes("raw", "BGRa")) == picture.width * picture.height * 4
    # The stop button answers only where it is, and not once stopped.
    sx, sy = c.stop_center()
    assert c.over_stop(sx, sy) and not c.over_stop(sx - 40, sy) and c.inside(sx - 40, sy)
    ov.update(c, dict(state="stopped", mode="dry-run"))
    assert c.text == "Parado por você" and not c.over_stop(sx, sy)


def test_on_windows_the_bar_runs_on_the_extensions_own_python(tmp_path, monkeypatch):
    import sys

    from freefall.desktop import overlay

    (tmp_path / "runtime" / "bin").mkdir(parents=True)
    (tmp_path / "runtime" / "overlay").mkdir()
    client = str(tmp_path / "runtime" / "bin" / "freefall-windows.exe")
    monkeypatch.setattr(overlay.sys, "platform", "win32")
    monkeypatch.delenv(overlay.PYTHON_ENV, raising=False)
    said = []
    assert overlay.setup(client, True, said.append) == (None, None) and "no overlay script" in said[-1]
    script = tmp_path / "runtime" / "overlay" / "freefall_overlay_win.py"
    script.write_text("")
    assert overlay.setup(client, True, said.append) == (sys.executable, str(script))
    assert overlay.setup(client, False, said.append) == (None, None) and "off by the user" in said[-1]
    # Nothing is exported for the client: the Windows client has its own dialog.
    assert overlay.PYTHON_ENV not in overlay.os.environ


def test_windows_folders_come_from_windows_or_onedrive(tmp_path, monkeypatch):
    import sys

    from freefall.desktop import files
    from freefall.desktop.files import Files

    (tmp_path / "Downloads").mkdir()
    (tmp_path / "OneDrive" / "Documentos").mkdir(parents=True)
    f = Files(tmp_path, platform="win32")
    monkeypatch.setattr(files, "windows_known_folder", lambda key: None)
    assert f.folder("downloads") == tmp_path / "Downloads"
    assert f.folder("documentos") == tmp_path / "OneDrive" / "Documentos"
    # Windows' own answer wins when it is inside the home folder, and is
    # ignored when it points somewhere else.
    (tmp_path / "OneDrive" / "Área de Trabalho").mkdir()
    monkeypatch.setattr(files, "windows_known_folder", lambda key: tmp_path / "OneDrive" / "Área de Trabalho")
    assert f.folder("desktop") == tmp_path / "OneDrive" / "Área de Trabalho"
    monkeypatch.setattr(files, "windows_known_folder", lambda key: tmp_path.parent)
    assert f.folder("downloads") == tmp_path / "Downloads"
    if sys.platform == "win32":
        from pathlib import Path

        monkeypatch.undo()
        found = files.windows_known_folder("downloads")
        assert found is not None and found.is_dir()
        assert Files(Path.home()).folder("downloads").is_dir()
    else:
        monkeypatch.undo()
        assert files.windows_known_folder("downloads") is None
