"""Freefall for Claude Desktop, end to end on any OS: the tools, the brain
(no model, no key) on a loopback port, and a client process.

Most tests run tests/desktop_fake_client.py as the client: it speaks the
protocol like `freefall-windows --fake --stay` and can also serve an element
table, answer confirmations and press Esc twice. One test runs the real Rust
client with its fake backends when it is built (clients/target/...).
Nothing on this machine is captured or touched.
"""

import asyncio
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from websockets.asyncio.server import serve as listen

from freefall.config import Config
from freefall.desktop.apps_win import Apps
from freefall.desktop.server import Desktop, app_or_none, explain, line_failed, pick_fixture_elements
from freefall.desktop.settings import Settings
from freefall.desktop.supervisor import Supervisor
from freefall.server import Hub

from brain_host import as_brain_host
from test_elements import FIELD, SEARCH, SEND

ROOT = Path(__file__).resolve().parents[1]
FAKE_CLIENT = [sys.executable, str(ROOT / "tests" / "desktop_fake_client.py")]
ELEMENTS = [FIELD, SEARCH, SEND]
ALL_ON = Settings(allow_actions=True, allow_drive=True, confirmations=True)
TOKEN = "t" * 64


@pytest.fixture(autouse=True)
def _windows_brain(monkeypatch):
    # The clients here say platform "windows": the brain reads key names as on Windows.
    as_brain_host(monkeypatch, "windows")


def text_of(content) -> dict:
    """The JSON at the start of a tool's first text block."""
    first = content[0].text.split("\n", 1)[0]
    return json.loads(first)


def images(content) -> int:
    return sum(1 for c in content if getattr(c, "type", "") == "image")


@asynccontextmanager
async def desktop(
    tmp_path, settings=ALL_ON, client=None, elements=ELEMENTS, approve=False, table_ms=0, crash_on=None, **sup_kw
):
    """A brain on a loopback port, a supervisor and the tools, like
    `freefall desktop` builds them, with the fake client."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), str(ROOT / "tests"), env.get("PYTHONPATH", "")])
    env["FAKE_CLIENT_ELEMENTS"] = json.dumps(elements)
    env["FAKE_CLIENT_ESC"] = str(tmp_path / "esc")
    env["FAKE_CLIENT_RECORD"] = str(tmp_path / "record.txt")
    if approve:
        env["FAKE_CLIENT_CONFIRM"] = "approve"
    env["FAKE_CLIENT_TABLE_MS"] = str(table_ms)
    if crash_on:
        env["FAKE_CLIENT_CRASH_ON"] = crash_on
    cfg = Config(provider="fake:demo", decider="local", stt="off")
    cfg.confirmations = settings.confirmations
    hub = Hub(cfg, owner_token=TOKEN)
    resumes = sup_kw.pop("resumes", [])

    async def confirm_resume():
        return resumes.pop(0) if resumes else False

    sup = Supervisor(
        hub,
        client or FAKE_CLIENT,
        fake=True,
        frame_ms=sup_kw.pop("frame_ms", 100),
        env=env,
        confirm_resume=confirm_resume,
        owner_token=TOKEN,
        log=lambda line: None,
        **sup_kw,
    )
    d = Desktop(settings, sup, Apps(None, platform="linux"))
    async with listen(hub.websocket, "127.0.0.1", 0, max_size=8 << 20, origins=[None]) as server:
        sup.brain_url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/session"
        try:
            yield d
        finally:
            await sup.close()


def recorded(tmp_path) -> list[str]:
    path = tmp_path / "record.txt"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def test_result_lines_that_did_not_run_as_written():
    assert not line_failed("click 4 6 (ok)")
    assert not line_failed("click 4 6 (ok, simulated)")
    assert line_failed('type "rm -rf /" (denied: dangerous text)')
    assert line_failed("press #3 (error: stale_target)")
    assert line_failed("press ctrl+s (skipped: an earlier line was refused)")


def test_look_starts_the_client_in_dry_run_and_shows_the_full_screen(tmp_path):
    async def run():
        async with desktop(tmp_path) as d:
            assert (await d.status())["client"] == "stopped", "nothing runs before the first call"
            seen = await d.look()
            info = text_of(seen)
            assert info["mode"] == "dry-run" and info["target"] is None
            assert info["elements"] == 0 and images(seen) == 1, "full screen: always the picture"
            assert info["size"] == [128, 96]
            status = await d.status()
            assert status["client"] == "running" and status["mode"] == "dry-run"
            assert any(line.startswith("staying:") for line in status["client_log"]), status["client_log"]
            assert status["allowed_modes"] == ["dry-run", "background", "drive"]

    asyncio.run(run())


def test_an_app_scope_lists_elements_and_acts_by_element(tmp_path):
    async def run():
        async with desktop(tmp_path) as d:
            seen = await d.target("FixtureApp", "background")
            info = text_of(seen)
            assert info["target"] == "FixtureApp" and info["mode"] == "background"
            assert info["elements"] == 3 and images(seen) == 0, "elements are enough: no picture in auto"
            assert '#2 button "Search"' in seen[0].text or "#2" in seen[0].text
            out = await d.act(['type #1 "Jev"', "press #2"])
            info = text_of(out)
            assert [line_failed(r) for r in info["results"]] == [False, False], info
            assert recorded(tmp_path) == ['type #1 "Jev"', "press #2"]
            assert "not_run" not in info and images(out) == 0
            # Ask for the picture when wanted.
            assert images(await d.look(image=True)) == 1

    asyncio.run(run())


def test_the_first_look_waits_for_a_late_element_table(tmp_path):
    """Seen on the CI runners: the first look after the client started came
    before its first table, so the app showed no elements and #N lines failed."""

    async def run():
        async with desktop(tmp_path, table_ms=600) as d:
            info = text_of(await d.target("FixtureApp", "background"))
            assert info["elements"] == 3, info
            out = text_of(await d.act(['type #1 "x"']))
            assert not line_failed(out["results"][0]), out

    asyncio.run(run())


def test_an_invalid_line_runs_nothing_and_says_which_and_why(tmp_path):
    async def run():
        async with desktop(tmp_path) as d:
            await d.target("FixtureApp", "background")
            out = text_of(await d.act(["click 4 6", "press #7", "hello there"]))
            assert out["error"].startswith("nothing ran")
            assert [(e["line"], e["error"]) for e in out["lines"]] == [
                (2, "no element #7 in the table"),
                (3, "not a command (blank, a comment or prose)"),
            ]
            assert recorded(tmp_path) == []

    asyncio.run(run())


def test_press_by_element_on_the_full_screen_says_there_is_no_table(tmp_path):
    """The `press #1` failure seen on Windows on 18/12/2026, explained: a
    full-screen session has no element table, so element lines are refused."""

    async def run():
        async with desktop(tmp_path) as d:
            out = text_of(await d.act(["press #1"]))
            assert out["lines"] == [dict(line=1, text="press #1", error="no element table this turn; use coordinates")]

    asyncio.run(run())


def test_the_gate_denies_and_the_batch_stops_there(tmp_path):
    async def run():
        async with desktop(tmp_path) as d:
            await d.target("FixtureApp", "background")
            out = await d.act(['type #1 "ok"', 'type "rm -rf /"', "press #2"])
            info = text_of(out)
            assert not line_failed(info["results"][0])
            assert "denied" in info["results"][1]
            assert info["not_run"] == [dict(line=3, text="press #2")]
            assert recorded(tmp_path) == ['type #1 "ok"']
            assert images(out) == 1, "something did not run as written: show the screen"

    asyncio.run(run())


@pytest.mark.parametrize("approve", [False, True])
def test_a_send_button_asks_first(tmp_path, approve):
    async def run():
        async with desktop(tmp_path, approve=approve) as d:
            await d.target("FixtureApp", "background")
            info = text_of(await d.act(["press #3"]))
            if approve:
                assert not line_failed(info["results"][0]) and recorded(tmp_path) == ["press #3"]
            else:
                assert "denied" in info["results"][0] and recorded(tmp_path) == []

    asyncio.run(run())


def test_dry_run_plans_and_touches_nothing(tmp_path):
    async def run():
        async with desktop(tmp_path) as d:
            await d.target("FixtureApp", "dry-run")
            info = text_of(await d.act(["press #2", "click 10 10"]))
            assert not any(line_failed(r) for r in info["results"]), info
            assert "nothing on the computer was touched" in info["simulated"]
            assert recorded(tmp_path) == []

    asyncio.run(run())


def test_modes_above_the_users_switches_are_refused(tmp_path):
    async def run():
        async with desktop(tmp_path, settings=Settings()) as d:
            out = text_of(await d.target("FixtureApp", "background"))
            assert "Permitir ações reais" in out["error"]
            out = text_of(await d.target(None, "drive"))
            assert "Permitir mouse e teclado reais" in out["error"]
            assert (await d.status())["client"] == "stopped", "a refused mode starts nothing"
            # Background needs an app: the full screen has no app to act in.
        async with desktop(tmp_path) as d:
            out = text_of(await d.target(None, "background"))
            assert "one app" in out["error"]

    asyncio.run(run())


def test_drive_acts_on_the_full_screen_with_the_users_consent(tmp_path):
    async def run():
        async with desktop(tmp_path) as d:
            info = text_of(await d.target(None, "drive"))
            assert info["mode"] == "drive" and info["target"] is None
            out = text_of(await d.act(["click 10 10", "press ctrl+s"]))
            assert not any(line_failed(r) for r in out["results"]), out
            assert recorded(tmp_path) == ["click 10 10", "press ctrl+s"]
            assert "--drive-consent" in d.sup.args(d.sup.scope)

    asyncio.run(run())


def test_the_brain_serves_only_its_own_client(tmp_path):
    """Another program on the computer cannot open a session on this brain."""
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed

    async def run():
        async with desktop(tmp_path) as d:
            await d.look()
            async with connect(d.sup.brain_url) as ws:
                await ws.send(json.dumps(dict(type="session.create", data=dict(mode="drive", drive_consent=True))))
                with pytest.raises(ConnectionClosed) as closed:
                    await asyncio.wait_for(ws.recv(), 3)
                assert "serves only the app that started it" in str(closed.value)
            assert len(d.sup.hub.sessions) == 1

    asyncio.run(run())


def test_switching_scope_restarts_the_client(tmp_path):
    async def run():
        async with desktop(tmp_path) as d:
            await d.target("FixtureApp", "background")
            first = d.sup.proc.pid
            await d.look()
            assert d.sup.proc.pid == first, "the same scope keeps the client"
            info = text_of(await d.target(None, "dry-run"))
            assert info["target"] is None and d.sup.proc.pid != first
            assert len(d.sup.hub.sessions) == 1

    asyncio.run(run())


def test_esc_twice_halts_until_the_user_approves_a_resume(tmp_path):
    async def run():
        async with desktop(tmp_path, resumes=[False, True]) as d:
            await d.target("FixtureApp", "background")
            (tmp_path / "esc").touch()
            for _ in range(100):
                if d.sup.halted:
                    break
                await asyncio.sleep(0.05)
            assert d.sup.halted
            (tmp_path / "esc").unlink()
            for call in (d.act(["press #2"]), d.look()):
                assert "parado pelo usuário" in text_of(await call)["error"]
            assert (await d.status())["halted"] is True
            # The dialog said no: still halted.
            assert "parado pelo usuário" in text_of(await d.target("FixtureApp", "background"))["error"]
            # Yes: back in control, in the mode asked for.
            info = text_of(await d.target("FixtureApp", "background"))
            assert info["mode"] == "background" and not d.sup.halted
            assert recorded(tmp_path) == []

    asyncio.run(run())


def test_stop_goes_back_to_dry_run(tmp_path):
    async def run():
        async with desktop(tmp_path) as d:
            await d.target("FixtureApp", "background")
            out = await d.stop()
            assert out["mode"] == "dry-run" and (await d.status())["client"] == "stopped"
            info = text_of(await d.look())
            assert info["mode"] == "dry-run" and info["target"] == "FixtureApp"

    asyncio.run(run())


def test_the_client_stops_when_idle(tmp_path):
    async def run():
        async with desktop(tmp_path, idle_s=0.4) as d:
            await d.look()
            assert d.sup.running
            for _ in range(60):
                if not d.sup.running:
                    break
                await asyncio.sleep(0.05)
            assert not d.sup.running and not d.sup.hub.sessions
            assert text_of(await d.look())["mode"] == "dry-run", "the next call starts it again"

    asyncio.run(run())


def test_a_client_that_fails_to_start_says_why(tmp_path):
    async def run():
        broken = [sys.executable, "-c", "import sys; print('no display', file=sys.stderr); sys.exit(2)"]
        async with desktop(tmp_path, client=broken) as d:
            out = text_of(await d.look())
            assert "exited with code 2" in out["error"] and "no display" in out["error"]
            assert "no display" in (await d.status())["last_error"]

    asyncio.run(run())


def test_a_client_that_dies_mid_batch_is_reported_plainly(tmp_path):
    """Seen on Windows: the client ended on a capture error mid-act and the
    tool answered with a raw websocket error."""

    async def run():
        async with desktop(tmp_path, crash_on="press #2") as d:
            await d.target("FixtureApp", "background")
            out = text_of(await d.act(['type #1 "x"', "press #2"]))
            assert out["error"].startswith("the client stopped during this batch: capture: window item"), out
            assert "look before acting again" in out["error"]
            assert text_of(await d.look())["target"] == "FixtureApp", "the next call starts it again"

    asyncio.run(run())


def test_selftest_reports_capture(tmp_path):
    async def run():
        async with desktop(tmp_path) as d:
            report = await d.selftest()
            assert report["result"] == "ok" and report["capture"]["ok"]
            assert report["test_app"].startswith("not packaged")
            assert not d.sup.running, "the self-test leaves nothing running"

    asyncio.run(run())


def test_the_fixture_elements_are_found_by_role_and_label():
    lines = [
        '#1 text "Name" @46,26',
        '#2 field "Name" @250,25',
        '#3 text "Password" @46,66',
        '#4 button "Press me" @170,127',
    ]
    assert pick_fixture_elements(lines) == (2, 4)
    assert pick_fixture_elements(['#1 button "Other" @1,1']) == (None, None)
    assert pick_fixture_elements([]) == (None, None)


FIXTURE_ELEMENTS = [
    dict(n=1, role="text", title="Name", x=4, y=10, w=30, h=16),
    dict(n=2, role="field", title="Name", x=40, y=10, w=80, h=16),
    dict(n=3, role="button", title="Press me", x=40, y=60, w=40, h=16),
]


def fake_fixture(tmp_path, pressed: bool) -> str:
    """A stand-in for freefall-fixture: says ready, then (if `pressed`)
    reports the press the self-test asks for."""
    script = tmp_path / "fixture.py"
    script.write_text(
        "import sys, time\n"
        "print('ready pid=1', flush=True)\n"
        + ("time.sleep(1); print('pressed name=freefall-selftest', flush=True)\n" if pressed else "")
        + "time.sleep(30)\n"
    )
    launcher = tmp_path / ("fixture.cmd" if sys.platform == "win32" else "fixture")
    if sys.platform == "win32":
        launcher.write_text(f'@"{sys.executable}" "{script}"\n')
    else:
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}"\n')
        launcher.chmod(0o755)
    return str(launcher)


@pytest.mark.parametrize("acting", [False, True])
def test_selftest_with_the_test_app(tmp_path, acting):
    settings = ALL_ON if acting else Settings()

    async def run():
        async with desktop(tmp_path, settings=settings, elements=FIXTURE_ELEMENTS) as d:
            d.sup.fixture = lambda: fake_fixture(tmp_path, pressed=True)
            report = await d.selftest()
            app = report["test_app"]
            assert report["result"] == "ok", report
            assert app["elements"] == 3 and app["password_hidden"]
            if acting:
                assert app["input"] == "ok" and recorded(tmp_path) == ['type #2 "freefall-selftest"', "press #3"]
            else:
                assert "Permitir ações reais" in app["input"] and recorded(tmp_path) == []
            assert not d.sup.running

    asyncio.run(run())


def test_selftest_fails_when_the_test_app_never_sees_the_input(tmp_path):
    async def run():
        async with desktop(tmp_path, elements=FIXTURE_ELEMENTS) as d:
            d.sup.fixture = lambda: fake_fixture(tmp_path, pressed=False)
            report = await d.selftest()
            assert report["result"] == "failed" and "not seen" in report["test_app"]["input"]

    asyncio.run(run())


def test_none_as_a_word_means_the_full_screen(tmp_path):
    # The tool says "none for the full screen"; Claude sent the word (seen 19/12/2026).
    assert app_or_none("none") is None and app_or_none(" Tela  inteira ") is None and app_or_none("") is None
    assert app_or_none(None) is None and app_or_none("xed") == "xed"

    async def run():
        async with desktop(tmp_path) as d:
            out = await d.target("none", "drive")
            assert text_of(out)["scope"] == "full screen, drive"

    asyncio.run(run())


def test_a_target_that_fails_to_start_does_not_stay_as_the_scope(tmp_path):
    client = tmp_path / "broken.py"
    client.write_text(
        "import sys\n"
        "if '--private' in sys.argv:\n"
        "    print('error: background mode acts through the buttons and fields (AT-SPI), "
        "which cannot be reached: no bus', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "sys.argv[0] = " + repr(FAKE_CLIENT[1]) + "\n"
        "exec(compile(open(sys.argv[0]).read(), sys.argv[0], 'exec'))\n"
    )

    async def run():
        async with desktop(tmp_path, client=[sys.executable, str(client)]) as d:
            d._bind = lambda app: asyncio.sleep(0, result=app)
            out = text_of(await d.target("xed", "background"))
            assert "AT-SPI" in out["error"] and "freefall_selftest" in out["error"] and "drive" in out["error"]
            # The failed scope is gone: status and the next look are back on the full screen, in Teste.
            status = await d.status()
            assert status["mode"] == "dry-run" and "background" not in status["scope"]
            assert text_of(await d.look())["scope"] == "full screen, dry-run"

    asyncio.run(run())


def test_failures_come_with_what_to_do():
    assert 'mode="drive"' in explain("Private mode needs the AT-SPI bus: x", "background")
    assert 'mode="drive"' not in explain("accessibility is off", "drive")
    assert "close Claude Desktop" in explain("no graphical session (DISPLAY or WAYLAND_DISPLAY is not set)", "dry-run")
    assert explain("opened Xed, but no window of it appeared within 15 s", "drive").endswith("15 s")


def test_selftest_reports_the_session_and_gives_advice(tmp_path):
    async def run():
        async with desktop(tmp_path, elements=FIXTURE_ELEMENTS) as d:

            async def doctor():
                return dict(display="x11", x11=dict(ok=True, windows=3), accessibility=dict(ok=False, error="no bus"))

            d.sup.doctor = doctor
            d.sup.fixture = lambda: fake_fixture(tmp_path, pressed=True)
            report = await d.selftest()
            assert report["capture"]["ok"] and report["result"] == "failed"
            assert report["session"]["accessibility"]["error"] == "no bus"
            assert "accessibility" in report["test_app"] and "at-spi2-core" in report["advice"][0]

            async def healthy():
                return dict(display="x11", x11=dict(ok=True, windows=3), accessibility=dict(ok=True, apps=4))

            d.sup.doctor = healthy
            report = await d.selftest()
            assert report["result"] == "ok" and "advice" not in report and report["test_app"]["ok"], report

    asyncio.run(run())


def test_write_saves_a_new_text_file_and_needs_the_users_switch(tmp_path):
    from freefall.desktop.files import Files

    home = tmp_path / "home"
    (home / "Documentos").mkdir(parents=True)

    async def run():
        async with desktop(tmp_path) as d:
            d.files = Files(home, platform="linux")
            done = await d.write_file("resumo.md", "ação, coração, é, ç.")
            assert done["saved"] == str(home / "Documentos" / "resumo.md")
            assert (home / "Documentos" / "resumo.md").read_text(encoding="utf-8") == "ação, coração, é, ç.\n"
            again = await d.write_file("resumo.md", "outro")
            assert again["saved"].endswith("resumo (2).md") and "left as it is" in again["note"]
            assert (home / "Documentos" / "resumo.md").read_text(encoding="utf-8").startswith("ação")
            for bad in (
                "nota.sh",
                ".config/x.txt",
                "../fora.txt",
                "/etc/x.txt",
                "pasta-que-nao-existe/x.txt",
                "a.html",
            ):
                assert "error" in await d.write_file(bad, "x"), bad
            assert (await d.write_file("sem-extensao", "x"))["saved"].endswith("sem-extensao.txt")
        async with desktop(tmp_path, settings=Settings()) as d:
            d.files = Files(home, platform="linux")
            refused = await d.write_file("x.txt", "x")
            assert "Permitir ações reais" in refused["error"] and not (home / "Documentos" / "x.txt").exists()

    asyncio.run(run())


def test_the_first_look_of_an_app_waits_for_its_window_to_draw(tmp_path):
    # xed on Linux Mint: black picture and no elements on the first look (19/12/2026).
    async def run():
        async with desktop(tmp_path) as d:
            d._bind = lambda app: asyncio.sleep(0, result=app)
            calls = 0
            real = None

            async def late(method, **kw):
                nonlocal calls
                data = await real(method, **kw)
                if method == "look":
                    calls += 1
                    if calls < 3:
                        data = dict(data, elements=[])
                return data

            s = await d.sup.ensure(d.scope.__class__("xed", "dry-run"))
            real, s.call = s.call, late
            out = text_of(await d.target("xed", "dry-run"))
            assert calls == 3 and out["elements"] == 3 and "elements_note" not in out

    asyncio.run(run())


def test_read_takes_a_link_and_needs_the_users_switch(tmp_path):
    async def run():
        async with desktop(tmp_path) as d:
            d.files.read_url = lambda url, fetch=None, pages=None: dict(
                kind="text", name="Hipocrática", text="# Olá", format="web", url=url
            )
            out = await d.read_file("https://hipocratica.com.br")
            assert text_of(out)["url"] == "https://hipocratica.com.br" and out[1].text == "# Olá"
            # A bare site name is a link too.
            assert text_of(await d.read_file("hipocratica.com.br"))["url"] == "https://hipocratica.com.br"
        async with desktop(tmp_path, settings=Settings()) as d:
            d.files.read_url = lambda *a, **k: pytest.fail("must not fetch")
            assert "Permitir ações reais" in text_of(await d.read_file("https://hipocratica.com.br"))["error"]

    asyncio.run(run())


# --- the real Rust client, when built --------------------------------------


def rust_client() -> Path | None:
    name = "freefall-windows.exe" if sys.platform == "win32" else "freefall-windows"
    env = os.environ.get("FREEFALL_TEST_CLIENT")
    for p in [env] if env else [ROOT / "clients/target/release" / name, ROOT / "clients/target/debug" / name]:
        if p and Path(p).exists():
            return Path(p)
    return None


def test_the_rust_client_stays_and_runs_dry_run_commands(tmp_path):
    client = rust_client()
    if client is None:
        pytest.skip("build the client first: cargo build -p freefall-windows (in clients/)")

    async def run():
        async with desktop(tmp_path, client=[str(client)], frame_ms=100) as d:
            seen = await d.look()
            info = text_of(seen)
            assert info["size"] == [1280, 800] and images(seen) == 1
            out = text_of(await d.act(["click 100 100", 'type "teste"']))
            assert not any(line_failed(r) for r in out["results"]) and out["simulated"], out
            out = text_of(await d.act(["press #1"]))
            assert "no element table" in out["lines"][0]["error"]
            assert any(line.startswith("staying:") for line in d.sup.output)

    asyncio.run(run())


# --- the MCP stream ----------------------------------------------------------


def test_the_stdio_stream_carries_only_json_rpc(tmp_path):
    """`freefall desktop` as Claude Desktop starts it: every byte on stdout
    is a JSON-RPC message, even with the brain and the client printing."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), str(ROOT / "tests"), env.get("PYTHONPATH", "")])
    env["FREEFALL_DESKTOP_LOG_DIR"] = str(tmp_path / "logs")
    env["FAKE_CLIENT_ELEMENTS"] = "[]"
    messages = [
        dict(
            jsonrpc="2.0",
            id=1,
            method="initialize",
            params=dict(protocolVersion="2025-06-18", capabilities={}, clientInfo=dict(name="test", version="1")),
        ),
        dict(jsonrpc="2.0", method="notifications/initialized"),
        dict(jsonrpc="2.0", id=2, method="tools/list"),
        dict(jsonrpc="2.0", id=3, method="tools/call", params=dict(name="freefall_look", arguments={})),
        dict(jsonrpc="2.0", id=4, method="tools/call", params=dict(name="freefall_status", arguments={})),
    ]
    script = (
        "import sys; sys.argv[0] = 'freefall'; from freefall.cli import main; "
        "sys.exit(main(['desktop', '--fake', '--frame-ms', '100', '--client', sys.argv[1]]))"
    )
    # A one-word launcher for the fake client (supervisor runs [path]).
    launcher = tmp_path / ("fake-client.cmd" if sys.platform == "win32" else "fake-client")
    if sys.platform == "win32":
        launcher.write_text(f'@"{sys.executable}" "{FAKE_CLIENT[1]}" %*\n')
    else:
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_CLIENT[1]}" "$@"\n')
        launcher.chmod(0o755)
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(launcher)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=tmp_path,
    )
    replies = {}
    try:
        for m in messages:
            proc.stdin.write((json.dumps(m) + "\n").encode())
            proc.stdin.flush()
            if "id" not in m:
                continue
            while m["id"] not in replies:
                raw = proc.stdout.readline()
                assert raw, proc.stderr.read().decode()[-2000:]
                reply = json.loads(raw)  # anything else on stdout fails here
                assert reply.get("jsonrpc") == "2.0", raw
                if "id" in reply:
                    replies[reply["id"]] = reply
        proc.stdin.close()
        rest = proc.stdout.read()
        assert proc.wait(timeout=20) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
    for raw in rest.splitlines():
        assert json.loads(raw).get("jsonrpc") == "2.0", raw
    init = replies[1]["result"]
    assert "freefall_act" in init["instructions"] or "Freefall" in init["instructions"]
    tools = {t["name"]: t for t in replies[2]["result"]["tools"]}
    assert sorted(tools) == sorted(
        [
            "freefall_status",
            "freefall_look",
            "freefall_apps",
            "freefall_target",
            "freefall_act",
            "freefall_stop",
            "freefall_selftest",
            "freefall_open",
            "freefall_files",
            "freefall_read",
            "freefall_write",
        ]
    )
    assert tools["freefall_look"]["annotations"]["readOnlyHint"] is True
    assert tools["freefall_act"]["annotations"]["destructiveHint"] is True
    look = replies[3]["result"]
    assert not look.get("isError"), look
    kinds = [c["type"] for c in look["content"]]
    assert kinds == ["text", "image"], kinds
    log = (tmp_path / "logs" / "freefall-desktop.log").read_text(encoding="utf-8")
    assert "brain listening on ws://127.0.0.1:" in log and "client: staying" in log
