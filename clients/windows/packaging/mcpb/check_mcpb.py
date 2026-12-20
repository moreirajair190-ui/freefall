"""Check an unpacked Freefall for Claude extension: start it the way Claude
Desktop does (node server/index.js, the switches as Claude Desktop passes
them), open an MCP session over stdio, list the tools, and make sure that
with the default switches every mode but dry-run is refused.

Run with the bundled Python (it has the mcp client):
  runtime\\brain\\python\\python.exe -I -B check_mcpb.py <unpacked folder>
"""

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

EXPECTED = {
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
    "freefall_point",
}


def text(res) -> str:
    return res.content[0].text if res.content else ""


async def main(folder: Path) -> int:
    node = shutil.which("node")
    if not node:
        print("node not found")
        return 1
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    declared = {t["name"] for t in manifest["tools"]}
    # The defaults, as Claude Desktop substitutes them (booleans as text).
    env = dict(os.environ)
    for key, option in manifest["user_config"].items():
        env_name = next(k for k, v in manifest["server"]["mcp_config"]["env"].items() if v == f"${{user_config.{key}}}")
        env[env_name] = "true" if option["default"] else "false"
    params = StdioServerParameters(command=node, args=[str(folder / "server" / "index.js")], env=env)
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            init = await asyncio.wait_for(s.initialize(), 90)
            print("server", init.serverInfo.name, init.serverInfo.version)
            if not init.instructions or "freefall_act" not in init.instructions:
                print("the server gave no instructions")
                return 1
            names = {t.name for t in (await s.list_tools()).tools}
            print("tools", sorted(names))
            if names != EXPECTED or declared != EXPECTED:
                print("tools differ: server", sorted(names ^ EXPECTED), "manifest", sorted(declared ^ EXPECTED))
                return 1
            status = json.loads(text(await s.call_tool("freefall_status", {})))
            print("status", status)
            if status["allowed_modes"] != ["dry-run"] or status["confirmations"] is not True:
                print("the default switches must allow dry-run only, with confirmations on")
                return 1
            for args in (
                {"app": "notepad", "mode": "background"},
                {"mode": "drive"},
                {"target": "https://example.com"},
                {"path": "freefall-check.txt", "text": "x"},
            ):
                if "path" in args:
                    out = text(await s.call_tool("freefall_write", args))
                    print("write ->", out[:160])
                    if "error" not in json.loads(out):
                        print("freefall_write was accepted with actions off; it must be refused")
                        return 1
                    continue
                if "target" in args:
                    out = text(await s.call_tool("freefall_open", args))
                    print("open ->", out[:160])
                    if "error" not in json.loads(out):
                        print("freefall_open was accepted with actions off; it must be refused")
                        return 1
                    continue
                out = text(await s.call_tool("freefall_target", args))
                print(args["mode"], "->", out[:160])
                if "error" not in json.loads(out.split("\n", 1)[0]):
                    print(f"mode {args['mode']} was accepted; it must be refused")
                    return 1
            # Informational: the runner may have no screen to capture.
            look = await s.call_tool("freefall_look", {})
            print("look ->", [c.type for c in look.content], text(look)[:200])
            await s.call_tool("freefall_stop", {})
    print("ok")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(Path(sys.argv[1]).resolve())))
