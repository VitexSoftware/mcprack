"""Hermes Agent (NousResearch) as an mcprack client.

Hermes keeps remote MCP servers in the `mcp_servers` block of
`~/.hermes/config.yaml` and expands `${VAR}` in a server's url/headers from
`~/.hermes/.env`, so - like Claude Code - its file carries no credential. The
LLM goes through the mcprack LLM gateway (`/llm/v1`, OpenAI compatible) as a
`providers.mcprack` entry, which gives Hermes the user's models, their prices
and the usage ledger."""

import json
import shlex

import pytest
import yaml

from mcprack import config_formats
from mcprack.extensions import db
from mcprack.models import McpServer, User, UserServerSelection

PW = "hana-long-password-1"
LLM = {
    "RECOMMENDED_LLM_BASE_URL": "http://10.11.182.105:8080/v1",
    "RECOMMENDED_LLM_MODEL": "qwen3.5-9b",
}


@pytest.fixture
def hana(app):
    app.config["PUBLIC_BASE_URL"] = "https://mcprack.example.com"
    with app.app_context():
        user = User(username="hana", auth_type="local")
        user.set_password(PW)
        server = McpServer(name="zabbix", label="Zabbix", transport="stdio", command="/bin/true", enabled=True)
        db.session.add_all([user, server])
        db.session.commit()
        db.session.add(UserServerSelection(user_id=user.id, server_id=server.id))
        db.session.commit()
        return {"user": user.id, "server": server.id}


def _login(client):
    client.post("/login", data={"username": "hana", "password": PW})


# --- renderers -----------------------------------------------------------------------------


def test_render_hermes_config_has_a_header_with_a_variable_not_a_secret():
    servers = [{"name": "mcprack", "url": "https://x.example/proxy/mcp/aggregate"}]
    entry = config_formats.render_hermes_config(servers)["mcp_servers"]["mcprack"]
    assert entry["url"] == "https://x.example/proxy/mcp/aggregate"
    assert entry["headers"] == {"Authorization": "Bearer ${MCPRACK_TOKEN}"}


def test_render_hermes_config_without_header_for_oauth():
    servers = [{"name": "mcprack", "url": "https://x.example/proxy/mcp/aggregate"}]
    entry = config_formats.render_hermes_config(servers, header=False)["mcp_servers"]["mcprack"]
    assert "headers" not in entry


def test_render_hermes_config_marks_disabled_servers():
    servers = [{"name": "a", "url": "https://x.example/a", "disabled": True}]
    assert config_formats.render_hermes_config(servers)["mcp_servers"]["a"]["enabled"] is False


def test_hermes_commands_are_quoted():
    lines = config_formats.hermes_commands([{"name": "my srv", "url": "https://x.example/a b"}])
    assert lines == [f"hermes mcp add {shlex.quote('my srv')} --url {shlex.quote('https://x.example/a b')}"]
    assert config_formats.hermes_commands([{"name": "m", "url": "https://x.example/m"}], header=False) == [
        "hermes mcp add m --url https://x.example/m --auth oauth"
    ]


def test_hermes_llm_config_references_the_key_and_labels_the_client():
    llm = {"base_url": "https://x.example/llm/v1", "model": "qwen", "api_key": None, "gateway": True}
    config = config_formats.hermes_llm_config(llm)
    provider = config["providers"]["mcprack"]
    assert provider["api"] == "https://x.example/llm/v1"
    assert provider["api_key"] == "${MCPRACK_LLM_KEY}"
    assert provider["discover_models"] is True
    assert provider["extra_headers"] == {"X-MCPRack-Client": "hermes-agent"}
    assert config["model"] == {"provider": "mcprack", "default": "qwen", "api_mode": "chat_completions"}


def test_hermes_llm_config_without_gateway_uses_the_shared_key_value():
    llm = {"base_url": "http://llm.example/v1", "model": "m", "api_key": "none"}
    provider = config_formats.hermes_llm_config(llm)["providers"]["mcprack"]
    assert provider["api_key"] == "none"
    assert provider["discover_models"] is False


def test_hermes_llm_yaml_round_trips_and_is_none_without_llm():
    llm = {"base_url": "https://x.example/llm/v1", "model": "qwen", "gateway": True}
    assert yaml.safe_load(config_formats.hermes_llm_yaml(llm)) == config_formats.hermes_llm_config(llm)
    assert config_formats.hermes_llm_yaml(None) is None
    assert config_formats.hermes_llm_yaml({"base_url": "", "model": "m"}) is None


# --- web + API -----------------------------------------------------------------------------


def test_hermes_config_is_secret_free_and_uses_the_bearer_url(app, client, hana):
    _login(client)
    body = client.get("/api/v1/me/config/hermes").get_json()["data"]
    assert body["filename"] == "hermes_mcp_servers.json"
    entry = body["config"]["mcp_servers"]["zabbix"]
    assert entry["url"] == f"https://mcprack.example.com/proxy/mcp/{hana['server']}"
    assert entry["headers"] == {"Authorization": "Bearer ${MCPRACK_TOKEN}"}


def test_hermes_config_with_oauth_has_no_header(app, client, hana):
    app.config["OAUTH_ENABLED"] = True
    _login(client)
    entry = client.get("/api/v1/me/config/hermes").get_json()["data"]["config"]["mcp_servers"]["zabbix"]
    assert "headers" not in entry


def test_hermes_per_server_mode(app, client, hana):
    _login(client)
    config = client.get("/api/v1/me/config/hermes?mode=servers").get_json()["data"]["config"]
    assert list(config["mcp_servers"]) == ["zabbix"]
    assert "/proxy/mcp/" in config["mcp_servers"]["zabbix"]["url"]


def test_hermes_download_is_valid_yaml(app, client, hana):
    _login(client)
    response = client.get("/download/hermes")
    assert response.status_code == 200
    assert "hermes_mcp_servers.json" in response.headers["Content-Disposition"]
    assert yaml.safe_load(response.get_data(as_text=True)) == json.loads(response.get_data(as_text=True))


def test_view_hermes_shows_commands_and_llm_block(app, client, hana):
    app.config.update(LLM)
    _login(client)
    html = client.get("/view/hermes").get_data(as_text=True)
    assert "hermes mcp add zabbix --url" in html
    assert "api_key: none" in html  # no gateway: the shared RECOMMENDED_LLM_API_KEY default
    assert "provider: mcprack" in html
    assert "X-MCPRack-Client: hermes-agent" in html


def test_view_hermes_without_llm_has_no_llm_block(app, client, hana):
    _login(client)
    html = client.get("/view/hermes").get_data(as_text=True)
    assert "hermes mcp add zabbix --url" in html
    assert "hermes-llm-yaml" not in html


def test_catalog_offers_hermes(app, client, hana):
    _login(client)
    html = client.get("/client-config?app=hermes&way=manual").get_data(as_text=True)
    assert "Hermes Agent" in html
    assert "/download/hermes" in html
