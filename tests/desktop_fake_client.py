"""A stand-in for `freefall-windows --fake --stay` in the desktop tests.

It speaks the same protocol and prints the same lines as the Rust client
(clients/core/src/runner.rs), and adds what the Rust fakes do not have: an
element table for the target app, a choice of how confirmations are
answered, and Esc twice on demand. Controlled by environment variables:

FAKE_CLIENT_ELEMENTS  JSON list of elements sent with every frame (with --private)
FAKE_CLIENT_CONFIRM   "approve" to approve confirmations (default: deny, as a headless client)
FAKE_CLIENT_ESC       a path: when that file exists, act as if Esc was pressed twice
FAKE_CLIENT_RECORD    a path: every command line received is appended there
FAKE_CLIENT_TABLE_MS  delay the first element table this long (a slow machine)
FAKE_CLIENT_CRASH_ON  a command line: on receiving it, fail like a capture error and exit

Like the Rust client, it proves FREEFALL_OWNER_TOKEN when FREEFALL_OWNER_BRAIN
names the brain it connects to.
"""

import asyncio
import json
import os
import sys
import time
from io import BytesIO
from pathlib import Path

from PIL import Image
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

import secrets

from freefall.server import OWNER_APP_ROLE, owner_proof
from freefall.server.session import HEADER

W, H = 128, 96
READY = "staying: first frame sent, waiting for commands"
ENDED = "stay ended: "


class Esc(Exception):
    """Esc pressed twice."""


def jpeg(color):
    buf = BytesIO()
    Image.new("RGB", (W, H), color).save(buf, "JPEG")
    return buf.getvalue()


def parse(argv):
    a = dict(mode="dry-run", private=None, frame_ms=400, brain=None, stay=False, fake=False, drive_consent=False)
    it = iter(argv)
    for flag in it:
        match flag:
            case "--brain":
                a["brain"] = next(it)
            case "--mode":
                a["mode"] = next(it)
            case "--private":
                a["private"] = next(it)
            case "--frame-ms":
                a["frame_ms"] = int(next(it))
            case "--stay":
                a["stay"] = True
            case "--fake":
                a["fake"] = True
            case "--drive-consent":
                a["drive_consent"] = True
            case "--yes":
                pass
            case "--confirm":
                next(it)
            case _:
                print(f"unknown argument {flag}", file=sys.stderr)
                sys.exit(2)
    if a["mode"] == "drive" and not a["drive_consent"]:
        print("drive mode needs the app's consent flow, which this headless client does not have", file=sys.stderr)
        sys.exit(2)
    if a["mode"] == "background" and not a["private"]:
        print("background mode acts on one app: add --private APP", file=sys.stderr)
        sys.exit(2)
    return a


async def main(a):
    elements = json.loads(os.environ.get("FAKE_CLIENT_ELEMENTS", "[]"))
    approve = os.environ.get("FAKE_CLIENT_CONFIRM") == "approve"
    esc = os.environ.get("FAKE_CLIENT_ESC")
    record = os.environ.get("FAKE_CLIENT_RECORD")
    late_ms = int(os.environ.get("FAKE_CLIENT_TABLE_MS", "0"))
    crash_on = os.environ.get("FAKE_CLIENT_CRASH_ON")
    t0 = time.monotonic()
    ids = 0

    async def send(ws, kind, **data):
        nonlocal ids
        ids += 1
        await ws.send(json.dumps(dict(type=kind, id=ids, ts=time.monotonic() - t0, data=data)))

    async with connect(a["brain"], max_size=8 << 20) as ws:
        create = dict(
            client="freefall-windows/0.3",
            mode=a["mode"],
            modes=["dry-run", "background", "drive"],
            input_backend="fake",
            platform="windows",
            capabilities=["ax"] if a["private"] else [],
        )
        if a["private"]:
            create["target_app"] = a["private"]
        if a["mode"] == "drive":
            create["drive_consent"] = True
        token = os.environ.get("FREEFALL_OWNER_TOKEN")
        if token and os.environ.get("FREEFALL_OWNER_BRAIN") == a["brain"]:
            nonce = secrets.token_hex(32)
            create["owner_nonce"] = nonce
            create["owner_proof"] = owner_proof(token, OWNER_APP_ROLE, nonce)
        await send(ws, "session.create", **create)
        while True:
            event = json.loads(await ws.recv())
            if event["type"] == "session.created":
                print(f"session {event['data']['session']} with {event['data']['brain']}", flush=True)
                break
        seq = 0
        colors = ["white", "#eeeeee"]

        async def frame():
            nonlocal seq
            seq += 1
            ts = time.monotonic() - t0
            await ws.send(HEADER.pack(1, ts, seq) + jpeg(colors[seq % 2]))
            await send(ws, "media.frame.meta", seq=seq, width=W, height=H, display=1, scale=1.0, captured=ts)
            if a["private"] and elements:
                table = dict(table="t1", frame_seq=seq, frame=[W, H], elements=elements)
                if seq == 1 and late_ms:
                    await asyncio.sleep(late_ms / 1000)
                await send(ws, "ax.elements", **table)

        await frame()
        print(READY, flush=True)

        async def frames():
            while True:
                await asyncio.sleep(a["frame_ms"] / 1000)
                if esc and Path(esc).exists():
                    raise Esc()
                await frame()

        async def answer():
            async for raw in ws:
                if isinstance(raw, bytes):
                    continue
                event = json.loads(raw)
                d = event.get("data") or {}
                if event["type"] == "computer.commands":
                    results = []
                    for c in d.get("cmds", []):
                        if crash_on and c["line"] == crash_on:
                            print(
                                "error: capture: window item: Parâmetro incorreto. (0x80070057)",
                                file=sys.stderr,
                                flush=True,
                            )
                            os._exit(1)
                        # Dry-run posts nothing, as in the Rust client.
                        if record and a["mode"] != "dry-run":
                            with open(record, "a", encoding="utf-8") as fh:
                                fh.write(c["line"] + "\n")
                        results.append(dict(cmd_id=c["cmd_id"], ok=True, at=time.monotonic() - t0))
                    await send(ws, "computer.command.results", results=results)
                elif event["type"] == "confirm.request":
                    await send(ws, "confirm.reply", confirm_id=d["confirm_id"], approved=approve)

        tasks = [asyncio.create_task(frames()), asyncio.create_task(answer())]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        for t in done:
            exc = t.exception()
            if isinstance(exc, Esc):
                print("stopped: Esc pressed twice", flush=True)
                print(ENDED + "Esc pressed twice", flush=True)
                return 0
            if exc is not None and not isinstance(exc, ConnectionClosed):
                raise exc
        print(ENDED + "brain closed the session", flush=True)
        return 0


if __name__ == "__main__":
    args = parse(sys.argv[1:])
    try:
        sys.exit(asyncio.run(main(args)))
    except (ConnectionClosed, OSError) as exc:
        print(f"{ENDED}brain closed the session: {exc}", flush=True)
        sys.exit(0)
