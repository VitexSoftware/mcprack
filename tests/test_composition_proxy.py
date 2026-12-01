import asyncio

from fastmcp import FastMCP

from mcprack import composition_proxy


def test_composition_mounts_tools_resources_and_prompts_with_namespace():
    backend = FastMCP("backend")

    @backend.tool
    def lookup_record(record_id: str) -> str:
        return record_id

    @backend.resource("data://records")
    def records() -> str:
        return "records"

    @backend.prompt
    def explain_record(record_id: str) -> str:
        return f"Explain {record_id}"

    server = composition_proxy.build_composition_server(
        {"servers": [{"namespace": "records_3", "url": "http://unused.test/mcp"}]},
        proxy_factory=lambda _url: backend,
    )

    async def list_components():
        return (
            await server.list_tools(),
            await server.list_resources(),
            await server.list_prompts(),
        )

    tools, resources, prompts = asyncio.run(list_components())

    assert [tool.name for tool in tools] == ["records_3_lookup_record"]
    assert [str(resource.uri) for resource in resources] == ["data://records_3/records"]
    assert [prompt.name for prompt in prompts] == ["records_3_explain_record"]

def _accept_forever(listener, held):
    """Accept and hold connections until the listener is closed."""
    while True:
        try:
            held.append(listener.accept())
        except OSError:
            return


def test_a_backend_that_never_answers_does_not_hide_the_others():
    """One silent backend used to make tools/list of the whole aggregate time
    out, so the client saw no tools at all."""
    import socket
    import threading
    import time

    from fastmcp import Client

    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(5)
    port = silent.getsockname()[1]
    held = []
    threading.Thread(target=_accept_forever, args=(silent, held), daemon=True).start()

    healthy = FastMCP("healthy")

    @healthy.tool
    def ping() -> str:
        return "pong"

    def factory(url):
        return healthy if "unused" in url else composition_proxy._bounded_proxy(url, timeout=2)

    server = composition_proxy.build_composition_server(
        {"servers": [
            {"namespace": "ok_1", "url": "http://unused.test/mcp"},
            {"namespace": "stuck_2", "url": f"http://127.0.0.1:{port}/mcp"},
        ]},
        proxy_factory=factory,
    )

    async def list_tools():
        async with Client(server, timeout=30) as client:
            return await client.list_tools()

    started = time.monotonic()
    tools = asyncio.run(list_tools())
    silent.close()
    assert [t.name for t in tools] == ["ok_1_ping"]
    assert time.monotonic() - started < 15


def test_default_backend_timeout_is_bounded():
    assert 0 < composition_proxy.BACKEND_TIMEOUT <= 60


def test_the_backend_timeout_comes_from_the_service_configuration(app):
    app.config["MCPRACK_COMPOSITION_BACKEND_TIMEOUT"] = "42"
    assert composition_proxy.configured_backend_timeout() == 42.0
    app.config["MCPRACK_COMPOSITION_BACKEND_TIMEOUT"] = "nonsense"
    assert composition_proxy.configured_backend_timeout() == composition_proxy.BACKEND_TIMEOUT


def test_the_child_gets_its_timeout_in_the_config_and_writes_a_log(app, monkeypatch):
    """The child sees no MCPRACK_* variable, so the timeout has to be in its
    config file; and what it writes must land in a private log, not /dev/null."""
    import json
    import stat
    import subprocess

    import pytest

    from mcprack import user_proxy

    app.config["MCPRACK_COMPOSITION_BACKEND_TIMEOUT"] = "33"
    seen = {}

    class Exited:
        pid = 999999

        def poll(self):
            return 1

    def fake_popen(argv, **kwargs):
        seen.update(kwargs)
        with open(argv[argv.index("--config") + 1], encoding="utf-8") as handle:
            seen["config"] = json.load(handle)
        return Exited()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(user_proxy, "_stop_pid", lambda pid: None)

    with pytest.raises(composition_proxy.CompositionProxyError) as failure:
        composition_proxy.ensure_user_composition_proxy(
            7, [{"namespace": "a_1", "url": "http://127.0.0.1:9/mcp"}], "fp"
        )

    paths = composition_proxy._paths(7)
    assert seen["stdout"] not in (subprocess.DEVNULL, None)
    assert seen["stderr"] == seen["stdout"]
    assert paths["log"].exists()
    assert stat.S_IMODE(paths["log"].stat().st_mode) == 0o600
    assert str(paths["log"]) in str(failure.value)
    assert seen["config"]["backend_timeout"] == 33.0


def test_build_uses_the_timeout_from_the_config(monkeypatch):
    used = []
    monkeypatch.setattr(
        composition_proxy, "_bounded_proxy",
        lambda url, timeout=None, namespace=None: used.append(timeout) or FastMCP("x"),
    )
    composition_proxy.build_composition_server(
        {"servers": [{"namespace": "a_1", "url": "http://x/mcp"}], "backend_timeout": 25}
    )
    assert used == [25]


# --- backend failures are named, logged and never an empty answer (vitex#218) -------------


def _dead_port():
    """A port that accepts connections and never answers."""
    import socket
    import threading

    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(5)
    threading.Thread(target=_accept_forever, args=(silent, []), daemon=True).start()
    return silent, silent.getsockname()[1]


def _aggregate(backends):
    """backends: namespace -> FastMCP server, or None for a dead one."""
    silent, port = _dead_port()

    def factory(url):
        namespace = url.rsplit("/", 1)[-1]
        if backends[namespace] is None:
            return composition_proxy._bounded_proxy(f"http://127.0.0.1:{port}/mcp", timeout=2, namespace=namespace)
        return backends[namespace]

    server = composition_proxy.build_composition_server(
        {"servers": [{"namespace": ns, "url": f"http://unused.test/{ns}"} for ns in backends]},
        proxy_factory=factory,
    )
    return server, silent


def _healthy():
    healthy = FastMCP("healthy")

    @healthy.tool
    def ping() -> str:
        return "pong"

    @healthy.tool
    def broken() -> str:
        raise ValueError("the backend's own failure")

    return healthy


def test_a_dead_backend_is_logged_by_name_and_the_others_stay(caplog):
    from fastmcp import Client

    server, silent = _aggregate({"ok_1": _healthy(), "email_4": None})

    async def run():
        async with Client(server, timeout=30) as client:
            return await client.list_tools()

    with caplog.at_level("WARNING", logger="mcprack.composition_proxy"):
        tools = asyncio.run(run())
    silent.close()
    assert sorted(t.name for t in tools) == ["ok_1_broken", "ok_1_ping"]
    text = caplog.text
    assert "aggregate backend email_4" in text
    assert "1 of 2 MCP servers did not answer: email_4 (" in text


def test_when_every_backend_fails_tools_list_is_an_error_not_empty():
    from fastmcp import Client

    server, silent = _aggregate({"email_4": None, "judr_29": None})

    async def run():
        async with Client(server, timeout=30) as client:
            return await client.list_tools()

    import pytest

    with pytest.raises(Exception) as failure:
        asyncio.run(run())
    silent.close()
    message = str(failure.value)
    assert "None of the 2 MCP servers of this aggregate answered" in message
    assert "email_4 (" in message and "judr_29 (" in message


def test_a_call_to_a_dead_backend_names_the_server():
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    import pytest

    server, silent = _aggregate({"ok_1": _healthy(), "management_28": None})

    async def run():
        async with Client(server, timeout=30) as client:
            return await client.call_tool("management_28_mcprack_list_subscriptions", {})

    with pytest.raises(ToolError) as failure:
        asyncio.run(run())
    silent.close()
    assert "MCP server 'management_28' failed:" in str(failure.value)


def test_a_backends_own_tool_error_is_passed_on_unchanged():
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    import pytest

    server, silent = _aggregate({"ok_1": _healthy()})

    async def run():
        async with Client(server, timeout=30) as client:
            assert (await client.call_tool("ok_1_ping", {})).data == "pong"
            return await client.call_tool("ok_1_broken", {})

    with pytest.raises(ToolError) as failure:
        asyncio.run(run())
    silent.close()
    assert "MCP server" not in str(failure.value)


def test_failure_reasons_never_carry_the_relay_token():
    try:
        try:
            raise OSError("Server error '502 Bad Gateway' for url 'https://m.example/proxy/mcp/SECRET.tok-en/28'")
        except OSError as inner:
            raise RuntimeError("Client failed to connect") from inner
    except RuntimeError as exc:
        reason = composition_proxy._failure_reason(exc)
    assert "SECRET" not in reason
    assert reason == "OSError: Server error '502 Bad Gateway' for url 'https://m.example/proxy/mcp/<token>/28'"


def test_failure_reasons_are_one_bounded_line():
    reason = composition_proxy._failure_reason(RuntimeError("bad\nINFO forged\r\n" + "x" * 500))
    assert "\n" not in reason and "\r" not in reason and len(reason) == 300
