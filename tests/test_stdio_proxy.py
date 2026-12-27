"""The per-server proxy child must serve clients of both MCP eras at once.

One shared stdio transport refuses the second era ("live session built for
different connection options"), so these tests run a real stdio server behind
the launcher mcprack actually spawns.
"""

import asyncio
import json
import subprocess
import sys
import textwrap

import pytest
from fastmcp import Client
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from mcprack import stdio_proxy, user_proxy

MODERN = sorted(MODERN_PROTOCOL_VERSIONS)[-1]

SERVER = """
import asyncio, os
from fastmcp import FastMCP

mcp = FastMCP("slow")

@mcp.tool
async def wait_pid(seconds: float) -> int:
    await asyncio.sleep(seconds)
    return os.getpid()

mcp.run(show_banner=False)
"""


@pytest.fixture
def proxy_url(tmp_path):
    script = tmp_path / "server.py"
    script.write_text(textwrap.dedent(SERVER))
    config = tmp_path / "config.json"
    config.write_text(json.dumps(user_proxy._desired_config("slow", sys.executable, [str(script)], {})))
    port = user_proxy._find_available_port(1, 1)
    log = tmp_path / "proxy.log"
    with log.open("w") as handle:
        process = subprocess.Popen(
            [sys.executable, "-m", "mcprack.stdio_proxy", "--config", str(config), "--port", str(port)],
            stdout=handle, stderr=handle, start_new_session=True,
        )
    try:
        assert user_proxy._probe_upstream_health(port, require_tools=True, proc=process), log.read_text()
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        process.terminate()
        process.wait(timeout=10)


@pytest.mark.parametrize("first,second", [("legacy", MODERN), (MODERN, "legacy")])
def test_eras_overlapping_on_one_backend_both_succeed(proxy_url, first, second):
    async def call(mode, seconds, delay=0.0):
        await asyncio.sleep(delay)
        async with Client(proxy_url, mode=mode) as client:
            return (await client.call_tool("wait_pid", {"seconds": seconds})).data

    async def scenario():
        return await asyncio.gather(call(first, 3), call(second, 0, delay=1.5))

    pids = asyncio.run(scenario())
    assert all(isinstance(pid, int) for pid in pids)


def test_only_the_latest_used_backend_stays_running(tmp_path):
    script = tmp_path / "server.py"
    script.write_text(textwrap.dedent(SERVER))
    backends = stdio_proxy.EraBackends(
        user_proxy._desired_config("slow", sys.executable, [str(script)], {}),
        idle_timeout=0, sweep_interval=3600,
    )

    async def scenario():
        old, new = backends._new_backend(), backends._new_backend()
        backends._backends = {"legacy": old, MODERN: new}
        for backend in (old, new):
            async with backend.factory() as client:
                await client.list_tools()
        new.last_used = 1.0
        await backends.close_idle()
        running = [backend.transport._connect_task is not None for backend in (old, new)]
        await new.transport.disconnect()
        return running

    assert asyncio.run(scenario()) == [False, True]
