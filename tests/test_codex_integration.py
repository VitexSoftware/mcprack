"""OpenAI Codex as an mcprack client: `[mcp_servers]` tables for config.toml
that name MCPRACK_TOKEN instead of holding it, consumed by mcprack-sync-codex."""
import json
import tomllib

import pytest

from mcprack import config_formats
from mcprack.extensions import db
from mcprack.models import McpServer, User, UserServerSelection

PW = "hana-long-password-1"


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


def _download(client):
    client.post("/login", data={"username": "hana", "password": PW})
    response = client.get("/download/codex")
    assert response.status_code == 200
    assert response.mimetype == "application/toml"
    assert "config.toml" in response.headers["Content-Disposition"]
    return tomllib.loads(response.get_data(as_text=True))["mcp_servers"]


def test_toml_round_trip_of_awkward_names():
    servers = [
        {"name": name, "url": "https://x.example/a"}
        for name in ("plain", "c.d", "a b", 'q"uote', "back\\slash", "del\x7f", "žluťoučký")
    ]
    servers[0]["disabled"] = True
    config = config_formats.render_codex_config(servers)
    assert tomllib.loads(config_formats.codex_toml(config)) == config
    assert config["mcp_servers"]["plain"] == {
        "url": "https://x.example/a", "bearer_token_env_var": "MCPRACK_TOKEN", "enabled": False,
    }


def test_commands_use_names_codex_accepts():
    servers = [{"name": "my server", "url": "https://x.example/a?b=1&c=2"}]
    assert config_formats.codex_commands(servers) == [
        "codex mcp add my-server --url 'https://x.example/a?b=1&c=2' --bearer-token-env-var MCPRACK_TOKEN"
    ]
    assert config_formats.codex_commands(servers, header=False) == [
        "codex mcp add my-server --url 'https://x.example/a?b=1&c=2'",
        "codex mcp login my-server",
    ]


def test_download_names_the_token_variable(client, hana):
    assert _download(client)["zabbix"] == {
        "url": f"https://mcprack.example.com/proxy/mcp/{hana['server']}",
        "bearer_token_env_var": "MCPRACK_TOKEN",
    }


def test_download_has_no_token_variable_with_oauth(app, client, hana):
    app.config["OAUTH_ENABLED"] = True
    assert "bearer_token_env_var" not in _download(client)["zabbix"]


def test_api_answers_json_and_toml_text(client, hana):
    client.post("/login", data={"username": "hana", "password": PW})
    data = client.get("/api/v1/me/config/codex").get_json()
    data = data.get("data", data)
    assert data["filename"] == "config.toml"
    assert tomllib.loads(data["text"]) == data["config"]
    other = client.get("/api/v1/me/config/omp").get_json()
    assert "text" not in other.get("data", other)


@pytest.mark.parametrize("url", ["/view/codex", "/client-config?app=codex&way=manual"])
def test_pages_show_toml(client, hana, url):
    client.post("/login", data={"username": "hana", "password": PW})
    page = client.get(url).get_data(as_text=True)
    assert "[mcp_servers.&#34;zabbix&#34;]" in page
    assert "codex mcp add zabbix" in page


def test_client_page_offers_the_sync_tool(client, hana):
    client.post("/login", data={"username": "hana", "password": PW})
    page = client.get("/client-config?app=codex").get_data(as_text=True)
    assert "sudo apt install mcprack-sync-codex" in page


def test_admin_download_is_toml_too(app, client, hana):
    with app.app_context():
        admin = User(username="adm", auth_type="local", is_admin=True)
        admin.set_password(PW)
        db.session.add(admin)
        db.session.commit()
    client.post("/login", data={"username": "adm", "password": PW})
    response = client.get(f"/admin/users/{hana['user']}/config/codex/download")
    assert response.status_code == 200
    assert response.mimetype == "application/toml"
    assert "zabbix" in tomllib.loads(response.get_data(as_text=True))["mcp_servers"]
