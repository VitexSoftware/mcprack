"""The fixed tools of the aggregate: find_tools, call_read_tool, call_tool."""

import asyncio
import base64
import json
from types import SimpleNamespace

import pytest
from fastmcp import Client, FastMCP
from fastmcp.tools.base import ToolResult
from mcp.types import ImageContent, TextContent

from mcprack import composition_proxy, stable_tools

FIND, CALL_READ, CALL = stable_tools.NAMES
READS = {"readOnlyHint": True}
LONG = "a_tool_whose_name_is_far_too_long_to_be_accepted_by_any_client_ever"
IMAGE = base64.b64encode(b"\x89PNG not really").decode()


def _backend():
    backend = FastMCP("records")

    @backend.tool(annotations=READS)
    def read_record(record_id: str) -> dict:
        """Přečte záznam (read one record)."""
        return {"record_id": record_id}

    @backend.tool
    def delete_record(record_id: str) -> str:
        """Delete one record."""
        return f"deleted {record_id}"

    @backend.tool(annotations={"readOnlyHint": False})
    def update_record(record_id: str) -> str:
        return "updated"

    @backend.tool(annotations=READS)
    def picture() -> ToolResult:
        return ToolResult(
            content=[TextContent(type="text", text="a picture"),
                     ImageContent(type="image", data=IMAGE, mimeType="image/png")],
            structured_content={"width": 1},
        )

    @backend.tool(annotations=READS)
    def failing() -> ToolResult:
        return ToolResult(content=[TextContent(type="text", text="no such thing")],
                          structured_content={"code": 7}, is_error=True)

    backend.tool(name=LONG, annotations=READS)(lambda: "long")
    return backend


def _server(backends, stable=True, legacy=None, factory=None):
    """backends: namespace -> FastMCP server."""
    entries = []
    for namespace in backends:
        entry = {"namespace": namespace, "url": f"http://unused.test/{namespace}"}
        if legacy and namespace in legacy:
            entry["legacy_namespace"] = legacy[namespace]
        entries.append(entry)
    return composition_proxy.build_composition_server(
        {"servers": entries, "stable_tools": stable},
        proxy_factory=factory or (lambda url: backends[url.rsplit("/", 1)[-1]]),
    )


def _run(server, what):
    async def run():
        async with Client(server, timeout=30) as client:
            return await what(client)

    return asyncio.run(run())


def _call(server, name, arguments=None):
    return _run(server, lambda client: client.call_tool(name, arguments or {}, raise_on_error=False))


def _find(target, /, **arguments):
    result = _call(target, FIND, arguments)
    assert not result.is_error, result.content[0].text
    return json.loads(result.content[0].text)


def _listed(server):
    return _run(server, lambda client: client.list_tools())


def _dead_backends(*alive):
    """(server, socket): `alive` namespaces answer, the others named None hang."""
    import socket
    import threading

    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(5)
    held = []

    def accept():
        while True:
            try:
                held.append(silent.accept())
            except OSError:
                return

    threading.Thread(target=accept, daemon=True).start()
    port = silent.getsockname()[1]

    def factory(url):
        namespace = url.rsplit("/", 1)[-1]
        if namespace in alive:
            return _backend()
        return composition_proxy._bounded_proxy(
            f"http://127.0.0.1:{port}/proxy/mcp/SECRET-TOKEN/3", timeout=2, namespace=namespace
        )

    return factory, silent


# --- the listing --------------------------------------------------------------------------


def _definitions(server):
    return {t.name: t.model_dump(exclude={"meta"}) for t in _listed(server) if t.name in stable_tools.NAMES}


def test_the_stable_tools_do_not_depend_on_the_group():
    one = _definitions(_server({"a_": _backend()}))
    two = _definitions(_server({"b_": FastMCP("x", tools=[]), "c_": _backend()}))
    assert sorted(one) == sorted(stable_tools.NAMES)
    assert one == two
    assert one[FIND]["annotations"]["read_only_hint"] is True
    assert one[CALL_READ]["annotations"]["read_only_hint"] is True
    assert one[CALL]["annotations"]["read_only_hint"] is False
    assert one[CALL]["annotations"]["destructive_hint"] is True


def test_the_backend_tools_keep_their_names():
    names = [t.name for t in _listed(_server({"a_": _backend()}))]
    plain = [t.name for t in _listed(_server({"a_": _backend()}, stable=False))]
    assert names == plain + list(stable_tools.NAMES)
    assert "a__read_record" in plain


def test_switched_off_there_are_no_stable_tools():
    server = _server({"a_": _backend()}, stable=False)
    assert not set(stable_tools.NAMES) & {t.name for t in _listed(server)}
    with pytest.raises(Exception, match="Unknown tool"):
        _run(server, lambda client: client.call_tool(FIND, {}))


def test_backends_without_tools_still_give_an_empty_list():
    assert _listed(_server({"a_": FastMCP("empty")})) == []


# --- membership changes -------------------------------------------------------------------


def test_a_server_added_later_is_found_and_called_without_a_new_list():
    """The client keeps its connection and old list; the composition is
    restarted with the new members, which a new server object stands for."""
    before = _server({"a_": _backend()})
    assert not any(t["name"].startswith("b__") for t in _find(before, limit=50)["tools"])

    after = _server({"a_": _backend(), "b_": _backend()})
    found = _find(after, server="b", query="read record")
    assert found["tools"][0]["name"] == "b__read_record"
    result = _call(after, CALL_READ, {"name": "b__read_record", "arguments": {"record_id": "7"}})
    assert result.structured_content == {"record_id": "7"}

    removed = _call(before, CALL, {"name": "b__delete_record", "arguments": {"record_id": "7"}})
    assert removed.is_error and FIND in removed.content[0].text
    removed = _call(before, CALL_READ, {"name": "b__read_record", "arguments": {"record_id": "7"}})
    assert removed.is_error and "Unknown tool" in removed.content[0].text


# --- find_tools ---------------------------------------------------------------------------


def test_find_tools_returns_what_a_call_needs():
    found = _find(_server({"a_": _backend()}), query="precte")  # diacritics ignored
    (tool,) = found["tools"]
    assert tool["name"] == "a__read_record"
    assert tool["inputSchema"]["required"] == ["record_id"]
    assert tool["annotations"] == {"readOnlyHint": True}
    assert "Přečte" in tool["description"]
    assert found["omitted"] == 0 and found["unavailable"] == []


def test_find_tools_says_how_to_run_what_it_found():
    server = _server({"a_": _backend()})
    answer = _find(server)
    assert next(iter(answer)) == "how_to_call"
    assert CALL_READ in answer["how_to_call"] and CALL in answer["how_to_call"]
    assert "how_to_call" not in _find(server, query="nosuchword")


def test_find_tools_counts_what_it_left_out():
    server = _server({"a_": _backend()})
    everything = _find(server, limit=50)
    assert not set(stable_tools.NAMES) & {t["name"] for t in everything["tools"]}
    two = _find(server, limit=2)
    assert len(two["tools"]) == 2
    assert two["omitted"] == len(everything["tools"]) - 2


def test_find_tools_caps_the_limit():
    many = FastMCP("many")
    for number in range(60):
        many.tool(name=f"tool_{number:02}")(lambda: "x")
    server = _server({"a_": many})
    assert len(_find(server)["tools"]) == stable_tools.DEFAULT_LIMIT
    found = _find(server, limit=50)
    assert (len(found["tools"]), found["omitted"]) == (50, 10)
    too_many = _call(server, FIND, {"limit": 1000})
    assert len(json.loads(too_many.content[0].text)["tools"]) == 50


@pytest.mark.parametrize("arguments", [{"limit": 0}, {"limit": "many"}, {"query": 3}, {"server": "nope"}])
def test_find_tools_refuses_nonsense(arguments):
    assert _call(_server({"a_": _backend()}), FIND, arguments).is_error


def test_search_ranks_more_words_and_name_matches_first():
    def tool(name, description=None):
        return SimpleNamespace(name=name, description=description)

    tools = [tool("other"), tool("x", "generate a video"), tool("generate_video"), tool("generate_image")]
    found, omitted = stable_tools.search(tools, "generate video", 2)
    assert [t.name for t in found] == ["generate_video", "x"]
    assert omitted == 1


# --- the call tools -----------------------------------------------------------------------


@pytest.mark.parametrize("name", ["a__delete_record", "a__update_record"])
def test_call_read_tool_refuses_a_tool_not_marked_read_only(name):
    server = _server({"a_": _backend()})
    result = _call(server, CALL_READ, {"name": name, "arguments": {"record_id": "1"}})
    assert result.is_error
    assert "readOnlyHint" in result.content[0].text and CALL in result.content[0].text
    assert not _call(server, CALL, {"name": name, "arguments": {"record_id": "1"}}).is_error


def test_a_tool_that_stops_being_read_only_is_refused_at_once():
    backend = _backend()
    server = _server({"a_": backend})
    arguments = {"name": "a__read_record", "arguments": {"record_id": "1"}}

    async def run(client):
        first = await client.call_tool(CALL_READ, arguments, raise_on_error=False)
        backend.local_provider.remove_tool("read_record")
        backend.tool(name="read_record")(lambda record_id: "now it writes")
        return first, await client.call_tool(CALL_READ, arguments, raise_on_error=False)

    first, second = _run(server, run)
    assert not first.is_error
    assert second.is_error and "readOnlyHint" in second.content[0].text


@pytest.mark.parametrize("through", [CALL_READ, CALL])
@pytest.mark.parametrize("target", stable_tools.NAMES)
def test_the_stable_tools_cannot_call_each_other(through, target):
    result = _call(_server({"a_": _backend()}), through, {"name": target})
    assert result.is_error and "cannot call" in result.content[0].text


@pytest.mark.parametrize("arguments", [{}, {"name": 5}, {"name": "a__read_record", "arguments": "{}"}])
def test_call_tool_refuses_bad_arguments(arguments):
    assert _call(_server({"a_": _backend()}), CALL, arguments).is_error


@pytest.mark.parametrize("through", [None, CALL_READ, CALL])
@pytest.mark.parametrize("name, arguments", [("picture", {}), ("failing", {})])
def test_the_backend_result_arrives_unchanged(through, name, arguments):
    server = _server({"a_": _backend()})
    if through:
        result = _call(server, through, {"name": f"a__{name}", "arguments": arguments})
    else:
        result = _call(server, f"a__{name}", arguments)
    if name == "picture":
        assert not result.is_error
        assert [c.type for c in result.content] == ["text", "image"]
        assert (result.content[1].data, result.content[1].mime_type) == (IMAGE, "image/png")
        assert result.structured_content == {"width": 1}
    else:
        assert result.is_error
        assert result.content[0].text == "no such thing"
        assert result.structured_content == {"code": 7}


# --- shortened and old names --------------------------------------------------------------


@pytest.mark.parametrize("through", [None, CALL_READ, CALL])
def test_a_shortened_name_works_without_a_list_before(through):
    """As after a restart of the composition, or a name taken from find_tools
    of another process."""
    short = composition_proxy._short_tool_name(f"a__{LONG}")
    server = _server({"a_": _backend()})
    result = _call(server, through, {"name": short}) if through else _call(server, short)
    assert not result.is_error, result.content[0].text
    assert result.content[0].text == "long"


def test_find_tools_gives_the_name_tools_list_gives():
    server = _server({"a_": _backend()})
    short = composition_proxy._short_tool_name(f"a__{LONG}")
    assert short in {t.name for t in _listed(server)}
    assert short in {t["name"] for t in _find(server, limit=50)["tools"]}


@pytest.mark.parametrize("through", [CALL_READ, CALL])
def test_an_old_name_works_through_the_call_tools(through):
    server = _server({"a_": _backend()}, legacy={"a_": "mcp_server_records_3"})
    result = _call(server, through, {"name": "mcp_server_records_3_read_record", "arguments": {"record_id": "3"}})
    assert result.structured_content == {"record_id": "3"}


# --- failing backends ---------------------------------------------------------------------


def test_one_dead_backend():
    factory, silent = _dead_backends("ok_")
    server = _server({"ok_": None, "dead_": None}, factory=factory)
    found = _find(server, query="read")
    assert found["tools"][0]["name"] == "ok__read_record"
    (unavailable,) = found["unavailable"]
    assert unavailable["server"] == "dead" and unavailable["reason"]
    assert "SECRET-TOKEN" not in json.dumps(found)
    assert _find(server, server="ok")["unavailable"] == []
    for through in (CALL_READ, CALL):
        result = _call(server, through, {"name": "dead__read_record"})
        assert result.is_error
        assert "MCP server 'dead' failed" in result.content[0].text
        assert "SECRET-TOKEN" not in result.content[0].text
    silent.close()


def test_every_backend_dead_is_still_an_error():
    factory, silent = _dead_backends()
    server = _server({"dead_": None, "gone_": None}, factory=factory)
    with pytest.raises(Exception, match="None of the 2 MCP servers"):
        _listed(server)
    result = _call(server, FIND)
    assert result.is_error and "None of the 2 MCP servers" in result.content[0].text
    silent.close()


# --- the parent process -------------------------------------------------------------------


def test_the_setting_reaches_the_child_and_the_fingerprint(app, monkeypatch):
    from mcprack import catalog
    from mcprack.extensions import db
    from mcprack.models import User

    with app.app_context():
        user = User(username="u", auth_type="local")
        user.set_password("u-long-password-123")
        db.session.add(user)
        db.session.commit()
        monkeypatch.delenv("AGGREGATE_STABLE_TOOLS", raising=False)
        assert composition_proxy.configured_stable_tools() is True
        with app.test_request_context():
            on = catalog._composition_fingerprint(user, [])
            app.config["AGGREGATE_STABLE_TOOLS"] = "false"
            off = catalog._composition_fingerprint(user, [])
        assert composition_proxy.configured_stable_tools() is False
        assert on != off
