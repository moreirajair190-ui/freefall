"""The client's arguments and life cycle in Freefall for Claude Desktop, and
the extension's switches. No client runs here except where said."""

import asyncio
import os
import sys

import pytest

from freefall.desktop.settings import Settings
from freefall.desktop.supervisor import (
    RESUME_QUESTION,
    STOPPED_LINE,
    ClientFailed,
    Halted,
    Scope,
    Supervisor,
    ask_with_client_dialog,
    client_name,
    client_path,
)


class NoHub:
    sessions = set()


def sup(**kw):
    s = Supervisor(NoHub(), ["C:\\ext\\runtime\\bin\\freefall-windows.exe"], log=lambda line: None, **kw)
    s.brain_url = "ws://127.0.0.1:50123/v1/session"
    return s


def test_real_runs_accept_the_local_brain_and_never_ask_in_a_terminal():
    argv = sup().args(Scope("notepad", "background"))
    assert argv == [
        "C:\\ext\\runtime\\bin\\freefall-windows.exe",
        "--stay",
        "--brain",
        "ws://127.0.0.1:50123/v1/session",
        "--mode",
        "background",
        "--frame-ms",
        "400",
        "--private",
        "notepad",
        "--yes",
        "--confirm",
        "ask",
    ]


def test_full_screen_and_drive_and_confirmations():
    argv = sup().args(Scope(None, "drive"))
    assert "--private" not in argv
    assert argv[-4:] == ["--yes", "--confirm", "ask", "--drive-consent"]
    assert "--drive-consent" not in sup().args(Scope(None, "dry-run"))
    assert "--confirm" not in sup(client_confirms=False).args(Scope())
    fake = sup(fake=True, frame_ms=100).args(Scope("FixtureApp", "dry-run"))
    assert "--fake" in fake and "--yes" not in fake and fake[fake.index("--frame-ms") + 1] == "100"


def test_the_owner_token_goes_to_the_client_environment_only():
    s = sup(owner_token="k" * 64, env={"PATH": "/bin"})
    env = s.child_env()
    assert env["FREEFALL_OWNER_TOKEN"] == "k" * 64
    assert env["FREEFALL_OWNER_BRAIN"] == s.brain_url and env["PATH"] == "/bin"
    assert not any("k" * 64 in arg for arg in s.args(Scope(None, "drive"))), "never on the command line"
    assert sup(env={"A": "1"}).child_env() == {"A": "1"}


def test_no_arguments_before_the_brain_listens():
    s = Supervisor(NoHub(), ["client"], log=lambda line: None)
    with pytest.raises(ClientFailed):
        s.args(Scope())


def test_a_halted_supervisor_starts_nothing_until_resumed():
    answers = [False, True]

    async def ask():
        return answers.pop(0)

    async def run():
        s = sup(confirm_resume=ask)
        s.halted = True
        with pytest.raises(Halted) as e:
            await s.ensure(Scope())
        assert "parado pelo usuário" in str(e.value)
        assert await s.resume() is False and s.halted
        assert await s.resume() is True and not s.halted
        assert await s.resume() is True, "nothing to resume: no question"

    asyncio.run(run())


def test_the_stopped_line_halts():
    async def run():
        s = sup()
        reader = asyncio.StreamReader()
        reader.feed_data(b"session s_1 with freefall/0.2\r\n" + STOPPED_LINE.encode() + b"\n")
        reader.feed_eof()
        await s._read(reader, s.output, watch=True)
        assert s.halted and list(s.output)[-1] == STOPPED_LINE
        # The same words on stderr are not the client's stop.
        s2 = sup()
        err = asyncio.StreamReader()
        err.feed_data(STOPPED_LINE.encode() + b"\n")
        err.feed_eof()
        await s2._read(err, s2.errors, watch=False)
        assert not s2.halted

    asyncio.run(run())


def test_the_resume_dialog_is_only_on_windows():
    if sys.platform == "win32":
        pytest.skip("off Windows only")
    assert asyncio.run(ask_with_client_dialog(["client"], RESUME_QUESTION)) is False


def test_the_linux_client_is_found_next_to_the_standalone_python(monkeypatch, tmp_path):
    """build-mcpb.sh: runtime/brain/python/bin/python3 and runtime/bin/freefall-linux."""
    monkeypatch.delenv("FREEFALL_DESKTOP_CLIENT", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    (tmp_path / "runtime" / "bin").mkdir(parents=True)
    (tmp_path / "runtime" / "bin" / "freefall-linux").write_text("")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "runtime" / "brain" / "python" / "bin" / "python3"))
    assert client_path()[0] == str(tmp_path / "runtime" / "bin" / "freefall-linux")
    assert client_name("linux") == "freefall-linux" and client_name("win32") == "freefall-windows.exe"


def test_the_client_is_found_in_the_runtime(monkeypatch, tmp_path):
    """build-mcpb.ps1: runtime/brain/python/python.exe and runtime/bin/."""
    monkeypatch.delenv("FREEFALL_DESKTOP_CLIENT", raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "runtime" / "brain" / "python" / "python"))
    name = client_name()
    assert client_path()[0] == str(tmp_path / "runtime" / "bin" / name)
    monkeypatch.setenv("FREEFALL_DESKTOP_CLIENT", "/x/client")
    assert client_path() == [os.path.normpath("/x/client")]
    assert client_path("/y/other")[0].endswith("other")


@pytest.mark.parametrize(
    "env, modes, confirmations",
    [
        ({}, ["dry-run"], True),
        ({"FREEFALL_DESKTOP_ALLOW_ACTIONS": "true"}, ["dry-run", "background"], True),
        ({"FREEFALL_DESKTOP_ALLOW_DRIVE": "1"}, ["dry-run", "drive"], True),
        ({"FREEFALL_DESKTOP_CONFIRMATIONS": "false"}, ["dry-run"], False),
        ({"FREEFALL_DESKTOP_CONFIRMATIONS": "maybe"}, ["dry-run"], True),
        ({"FREEFALL_DESKTOP_ALLOW_ACTIONS": "${user_config.allow_actions}"}, ["dry-run"], True),
    ],
)
def test_switches_from_the_environment_fail_closed(env, modes, confirmations):
    """Anything unreadable (a placeholder Claude Desktop did not fill in)
    keeps actions off and confirmations on."""
    s = Settings.from_env(env)
    assert s.allowed_modes() == modes and s.confirmations is confirmations


def test_refusals_name_the_switch():
    s = Settings()
    assert s.refusal("dry-run") is None
    assert "Permitir ações reais" in s.refusal("background")
    assert "Permitir mouse e teclado reais" in s.refusal("drive")
    assert "unknown mode" in s.refusal("turbo")
    assert Settings(allow_actions=True).refusal("background") is None
