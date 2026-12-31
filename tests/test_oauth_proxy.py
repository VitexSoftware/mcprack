"""Optional MCP OAuth: tokenless /proxy/mcp/<id> + discovery + DCR + code flow."""

import base64
import hashlib
import secrets
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest

from mcprack.config import Config
from mcprack.extensions import db
from mcprack.models import (
    OAUTH_MCP_SCOPE,
    ApiToken,
    McpServer,
    User,
    UserServerPermission,
    UserServerSelection,
)


class OAuthConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SECRET_KEY = "test-secret"
    WTF_CSRF_ENABLED = False
    RATELIMIT_ENABLED = False
    OAUTH_ENABLED = True
    STRICT_SERVER_PERMISSIONS = False  # these tests predate the fail-closed default
    MFA_REQUIRED_FOR_ADMINS = False
    OAUTH_ALLOWED_REDIRECT_HOSTS = "client.test"
    PUBLIC_BASE_URL = "https://mcprack.test"
    BW_SERVER = ""
    BW_CLIENTID = ""
    BW_CLIENTSECRET = ""
    BW_PASSWORD = ""


@pytest.fixture
def oauth_app(tmp_path, monkeypatch):
    from mcprack import installer, user_proxy
    from mcprack.app import create_app

    monkeypatch.setattr(user_proxy, "STATE_DIR", tmp_path / "user-proxies")
    monkeypatch.setattr(installer, "STATE_DIR", tmp_path / "installs")
    application = create_app(OAuthConfig)
    application.config["BITWARDENCLI_APPDATA_DIR"] = str(tmp_path / "bw")
    with application.app_context():
        db.create_all()
        yield application
        db.session.remove()
        db.drop_all()


@pytest.fixture
def oauth_client(oauth_app):
    return oauth_app.test_client()


def _make_user(username="alice", password="secret"):
    user = User(username=username, auth_type="local", is_admin=False)
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    return user


def _make_server(user, name="demo"):
    server = McpServer(
        name=name,
        label=name.title(),
        transport="http",
        url="http://127.0.0.1:9/mcp",
        enabled=True,
    )
    db.session.add(server)
    db.session.commit()
    db.session.add(UserServerSelection(user_id=user.id, server_id=server.id))
    db.session.commit()
    return server


def _login(client, username="alice", password="secret"):
    return client.post(
        "/login",
        data={"username": username, "password": password},
        follow_redirects=False,
    )


def _pkce_pair():
    verifier = secrets.token_urlsafe(32)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


def test_oauth_endpoints_404_when_oauth_disabled(client, app):
    """Default installs leave OAUTH_ENABLED off — no authorization server. The
    tokenless Bearer relay route exists regardless (API tokens with the
    proxy:access scope), but never answers an unauthenticated caller with more
    than a 401."""
    assert app.config.get("OAUTH_ENABLED") is False
    assert client.get("/proxy/mcp/1").status_code == 401
    assert client.get("/.well-known/oauth-authorization-server").status_code == 404


def test_discovery_metadata(oauth_client):
    as_meta = oauth_client.get("/.well-known/oauth-authorization-server").get_json()
    assert as_meta["issuer"] == "https://mcprack.test"
    assert as_meta["authorization_endpoint"].endswith("/oauth/authorize")
    assert as_meta["registration_endpoint"].endswith("/oauth/register")
    assert OAUTH_MCP_SCOPE in as_meta["scopes_supported"]
    assert "S256" in as_meta["code_challenge_methods_supported"]

    prm = oauth_client.get("/.well-known/oauth-protected-resource").get_json()
    assert prm["authorization_servers"] == ["https://mcprack.test"]

    prm_s = oauth_client.get("/.well-known/oauth-protected-resource/proxy/mcp/7").get_json()
    assert prm_s["resource"] == "https://mcprack.test/proxy/mcp/7"


def test_tokenless_proxy_challenges_without_bearer(oauth_app, oauth_client):
    with oauth_app.app_context():
        user = _make_user()
        server = _make_server(user)
        server_id = server.id

    resp = oauth_client.post(f"/proxy/mcp/{server_id}")
    assert resp.status_code == 401
    www = resp.headers.get("WWW-Authenticate", "")
    assert "resource_metadata=" in www
    assert f"/proxy/mcp/{server_id}" in www


def test_tokenless_proxy_accepts_api_token_with_proxy_scope(oauth_app, oauth_client):
    with oauth_app.app_context():
        user = _make_user()
        server = _make_server(user)
        raw, token = ApiToken.generate("proxy", user.id, scopes=["proxy:access"])
        db.session.add(token)
        db.session.commit()
        server_id = server.id

    with patch(
        "mcprack.catalog._forward_to_backend_url",
        return_value=oauth_app.response_class(b"ok", status=200),
    ):
        resp = oauth_client.post(
            f"/proxy/mcp/{server_id}",
            headers={"Authorization": f"Bearer {raw}"},
        )
    assert resp.status_code == 200


def test_group_aggregate_proxy_accepts_api_token_with_proxy_scope(oauth_app, oauth_client):
    from mcprack import composition_proxy
    from mcprack.models import ChatPreset, ChatPresetServer

    with oauth_app.app_context():
        user = _make_user()
        server = _make_server(user)
        preset = ChatPreset(owner_id=user.id, name="g", scope="private")
        preset.entries = [ChatPresetServer(server_id=server.id)]
        db.session.add(preset)
        raw, token = ApiToken.generate("aggregate-proxy", user.id, scopes=["proxy:access"])
        db.session.add(token)
        db.session.commit()
        preset_id = preset.id

    with patch.object(composition_proxy, "ensure_user_composition_proxy", return_value=32123), patch(
        "mcprack.catalog._forward_to_user_proxy",
        return_value=oauth_app.response_class(b"ok", status=200),
    ):
        resp = oauth_client.post(
            f"/proxy/mcp/aggregate/p/{preset_id}",
            headers={"Authorization": f"Bearer {raw}"},
        )

    assert resp.status_code == 200


def test_tokenless_proxy_rejects_api_token_without_proxy_scope(oauth_app, oauth_client):
    with oauth_app.app_context():
        user = _make_user()
        server = _make_server(user)
        raw, token = ApiToken.generate("ro", user.id, scopes=["config:read"])
        db.session.add(token)
        db.session.commit()
        server_id = server.id

    resp = oauth_client.post(
        f"/proxy/mcp/{server_id}",
        headers={"Authorization": f"Bearer {raw}"},
    )
    assert resp.status_code == 401


def test_dynamic_client_registration_and_code_flow(oauth_app, oauth_client):
    with oauth_app.app_context():
        user = _make_user()
        server = _make_server(user)
        server_id = server.id

    reg = oauth_client.post(
        "/oauth/register",
        json={
            "client_name": "Test MCP Client",
            "redirect_uris": ["https://client.test/cb"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": OAUTH_MCP_SCOPE,
        },
    )
    assert reg.status_code in (200, 201)
    client_info = reg.get_json()
    client_id = client_info["client_id"]

    verifier, challenge = _pkce_pair()
    _login(oauth_client)

    authorize = oauth_client.get(
        "/oauth/authorize",
        query_string={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "https://client.test/cb",
            "scope": OAUTH_MCP_SCOPE,
            "state": "xyz",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    assert authorize.status_code == 200
    assert b"Authorize application" in authorize.data

    consent = oauth_client.post(
        "/oauth/authorize",
        query_string={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "https://client.test/cb",
            "scope": OAUTH_MCP_SCOPE,
            "state": "xyz",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
        data={"confirm": "yes"},
    )
    assert consent.status_code in (302, 303)
    location = consent.headers["Location"]
    assert location.startswith("https://client.test/cb")
    code = parse_qs(urlparse(location).query)["code"][0]
    assert parse_qs(urlparse(location).query)["state"] == ["xyz"]

    token_resp = oauth_client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "https://client.test/cb",
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert token_resp.status_code == 200
    tokens = token_resp.get_json()
    assert "access_token" in tokens
    assert tokens.get("token_type", "").lower() == "bearer"

    with patch(
        "mcprack.catalog._forward_to_backend_url",
        return_value=oauth_app.response_class(b"ok", status=200),
    ):
        proxied = oauth_client.post(
            f"/proxy/mcp/{server_id}",
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
    assert proxied.status_code == 200


def test_config_download_omits_path_token_when_oauth_enabled(oauth_app, oauth_client):
    with oauth_app.app_context():
        user = _make_user()
        server = _make_server(user, name="svc")
        server_id = server.id

    _login(oauth_client)
    resp = oauth_client.get("/download/claude")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    import json

    payload = json.loads(body)
    url = payload["mcpServers"]["svc"]["url"]
    assert url == f"https://mcprack.test/proxy/mcp/{server_id}"
    assert "/proxy/mcp/aggregate" not in body
    assert "mcprack-management" not in payload["mcpServers"]


def test_oauth_registers_management_as_a_selectable_catalog_server(
    oauth_app, oauth_client
):
    with oauth_app.app_context():
        user = _make_user()
        server = McpServer.query.filter_by(name="mcprack-management").one()
        assert server.allow_user_override is False
        assert server.url.endswith("/mcp/management")
        db.session.add(UserServerPermission(
            user_id=user.id, server_id=server.id, is_allowed=True
        ))
        db.session.add(UserServerSelection(
            user_id=user.id, server_id=server.id
        ))
        db.session.commit()
        server_id = server.id

    _login(oauth_client)
    response = oauth_client.get("/api/v1/me/config/vscode")

    assert response.status_code == 200
    servers = response.get_json()["data"]["config"]["servers"]
    assert list(servers) == ["mcprack-management"]
    assert servers["mcprack-management"]["url"].endswith(f"/proxy/mcp/{server_id}")


def test_selected_management_server_is_served_through_per_user_relay(
    oauth_app, oauth_client
):
    with oauth_app.app_context():
        user = _make_user()
        server = McpServer.query.filter_by(name="mcprack-management").one()
        db.session.add_all(
            [
                UserServerPermission(
                    user_id=user.id, server_id=server.id, is_allowed=True
                ),
                UserServerSelection(user_id=user.id, server_id=server.id),
            ]
        )
        raw, token = ApiToken.generate(
            "proxy", user.id, scopes=["proxy:access"]
        )
        db.session.add(token)
        db.session.commit()
        server_id = server.id

    response = oauth_client.post(
        f"/proxy/mcp/{server_id}",
        headers={"Authorization": f"Bearer {raw}"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {},
        },
    )

    assert response.status_code == 200
    assert response.get_json()["result"]["serverInfo"]["name"] == (
        "mcprack-management"
    )


def _subscribe_to_management(app, admin=False):
    """A user subscribed to the built-in management server and one more
    permitted server. Returns what an MCP client needs to reach the relay."""
    from mcprack import catalog

    with app.app_context():
        user = _make_user()
        user.is_admin = admin
        management = McpServer.query.filter_by(name="mcprack-management").one()
        other = McpServer(
            name="other", label="Other", transport="stdio",
            command="/bin/true", enabled=True,
        )
        db.session.add(other)
        db.session.flush()
        db.session.add_all(
            [
                UserServerPermission(
                    user_id=user.id, server_id=management.id, is_allowed=True
                ),
                UserServerSelection(user_id=user.id, server_id=management.id),
                UserServerPermission(
                    user_id=user.id, server_id=other.id, is_allowed=True
                ),
            ]
        )
        raw, token = ApiToken.generate("proxy", user.id, scopes=["proxy:access"])
        db.session.add(token)
        db.session.commit()
        with app.test_request_context():
            path_token = catalog._make_proxy_token(user, management.id)
        return {
            "user_id": user.id,
            "other_id": other.id,
            "path": (f"/proxy/mcp/{path_token}/{management.id}", {}),
            "bearer": (
                f"/proxy/mcp/{management.id}",
                {"Authorization": f"Bearer {raw}"},
            ),
        }


def _relay_rpc(app, target, method, params=None):
    """One JSON-RPC request the way a real client sends it: its own request,
    nothing left over from an earlier one (the fixture keeps an application
    context open, so flask.g would otherwise leak between requests)."""
    url, headers = target
    with app.app_context():
        response = app.test_client().post(
            url,
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        )
    assert response.status_code == 200
    return response.get_json()


@pytest.mark.parametrize("credential", ["path", "bearer"])
def test_management_tools_can_be_called_through_the_relay(oauth_app, credential):
    setup = _subscribe_to_management(oauth_app)
    target = setup[credential]

    profile = _relay_rpc(
        oauth_app, target, "tools/call",
        {"name": "mcprack_get_profile", "arguments": {}},
    )["result"]
    assert profile["isError"] is False, profile["content"]
    assert profile["structuredContent"]["data"]["username"] == "alice"

    subscribed = _relay_rpc(
        oauth_app, target, "tools/call",
        {"name": "mcprack_subscribe", "arguments": {"server_id": setup["other_id"]}},
    )["result"]
    assert subscribed["isError"] is False, subscribed["content"]
    with oauth_app.app_context():
        assert UserServerSelection.query.filter_by(
            user_id=setup["user_id"], server_id=setup["other_id"]
        ).count() == 1


@pytest.mark.parametrize("credential", ["path", "bearer"])
def test_management_relay_keeps_administrative_tools_for_administrators(
    oauth_app, credential
):
    setup = _subscribe_to_management(oauth_app)
    target = setup[credential]

    names = [
        tool["name"]
        for tool in _relay_rpc(oauth_app, target, "tools/list")["result"]["tools"]
    ]
    assert "mcprack_get_profile" in names
    assert not [name for name in names if "_admin_" in name]

    refused = _relay_rpc(
        oauth_app, target, "tools/call",
        {"name": "mcprack_admin_list_users", "arguments": {}},
    )
    assert "error" in refused


@pytest.mark.parametrize("credential", ["path", "bearer"])
def test_administrator_can_call_administrative_tools_through_the_relay(
    oauth_app, credential
):
    setup = _subscribe_to_management(oauth_app, admin=True)
    target = setup[credential]

    names = [
        tool["name"]
        for tool in _relay_rpc(oauth_app, target, "tools/list")["result"]["tools"]
    ]
    assert "mcprack_admin_list_users" in names

    users = _relay_rpc(
        oauth_app, target, "tools/call",
        {"name": "mcprack_admin_list_users", "arguments": {}},
    )["result"]
    assert users["isError"] is False, users["content"]
    assert [u["username"] for u in users["structuredContent"]["data"]] == ["alice"]


def test_management_relay_withholds_administrative_tools_until_mfa_is_set_up(
    oauth_app,
):
    """MFA_REQUIRED_FOR_ADMINS keeps an administrator without a second factor
    out of the admin area and the admin API; the relay must not be a way round."""
    oauth_app.config["MFA_REQUIRED_FOR_ADMINS"] = True
    setup = _subscribe_to_management(oauth_app, admin=True)
    target = setup["path"]

    names = [
        tool["name"]
        for tool in _relay_rpc(oauth_app, target, "tools/list")["result"]["tools"]
    ]
    assert "mcprack_get_profile" in names
    assert not [name for name in names if "_admin_" in name]

    refused = _relay_rpc(
        oauth_app, target, "tools/call",
        {"name": "mcprack_admin_list_users", "arguments": {}},
    )
    assert "error" in refused or refused["result"]["isError"] is True


def test_aggregate_tools_call_reaches_management_as_the_right_user(oauth_app):
    """The aggregate (a FastMCP composition) calls every backend through its
    signed per-server relay URL; the management backend must see the user the
    URL was signed for. End to end over HTTP, like on a server (vitex#218)."""
    import asyncio
    import threading

    from fastmcp import Client
    from werkzeug.serving import make_server

    from mcprack import catalog, composition_proxy

    setup = _subscribe_to_management(oauth_app)
    with oauth_app.app_context():
        intruder = _make_user("mallory")
        db.session.add(UserServerSelection(user_id=intruder.id, server_id=setup["other_id"]))
        db.session.commit()

    httpd = make_server("127.0.0.1", 0, oauth_app, threaded=True)
    port = httpd.server_port
    oauth_app.config["PUBLIC_BASE_URL"] = f"http://127.0.0.1:{port}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        with oauth_app.app_context(), oauth_app.test_request_context():
            user = db.session.get(User, setup["user_id"])
            management = McpServer.query.filter_by(name="mcprack-management").one()
            url = catalog._signed_proxy_relay_url(user, management)
        assert url.startswith(f"http://127.0.0.1:{port}/proxy/mcp/")
        server = composition_proxy.build_composition_server(
            {"servers": [{"namespace": f"mcprack_management_{management.id}", "url": url}], "backend_timeout": 20}
        )

        async def run():
            async with Client(server, timeout=60) as client:
                names = [tool.name for tool in await client.list_tools()]
                result = await client.call_tool(f"mcprack_management_{management.id}_mcprack_list_subscriptions", {})
                return names, result

        names, result = asyncio.run(run())
    finally:
        httpd.shutdown()

    assert f"mcprack_management_{management.id}_mcprack_list_subscriptions" in names
    subscribed = [row["server_id"] for row in result.structured_content["data"]]
    assert subscribed == [management.id]  # alice's selection, not mallory's


def test_management_manages_private_instances_and_icons(oauth_app):
    """vitex#332: an agent can create, configure, decorate and delete its
    user's own instance of a server."""
    oauth_app.config["OVERRIDE_UNDECLARED_KEYS"] = "any"
    setup = _subscribe_to_management(oauth_app)
    target = setup["path"]
    with oauth_app.app_context():
        other = db.session.get(McpServer, setup["other_id"])
        other.command, other.url, other.transport = "/bin/true", None, "stdio"
        other.allow_user_override = True
        db.session.commit()

    def call(name, arguments):
        result = _relay_rpc(oauth_app, target, "tools/call", {"name": name, "arguments": arguments})["result"]
        assert result["isError"] is False, result["content"]
        return result.get("structuredContent")

    created = call("mcprack_create_instance", {"server_id": setup["other_id"], "short_name": "finance"})
    instance_id = created["data"]["id"]
    assert [i["id"] for i in call("mcprack_list_instances", {})["data"]] == [instance_id]
    call("mcprack_set_configuration", {"server_id": instance_id, "env": {"IMAP_USER": "finance@example.test"}})
    icon = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\0" * 16).decode()
    call("mcprack_set_server_icon", {"server_id": instance_id, "data_base64": icon})
    call("mcprack_update_instance", {"instance_id": instance_id, "label": "Finance mail"})
    call("mcprack_reset_server_icon", {"server_id": instance_id})
    call("mcprack_delete_instance", {"instance_id": instance_id})
    with oauth_app.app_context():
        assert db.session.get(McpServer, instance_id) is None


def test_management_reads_sets_and_resets_the_request_timeout(oauth_app):
    setup = _subscribe_to_management(oauth_app)
    target, server_id = setup["path"], setup["other_id"]
    oauth_app.config["MCP_PROXY_USER_REQUEST_TIMEOUT_MAX"] = 600

    def call(name, **arguments):
        return _relay_rpc(oauth_app, target, "tools/call", {
            "name": name, "arguments": {"server_id": server_id, **arguments}})["result"]

    tools = {t["name"]: t["annotations"] for t in _relay_rpc(oauth_app, target, "tools/list")["result"]["tools"]}
    assert tools["mcprack_get_request_timeout"]["readOnlyHint"] is True
    assert tools["mcprack_set_request_timeout"]["readOnlyHint"] is False
    assert tools["mcprack_reset_request_timeout"]["destructiveHint"] is True

    saved = call("mcprack_set_request_timeout", request_timeout=200)
    assert saved["isError"] is False, saved["content"]
    assert call("mcprack_get_request_timeout")["structuredContent"]["data"]["source"] == "user"
    assert call("mcprack_set_request_timeout", request_timeout=601)["isError"] is True
    reset = call("mcprack_reset_request_timeout")
    assert reset["structuredContent"]["data"]["source"] == "default"


def test_management_sets_the_server_request_timeout(oauth_app):
    setup = _subscribe_to_management(oauth_app)
    with oauth_app.app_context():
        db.session.get(User, setup["user_id"]).is_admin = True
        db.session.commit()

    def call(tool, **arguments):
        result = _relay_rpc(oauth_app, setup["path"], "tools/call", {"name": tool, "arguments": arguments})["result"]
        assert result["isError"] is False, result["content"]
        return result["structuredContent"]["data"]

    created = call("mcprack_admin_create_server", name="slow", transport="stdio", command="/bin/true",
                   request_timeout=300)
    assert created["request_timeout"] == 300
    updated = call("mcprack_admin_update_server", server_id=created["id"], request_timeout=45.5)
    assert updated["request_timeout"] == 45.5
    inherited = call("mcprack_admin_update_server", server_id=created["id"], request_timeout=None)
    assert inherited["request_timeout"] is None
