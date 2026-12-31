"""OpenCode (opencode.ai) as an mcprack client: the `mcp` block of opencode.json
with an `{env:MCPRACK_TOKEN}` bearer header (no secret in the file) plus the
LLM gateway as `provider.mcprack`."""
import json

import pytest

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


def test_render_opencode_config_has_a_header_with_a_variable_not_a_secret():
    servers = [{"name": "mcprack", "url": "https://x.example/proxy/mcp/aggregate"}]
    config = config_formats.render_opencode_config(servers)
    assert config["$schema"] == "https://opencode.ai/config.json"
    entry = config["mcp"]["mcprack"]
    assert entry["type"] == "remote"
    assert entry["url"] == "https://x.example/proxy/mcp/aggregate"
    assert entry["enabled"] is True
    assert entry["headers"] == {"Authorization": "Bearer {env:MCPRACK_TOKEN}"}


def test_render_opencode_config_without_header_for_oauth():
    servers = [{"name": "mcprack", "url": "https://x.example/proxy/mcp/aggregate"}]
    assert "headers" not in config_formats.render_opencode_config(servers, header=False)["mcp"]["mcprack"]


def test_render_opencode_config_marks_disabled_servers():
    servers = [{"name": "a", "url": "https://x.example/a", "disabled": True}]
    assert config_formats.render_opencode_config(servers)["mcp"]["a"]["enabled"] is False


def test_opencode_llm_config_references_the_key_and_labels_the_client():
    llm = {"base_url": "https://x.example/llm/v1", "model": "qwen", "api_key": None, "gateway": True}
    config = config_formats.opencode_llm_config(llm)
    options = config["provider"]["mcprack"]["options"]
    assert options["baseURL"] == "https://x.example/llm/v1"
    assert options["apiKey"] == "{env:MCPRACK_LLM_KEY}"
    assert options["headers"] == {"X-MCPRack-Client": "opencode"}
    assert config["model"] == "mcprack/qwen"


def test_opencode_llm_config_without_gateway_uses_the_shared_key_value():
    llm = {"base_url": "http://llm.example/v1", "model": "m", "api_key": "none"}
    assert config_formats.opencode_llm_config(llm)["provider"]["mcprack"]["options"]["apiKey"] == "none"


def test_opencode_llm_config_is_none_without_llm():
    assert config_formats.opencode_llm_config(None) is None
    assert config_formats.opencode_llm_config({"base_url": "", "model": "m"}) is None


def test_llm_client_setup_for_opencode_still_prints_the_provider():
    llm = {"base_url": "https://x.example/llm/v1", "model": "qwen", "gateway": True}
    steps = config_formats.llm_client_setup("opencode", llm)
    config = json.loads(steps[1]["content"])
    assert config["$schema"] == "https://opencode.ai/config.json"
    assert config["model"] == "mcprack/qwen"
    assert config["provider"]["mcprack"]["options"]["apiKey"] == "{env:MCPRACK_LLM_KEY}"


# --- web + API -----------------------------------------------------------------------------


def test_opencode_config_is_secret_free_and_uses_the_bearer_url(app, client, hana):
    _login(client)
    body = client.get("/api/v1/me/config/opencode").get_json()["data"]
    assert body["filename"] == "opencode.json"
    entry = body["config"]["mcp"]["zabbix"]
    assert entry["url"] == f"https://mcprack.example.com/proxy/mcp/{hana['server']}"
    assert entry["headers"] == {"Authorization": "Bearer {env:MCPRACK_TOKEN}"}


def test_opencode_config_with_oauth_has_no_header(app, client, hana):
    app.config["OAUTH_ENABLED"] = True
    _login(client)
    entry = client.get("/api/v1/me/config/opencode").get_json()["data"]["config"]["mcp"]["zabbix"]
    assert "headers" not in entry


def test_opencode_per_server_mode(app, client, hana):
    _login(client)
    config = client.get("/api/v1/me/config/opencode?mode=servers").get_json()["data"]["config"]
    assert list(config["mcp"]) == ["zabbix"]
    assert "/proxy/mcp/" in config["mcp"]["zabbix"]["url"]


def test_opencode_download_is_valid_json(app, client, hana):
    _login(client)
    response = client.get("/download/opencode")
    assert response.status_code == 200
    assert "opencode.json" in response.headers["Content-Disposition"]
    assert "mcp" in json.loads(response.get_data(as_text=True))


def test_view_opencode_shows_the_llm_block(app, client, hana):
    app.config.update(LLM)
    _login(client)
    html = client.get("/view/opencode").get_data(as_text=True)
    assert "opencode-llm-json" in html
    assert "X-MCPRack-Client" in html
    assert "mcprack/qwen3.5-9b" in html


def test_view_opencode_without_llm_has_no_llm_block(app, client, hana):
    _login(client)
    html = client.get("/view/opencode").get_data(as_text=True)
    assert "opencode mcp auth" in html
    assert "opencode-llm-json" not in html


def test_catalog_offers_opencode(app, client, hana):
    _login(client)
    auto = client.get("/client-config?app=opencode").get_data(as_text=True)
    assert "sudo apt install mcprack-sync-opencode" in auto
    html = client.get("/client-config?app=opencode&way=manual").get_data(as_text=True)
    assert "OpenCode" in html
    assert "/download/opencode" in html
