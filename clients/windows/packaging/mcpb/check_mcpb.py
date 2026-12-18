"""Check an unpacked Freefall for Claude extension: start it the way Claude
Desktop does (node server/index.js), open an MCP session over stdio, list the
tools and make sure the server refuses every mode but dry-run.

Run with the bundled Python (it has the mcp client):
  runtime\\brain\\python\\python.exe -I -B check_mcpb.py <unpacked folder>
"""

import asyncio
import shutil
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

EXPECTED = {"freefall_observe", "freefall_act", "freefall_set_mode", "freefall_stop"}


async def main(folder: Path) -> int:
    node = shutil.which("node")
    if not node:
        print("node not found")
        return 1
    params = StdioServerParameters(command=node, args=[str(folder / "server" / "index.js")])
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            init = await asyncio.wait_for(s.initialize(), 60)
            print("server", init.serverInfo.name, init.serverInfo.version)
            names = {t.name for t in (await s.list_tools()).tools}
            print("tools", sorted(names))
            missing = EXPECTED - names
            if missing:
                print("missing tools", sorted(missing))
                return 1
            for mode in ("drive", "background"):
                res = await s.call_tool("freefall_set_mode", {"mode": mode})
                text = res.content[0].text if res.content else ""
                print(mode, "->", text[:120])
                if not res.isError:
                    print(f"mode {mode} was accepted; it must be refused")
                    return 1
    print("ok")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(Path(sys.argv[1]).resolve())))
