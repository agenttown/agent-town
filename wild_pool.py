"""Slice 3 recon — the WILD pool: real public MCP servers, no-auth, stdio.

`--enumerate` connects to each candidate and lists its tools (tools/list only, NO tool
calls) so we can see the real oracle surface and measure K1: of the candidates, how many
actually START no-auth and expose oracle-checkable tools. Auth-gated servers fail here,
which is the point.
"""
from __future__ import annotations

import asyncio
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

FS_DIR = "/tmp/mcp_fs_fixture"


def _np(pkg, *extra):
    return StdioServerParameters(command="npx", args=["-y", pkg, *extra])


def _py(mod, *extra):
    return StdioServerParameters(command=sys.executable, args=["-m", mod, *extra])


# candidate wild servers: (id, params, provenance)
#   official = Anthropic reference (real but a weaker "wild" test)
#   community = arbitrary third-party author (the real fork-(b) substrate)
WILD = {
    "fetch":       (_py("mcp_server_fetch"),                                   "official"),
    "time":        (_py("mcp_server_time"),                                    "official"),
    "memory":      (_np("@modelcontextprotocol/server-memory"),               "official"),
    "filesystem":  (_np("@modelcontextprotocol/server-filesystem", FS_DIR),   "official"),
    "seqthinking": (_np("@modelcontextprotocol/server-sequential-thinking"),  "official"),
    "wikipedia":   (_np("wikipedia-mcp"),                                     "community"),
    "duckduckgo":  (_np("duckduckgo-mcp-server"),                             "community"),
}


async def _decline_sampling(context, params):
    import mcp.types as t
    return t.ErrorData(code=t.INVALID_REQUEST, message="declined")

async def _decline_elicit(context, params):
    import mcp.types as t
    return t.ElicitResult(action="decline")


async def enum_one(sid, params):
    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, sampling_callback=_decline_sampling,
                                     elicitation_callback=_decline_elicit) as s:
                await asyncio.wait_for(s.initialize(), timeout=40)
                tools = (await s.list_tools()).tools
                return [(t.name, list((t.inputSchema or {}).get("properties", {}).keys())) for t in tools]
    except Exception as e:
        return e


async def main():
    os.makedirs(FS_DIR, exist_ok=True)
    open(os.path.join(FS_DIR, "ground.txt"), "w").write("GROUND_TRUTH_ABC123")
    up = 0
    for sid, (params, prov) in WILD.items():
        print(f"\n=== {sid} ({prov}) ===", flush=True)
        res = await enum_one(sid, params)
        if isinstance(res, Exception):
            print(f"  DOWN / auth-gated: {type(res).__name__}: {str(res)[:120]}")
            continue
        up += 1
        for name, params_keys in res:
            print(f"  · {name}({', '.join(params_keys)})")
    print(f"\n{up}/{len(WILD)} candidates came up no-auth.")


if __name__ == "__main__":
    asyncio.run(main())
