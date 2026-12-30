"""Cline CLI as the recommended agent (vitex#215).

Cline keeps remote MCP servers in `~/.cline/data/settings/cline_mcp_settings.json`
as `{"type": "streamableHttp", "url": ...}` and does NOT expand `${VAR}` in the
url or headers (checked against cline 3.0.76), so its config carries the
self-contained per-user URL. mcprack also advertises the LLM the agent should
use (RECOMMENDED_LLM_*), which mcprack-sync-cline writes into Cline."""

import shlex

import pytest

from mcprack import config_formats
from mcprack.extensions import db
from mcprack.models import ApiToken, McpServer, User, UserServerSelection

PW = "dana-long-password-1"
LLM = {
    "RECOMMENDED_LLM_BASE_URL": "http://10.11.182.105:8080/v1",
    "RECOMMENDED_LLM_MODEL": "/var/lib/llm/Qwen3.5-9B-Q6_K.gguf",
    "RECOMMENDED_LLM_CONTEXT_WINDOW": "65536",
}


@pytest.fixture
def dana(app):
    app.config["PUBLIC_BASE_URL"] = "https://mcprack.example.com"
    with app.app_context():
        user = User(username="dana", auth_type="local")
        user.set_password(PW)
        server = McpServer(name="zabbix", label="Zabbix", transport="stdio", command="/bin/true", enabled=True)
        db.session.add_all([user, server])
        db.session.commit()
        db.session.add(UserServerSelection(user_id=user.id, server_id=server.id))
        db.session.commit()
        return {"user": user.id, "server": server.id}


def _login(client):
    client.post("/login", data={"username": "dana", "password": PW})


def _token(app, scopes):
    with app.app_context():
        owner = User.query.filter_by(username="dana").first()
        raw, token = ApiToken.generate("cline", owner.id, scopes=scopes)
        db.session.add(token)
        db.session.commit()
    return raw


# --- renderer -----------------------------------------------------------------------------


def test_render_cline_config_uses_streamable_http():
    config = config_formats.render_cline_config([{"name": "zabbix", "url": "https://h/proxy/mcp/T/7"}])
    assert config == {
        "mcpServers": {
            "zabbix": {"type": "streamableHttp", "url": "https://h/proxy/mcp/T/7", "disabled": False}
        }
    }


def test_cline_commands_are_quoted_and_never_print_a_real_key():
    llm = {"provider": "openai-compatible", "base_url": "http://l:8080/v1", "model": "m x", "api_key": "s3cret"}
    lines = config_formats.cline_commands([{"name": "a b", "url": "https://h/u;x"}], llm=llm)
    assert shlex.split(lines[0]) == ["cline", "mcp", "add", "a b", "https://h/u;x", "--transport", "streamableHttp", "--yes"]
    assert "s3cret" not in lines[1]
    assert lines[1].endswith('-k "$MCPRACK_LLM_KEY"')
    assert shlex.split(lines[1])[:8] == ["cline", "auth", "-p", "openai-compatible", "-b", "http://l:8080/v1", "-m", "m x"]


def test_cline_commands_without_llm_have_no_auth_line():
    assert len(config_formats.cline_commands([{"name": "a", "url": "https://h/u"}])) == 1


def test_recommended_llm_needs_url_and_model():
    assert config_formats.recommended_llm({}) is None
    assert config_formats.recommended_llm({"RECOMMENDED_LLM_BASE_URL": "http://x/v1"}) is None
    llm = config_formats.recommended_llm(LLM)
    assert llm == {
        "provider": "openai-compatible",
        "base_url": "http://10.11.182.105:8080/v1",
        "model": "/var/lib/llm/Qwen3.5-9B-Q6_K.gguf",
        "context_window": 65536,
        "max_input_tokens": 32768,  # half the window: clients under-estimate tokens
        "max_output_tokens": 8192,  # window / 8
        "api_key": "none",
    }


def test_llm_token_budget():
    budget = config_formats.llm_token_budget
    assert budget(None) == (None, None)
    assert budget(131072) == (65536, 16384)  # output capped at 16384
    assert budget(8192) == (4096, 1024)
    assert budget(131072, 100000, 4096) == (100000, 4096)
    assert budget(131072, 200000, None) == (131072 - 16384, 16384)  # never leaves less than the answer
    assert budget(1000, None, 900) == (500, 500)  # the answer takes at most half
    llm = config_formats.recommended_llm({**LLM, "RECOMMENDED_LLM_MAX_INPUT_TOKENS": "40000",
                                          "RECOMMENDED_LLM_MAX_OUTPUT_TOKENS": "x"})
    assert (llm["max_input_tokens"], llm["max_output_tokens"]) == (40000, 8192)
    assert config_formats.recommended_llm({**LLM, "RECOMMENDED_LLM_CONTEXT_WINDOW": ""})["max_input_tokens"] is None


# --- web + API ----------------------------------------------------------------------------


def test_cline_config_carries_the_self_contained_relay_url(app, client, dana):
    _login(client)
    body = client.get("/api/v1/me/config/cline").get_json()["data"]
    assert body["filename"] == "cline_mcp_settings.json"
    entry = body["config"]["mcpServers"]["zabbix"]
    assert entry["type"] == "streamableHttp"
    assert entry["url"].startswith("https://mcprack.example.com/proxy/mcp/")
    assert entry["url"].endswith(f"/{dana['server']}") and "/aggregate" not in entry["url"]
    assert "headers" not in entry


def test_cline_per_server_mode(app, client, dana):
    _login(client)
    body = client.get("/api/v1/me/config/cline?mode=servers").get_json()["data"]
    assert list(body["config"]["mcpServers"]) == ["zabbix"]


def test_view_cline_shows_mcp_add_and_auth_commands(app, client, dana):
    app.config.update(LLM)
    _login(client)
    html = client.get("/view/cline").get_data(as_text=True)
    assert "cline mcp add zabbix" in html
    assert "cline auth -p openai-compatible -b http://10.11.182.105:8080/v1" in html


def test_view_cline_shows_sync_example(app, client, dana):
    app.config.update(LLM)
    _login(client)
    html = client.get("/view/cline").get_data(as_text=True)
    assert "mcprack-sync-cline configure --url http" in html
    assert "mcprack-sync-cline sync --set-default" in html


def test_catalog_recommends_cline_first(app, client, dana):
    app.config.update(LLM)
    _login(client)
    html = client.get("/client-config").get_data(as_text=True)
    assert "client-recommended" in html
    assert html.index("Cline CLI") < html.index("Claude Desktop")
    assert "Qwen3.5-9B-Q6_K.gguf" in html


def test_catalog_without_recommendation_has_no_badge(app, client, dana):
    app.config["RECOMMENDED_AGENT"] = "none"
    _login(client)
    assert "client-recommended" not in client.get("/client-config").get_data(as_text=True)


def test_me_agent_advertises_client_and_llm(app, client, dana):
    app.config.update(LLM)
    raw = _token(app, ["config:read"])
    resp = client.get("/api/v1/me/agent", headers={"Authorization": f"Bearer {raw}"})
    assert resp.status_code == 200
    data = resp.get_json()["data"]
    assert data["recommended_client"] == "cline"
    assert data["config_path"] == "/api/v1/me/config/cline"
    assert data["llm"]["base_url"] == "http://10.11.182.105:8080/v1"
    assert data["llm"]["context_window"] == 65536


@pytest.mark.parametrize(
    "oauth, scopes, relay",
    [
        (True, ["config:read"], {"auth": "bearer", "token_ok": False}),
        (True, ["config:read", "proxy:access"], {"auth": "bearer", "token_ok": True}),
        (True, None, {"auth": "bearer", "token_ok": True}),
        (False, ["config:read"], {"auth": "url", "token_ok": False}),
    ],
)
def test_me_agent_tells_whether_the_token_may_use_the_relay(app, client, dana, oauth, scopes, relay):
    app.config["OAUTH_ENABLED"] = oauth
    raw = _token(app, scopes)
    resp = client.get("/api/v1/me/agent", headers={"Authorization": f"Bearer {raw}"})
    assert resp.get_json()["data"]["relay"] == relay


def test_me_agent_relay_of_a_browser_session(app, client, dana):
    _login(client)
    assert client.get("/api/v1/me/agent").get_json()["data"]["relay"]["token_ok"] is None


def test_me_agent_without_llm(app, client, dana):
    _login(client)
    assert client.get("/api/v1/me/agent").get_json()["data"]["llm"] is None


def test_me_agent_requires_config_read(app, client, dana):
    raw = _token(app, ["servers:read"])
    assert client.get("/api/v1/me/agent", headers={"Authorization": f"Bearer {raw}"}).status_code == 403


def test_me_agent_requires_login(app, client, dana):
    assert client.get("/api/v1/me/agent").status_code == 401


def test_management_tool_maps_to_config_read():
    from mcprack import management_mcp

    tool = next(t for t in management_mcp.TOOLS if t["name"] == "mcprack_get_recommended_agent")
    assert management_mcp._tool_scopes(tool) == ("config:read",)


def test_cline_config_has_one_entry_per_group_and_one_is_on(app, client, dana):
    from mcprack.models import ChatPreset, ChatPresetServer

    with app.app_context():
        group = ChatPreset(owner_id=dana["user"], name="Síť & Monitoring", scope="private")
        group.entries = [ChatPresetServer(server_id=dana["server"])]
        db.session.add(group)
        db.session.commit()
        group_id = group.id
    _login(client)

    servers = client.get("/api/v1/me/config/cline").get_json()["data"]["config"]["mcpServers"]
    assert servers["zabbix"]["disabled"] is False
    assert servers["mcprack-s-monitoring"]["disabled"] is True
    assert servers["mcprack-s-monitoring"]["url"].endswith(f"/p/{group_id}")

    for ref in (str(group_id), "síť & monitoring"):
        servers = client.get("/api/v1/me/config/cline", query_string={"preset": ref}).get_json()["data"]["config"]["mcpServers"]
        # a chosen group is the whole configuration
        assert list(servers) == ["mcprack-s-monitoring"]
        assert servers["mcprack-s-monitoring"]["disabled"] is False

    html = client.get(f"/view/cline?preset={group_id}").get_data(as_text=True)
    assert 'id="cline-preset"' in html and "Síť &amp; Monitoring" in html


def test_sync_token_lists_groups_and_gets_exactly_one(app, client, dana):
    """mcprack-sync-* (config:read) offers the groups and registers only those."""
    from mcprack.models import ChatPreset, ChatPresetServer

    with app.app_context():
        group = ChatPreset(owner_id=dana["user"], name="Ops", scope="private")
        group.entries = [ChatPresetServer(server_id=dana["server"])]
        db.session.add(group)
        db.session.commit()
        group_id = group.id
    headers = {"Authorization": f"Bearer {_token(app, ['config:read'])}"}

    listed = client.get("/api/v1/groups", headers=headers).get_json()["data"]
    assert listed == [{"id": group_id, "name": "Ops"}]

    data = client.get(f"/api/v1/me/config/claude?preset={group_id}", headers=headers).get_json()["data"]
    assert data["group"] == group_id
    assert list(data["config"]["mcpServers"]) == ["mcprack-ops"]
    # An unknown group is never answered with every selected server.
    assert client.get("/api/v1/me/config/claude?preset=999999", headers=headers).status_code == 404


def test_cline_model_info_carries_the_price():
    llm = {"provider": "p", "model": "m", "context_window": 1000, "max_input_tokens": 500, "max_output_tokens": 100,
           "pricing": {"input": 1.0, "output": 2.0}}
    info = config_formats.cline_model_info(llm)
    assert info["providers"]["p"]["models"]["m"]["pricing"] == {
        "input": 1.0, "output": 2.0, "cacheRead": 0.0, "cacheWrite": 0.0}
    assert config_formats.cline_model_info(None) is None
