"""The brain's side of Freefall for Claude Desktop: the `look` operation and
an invalid `act` batch that names its line (the `press #1` failure seen on
Windows, where a full-screen session has no element table).

No TCP, no model calls, no OS input: the test plays the client.
"""

import asyncio

import pytest

from brain_host import as_brain_host
from test_elements import FIELD, SEND, W, H, payload
from test_server import client, send


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    as_brain_host(monkeypatch, "macos")


def test_look_returns_the_frame_and_the_element_lines_of_the_target_app():
    async def run():
        async with client(target_app="FixtureApp") as (ws, s):
            await send(ws, "ax.elements", **payload(FIELD, SEND))
            await asyncio.sleep(0.05)
            seen = await s.call("look")
            assert seen["jpeg"] and seen["seq"] == 17
            assert (seen["width"], seen["height"]) == (W, H)
            assert seen["target"] == "FixtureApp" and seen["mode"] == "dry-run"
            assert seen["elements"][0].startswith("#1 ") and "Search" in seen["elements"][0]
            assert any(line.startswith("#3 ") and "Send" in line for line in seen["elements"])
            assert seen["truncated"] is False

    asyncio.run(run())


def test_look_without_a_target_app_has_no_elements():
    async def run():
        async with client() as (ws, s):
            seen = await s.call("look")
            assert seen["target"] is None and seen["elements"] == []
            # observe is unchanged: no element lines in it.
            assert "elements" not in await s.call("observe")

    asyncio.run(run())


def test_an_invalid_batch_names_its_line_and_why():
    """`press #1` on a full screen session (no element table) used to come
    back as a bare "invalid command batch" (seen on Windows, 18/12/2026)."""

    async def run():
        async with client() as (ws, s):
            with pytest.raises(ValueError) as e:
                await s.call("act", lines=["click 4 6", "press #1"])
            message = str(e.value)
            assert message.startswith("invalid command batch")
            assert "line 2" in message and "press #1" in message
            assert "no element table" in message
            with pytest.raises(ValueError, match="line 1 .*not a command"):
                await s.call("act", lines=["hello there"])

    asyncio.run(run())
