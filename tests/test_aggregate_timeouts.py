"""The user's own request timeout inside the aggregate. Three waits are
chained: the relay in front of the aggregate, the aggregate's client of one
backend and the relay it goes through; an outer one never gives up first."""

import asyncio
import json
import time
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from fastmcp import Client, FastMCP
from fastmcp.server.middleware import Middleware

from mcprack import composition_proxy
from mcprack.extensions import db
from mcprack.models import (
    ChatPreset,
    ChatPresetServer,
    McpServer,
    User,
    UserServerPermission,
    UserServerPreference,
    UserServerSelection,
)

INITIALIZE = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"})


@pytest.fixture
def world(app):
    """Two users of one stdio server."""
    with app.app_context():
        server = McpServer(name="slow", label="Slow", transport="stdio", command="/bin/true", enabled=True)
        users = [User(username=name, auth_type="local") for name in ("patient", "other")]
        for user in users:
            user.set_password("pw")
        db.session.add_all([server, *users])
        db.session.commit()
        for user in users:
            db.session.add(UserServerPermission(user_id=user.id, server_id=server.id, is_allowed=True))
            db.session.add(UserServerSelection(user_id=user.id, server_id=server.id))
        preset = ChatPreset(owner_id=users[0].id, name="g", scope="all")
        preset.entries = [ChatPresetServer(server_id=server.id)]
        db.session.add(preset)
        db.session.commit()
        return {"server": server.id, "preset": preset.id, "patient": users[0].id, "other": users[1].id}


def _set_timeouts(app, world, personal=None, server=None):
    with app.app_context():
        db.session.get(McpServer, world["server"]).request_timeout = server
        if personal is not None:
            db.session.add(UserServerPreference(
                user_id=world["patient"], server_id=world["server"], request_timeout=personal))
        db.session.commit()


def _aggregate(app, client, world, who):
    """One request to `who`'s aggregate: (connector, fingerprint, outer timeout)."""
    from mcprack.catalog import _make_composition_token

    with app.app_context():
        token = _make_composition_token(world[who])
    with patch("mcprack.catalog.composition_proxy.ensure_user_composition_proxy", return_value=35123) as ensure, \
         patch("mcprack.catalog.http.client.HTTPConnection") as connection:
        connection.return_value.request.side_effect = OSError("refused")
        response = client.post(f"/proxy/mcp/aggregate/{token}/p/{world['preset']}", data=INITIALIZE, content_type="application/json")
    assert ensure.called, (response.status_code, response.data[:300])
    _user, connectors, fingerprint = ensure.call_args.args[:3]
    return connectors[0], fingerprint, connection.call_args.kwargs["timeout"]


def _inner_timeout(client, url):
    """The timeout the single-server relay behind `url` waits with."""
    seen = []
    with patch("mcprack.catalog.user_proxy.ensure_user_server_proxy", return_value=35123), \
         patch("mcprack.catalog.http.client.HTTPConnection") as connection:
        connection.return_value.request.side_effect = TimeoutError()
        client.post(urlsplit(url).path, data=INITIALIZE, content_type="application/json")
        seen.append(connection.call_args.kwargs["timeout"])
    return seen[0]


@pytest.mark.parametrize("personal, server, inner, connector, outer", [
    (None, None, 20, 25, 30),
    (200, None, 200, 205, 230),
    (None, 100, 100, 105, 130),
    (200, 100, 200, 205, 230),  # personal wins
    (40, 100, 40, 45, 70),
])
def test_the_three_waits_follow_the_effective_timeout(app, client, world, personal, server, inner, connector, outer):
    _set_timeouts(app, world, personal=personal, server=server)

    entry, _fingerprint, waited = _aggregate(app, client, world, "patient")

    assert entry["timeout"] == connector
    assert waited == outer
    assert _inner_timeout(client, entry["url"]) == inner


def test_a_personal_timeout_is_part_of_the_fingerprint_and_of_nobody_else(app, client, world):
    _e, before, _w = _aggregate(app, client, world, "patient")
    _e, other_before, _w = _aggregate(app, client, world, "other")

    _set_timeouts(app, world, personal=200)

    _e, after, _w = _aggregate(app, client, world, "patient")
    entry, other_after, waited = _aggregate(app, client, world, "other")
    assert after != before
    assert other_after == other_before
    assert (entry["timeout"], waited) == (25, 30)


def test_the_direct_url_keeps_the_default(app, client, world):
    from mcprack.catalog import _signed_proxy_relay_url

    with app.test_request_context():
        url = _signed_proxy_relay_url(db.session.get(User, world["patient"]),
                                      db.session.get(McpServer, world["server"]))

    assert _inner_timeout(client, url) == 10


def test_a_larger_deployment_default_is_not_cut_down_by_the_aggregate(app, client, world):
    app.config["MCP_PROXY_REQUEST_TIMEOUT"] = "60"

    entry, _fingerprint, waited = _aggregate(app, client, world, "patient")

    assert (entry["timeout"], waited) == (65, 70)
    assert _inner_timeout(client, entry["url"]) == 60


@pytest.mark.parametrize("personal, server, listing", [
    (None, None, 25),
    (200, None, 25),  # a patient user's calls wait, their listing does not
    (None, 100, 105),
    (200, 100, 105),
    (3, None, 8),  # a shorter personal value shortens the listing too
    (40, 100, 45),
])
def test_a_listing_does_not_follow_a_longer_personal_timeout(app, client, world, personal, server, listing):
    _set_timeouts(app, world, personal=personal, server=server)

    entry, _fingerprint, _waited = _aggregate(app, client, world, "patient")

    assert entry["list_timeout"] == listing


def _backend(name, list_delay=0.0, call_delay=0.0):
    """An in-memory MCP server that takes its time."""
    backend = FastMCP(name)

    class Slow(Middleware):
        async def on_list_tools(self, context, call_next):
            await asyncio.sleep(list_delay)
            return await call_next(context)

    backend.add_middleware(Slow())

    @backend.tool
    async def work() -> str:
        await asyncio.sleep(call_delay)
        return "done"

    return backend


def _composition(*backends, **entry):
    return composition_proxy.build_composition_server({"servers": [
        {"url": backend, "namespace": f"{backend.name}_", "label": backend.name, **entry}
        for backend in backends
    ]})


def test_a_hung_listing_is_left_out_after_its_own_timeout():
    composed = _composition(_backend("hung", list_delay=20), _backend("quick"), timeout=30, list_timeout=0.5)

    async def run():
        async with Client(composed) as client:
            return await client.list_tools()

    started = time.monotonic()
    tools = asyncio.run(run())

    assert time.monotonic() - started < 10
    names = [tool.name for tool in tools]
    assert "quick__work" in names
    assert "hung__work" not in names


def test_a_long_call_is_not_bounded_by_the_listing_timeout():
    composed = _composition(_backend("slow", call_delay=1.0), timeout=30, list_timeout=0.3)

    async def run():
        async with Client(composed) as client:
            return await client.call_tool("slow__work", {})

    assert asyncio.run(run()).data == "done"
