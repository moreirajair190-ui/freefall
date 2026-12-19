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
