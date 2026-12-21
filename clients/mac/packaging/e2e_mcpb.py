"""Use an unpacked Mac extension the way Claude does: node server/index.js,
the user's switches on, real apps on this Mac's screen. For the CI runner or
a test Mac, never for someone's working computer: it types and clicks.

  runtime/brain/python-arm64/bin/python3 -I -B e2e_mcpb.py <unpacked folder> [pictures folder]
"""

import asyncio
import base64
import json
import os
import shutil
import sys
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}", flush=True)
    if not ok:
        FAILED.append(name)


def first(text: str) -> dict:
    try:
        return json.loads(text.split("\nelements (", 1)[0])
    except ValueError:
        return {}


def number(text: str, *words: str) -> str | None:
    """The #N of the first element line with all these words."""
    for line in text.splitlines():
        if line.startswith("#") and all(w.lower() in line.lower() for w in words):
            return line.split(" ", 1)[0]
    return None


async def main(folder: Path, pictures: Path | None) -> int:
    env = dict(
        os.environ,
        FREEFALL_DESKTOP_ALLOW_ACTIONS="true",
        FREEFALL_DESKTOP_ALLOW_DRIVE="true",
        # Nobody is here to answer the dialog.
        FREEFALL_DESKTOP_CONFIRMATIONS="false",
        FREEFALL_DESKTOP_SHOW_BAR="true",
    )
    params = StdioServerParameters(command=shutil.which("node"), args=[str(folder / "server" / "index.js")], env=env)
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await asyncio.wait_for(s.initialize(), 90)

        async def call(tool: str, **args):
            t = time.monotonic()
            res = await asyncio.wait_for(s.call_tool(f"freefall_{tool}", args), 120)
            ms = (time.monotonic() - t) * 1000
            text = "\n".join(c.text for c in res.content if c.type == "text")
            images = [c.data for c in res.content if c.type == "image"]
            print(f"--- {tool} {json.dumps(args, ensure_ascii=False)} ({ms:.0f} ms, {len(images)} image)")
            print(text[:2500], flush=True)
            if pictures and images:
                pictures.mkdir(parents=True, exist_ok=True)
                n = len(list(pictures.glob("look-*.jpg"))) + 1
                (pictures / f"look-{n:02d}-{tool}.jpg").write_bytes(base64.b64decode(images[0]))
            return text, images

        text, _ = await call("selftest")
        check("selftest", first(text).get("result") == "ok")

        text, _ = await call("apps", query="bloco de notas")
        apps = first(text)
        check("installed apps", any(a["app"] == "textedit" for a in apps.get("installed", [])))
        check("open windows", isinstance(apps.get("windows"), list) and "windows_error" not in apps)

        text, images = await call("target", mode="drive", image=True)
        check("full screen picture", bool(images) and "error" not in first(text))

        text, _ = await call("point", marks=[{"x": 400, "y": 300, "text": "Clique aqui"}], seconds=3)
        check("marks", first(text).get("shown") == 1)
        await asyncio.sleep(3)

        text, _ = await call("target", app="calculadora", mode="background", image=True)
        keys = [number(text, "button", f'"{w}"') for w in ("7", "Multiply", "6", "Equals")]
        check("calculator's buttons", all(keys), str(keys))
        if all(keys):
            await call("act", lines=[f"press {k}" for k in keys], image=True)
            text, _ = await call("look", image=True)
            check("7 x 6 = 42 in background", "42" in text)

        text, _ = await call("target", app="bloco de notas", mode="background", image=True)
        check("TextEdit opens", "error" not in first(text))
        await call("act", lines=["press cmd+n", "wait 800"], image=True)
        text, _ = await call("look", image=True)
        field = number(text, "textarea")
        check("TextEdit's page", field is not None)
        if field:
            text, _ = await call("act", lines=[f'type {field} "Olá do Freefall no Mac: ação, coração"'], image=True)
            await call("look", image=True)
            check("text typed in background", first(text).get("screen") == "changed")

        note = f"freefall-e2e-{os.getpid()}.txt"
        text, _ = await call("write", path=note, text="linha um\nlinha dois\n")
        check("write a file", "error" not in first(text))
        text, _ = await call("read", path=f"~/Documents/{note}")
        check("read it back", "linha dois" in text)
        text, _ = await call("files", folder="documentos")
        check("list the folder", note in text)
        text, _ = await call("read", path="~/Library/Preferences/com.apple.finder.plist")
        check("~/Library is refused", "not reachable" in text)
        await call("stop")
        await call("status")
    print(f"{len(FAILED)} failed: {FAILED}" if FAILED else "all passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else None
    sys.exit(asyncio.run(main(Path(sys.argv[1]).resolve(), out)))
