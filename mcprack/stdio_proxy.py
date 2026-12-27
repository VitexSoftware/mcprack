"""HTTP proxy child for one stdio MCP server.

Run as ``python -m mcprack.stdio_proxy --config FILE --port N``.

``fastmcp run`` keeps one stdio transport for all front connections. Clients of
different MCP eras need differently built backend sessions, and FastMCP refuses
the second one while the first is in use. Here every era gets its own transport
(its own server subprocess); those not used lately are closed again.
"""

import argparse
import asyncio
import json
import logging
import time

logger = logging.getLogger(__name__)

# A backend of an era other than the latest used one is closed after this long.
ERA_IDLE_TIMEOUT = 60
SWEEP_INTERVAL = 10


class _Backend:
    def __init__(self, transport, factory):
        self.transport = transport
        self.factory = factory
        self.last_used = 0.0


class EraBackends:
    """The client factory of the proxy: one backend per negotiated era."""

    def __init__(self, server_config, idle_timeout=ERA_IDLE_TIMEOUT, sweep_interval=SWEEP_INTERVAL):
        self._server_config = server_config
        self._idle_timeout = idle_timeout
        self._sweep_interval = sweep_interval
        self._backends = {}
        self._sweeper = None

    def __call__(self):
        from fastmcp.server.providers.proxy import _mirror_front_era_mode

        era = _mirror_front_era_mode()
        backend = self._backends.get(era)
        if backend is None:
            backend = self._backends[era] = self._new_backend()
        backend.last_used = time.monotonic()
        if self._sweeper is None:
            self._sweeper = asyncio.get_running_loop().create_task(self._sweep())
        return backend.factory()

    def _new_backend(self):
        from fastmcp.mcp_config import MCPConfig
        from fastmcp.server.providers.proxy import _create_client_factory

        (server,) = MCPConfig.from_dict(self._server_config).mcpServers.values()
        transport = server.to_transport()
        return _Backend(transport, _create_client_factory(transport))

    async def close_idle(self):
        """Stop idle server subprocesses, always keeping the latest used one."""
        if not self._backends:
            return
        latest = max(self._backends.values(), key=lambda backend: backend.last_used)
        for backend in list(self._backends.values()):
            transport = backend.transport
            if backend is latest or time.monotonic() - backend.last_used < self._idle_timeout:
                continue
            # The lock keeps a new session from starting during the teardown.
            async with transport._connect_lock:
                if not transport._active_sessions:
                    await transport.disconnect()

    async def _sweep(self):
        while True:
            await asyncio.sleep(self._sweep_interval)
            try:
                await self.close_idle()
            except Exception:
                logger.warning("could not close an idle backend", exc_info=True)


def build_proxy_server(config):
    from fastmcp.server.providers.proxy import FastMCPProxy

    return FastMCPProxy(client_factory=EraBackends(config))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    with open(args.config, encoding="utf-8") as handle:
        config = json.load(handle)
    build_proxy_server(config).run(
        transport="http", host="127.0.0.1", port=args.port, show_banner=False, log_level="INFO",
    )


if __name__ == "__main__":
    main()
