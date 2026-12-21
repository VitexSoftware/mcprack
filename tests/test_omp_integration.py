"""oh-my-pi (omp) as an mcprack client: mcp.json with a `${MCPRACK_TOKEN}`
bearer header (no secret in the file), consumed by mcprack-sync-omp."""
import json

import pytest

from mcprack import config_formats
from mcprack.extensions import db
from mcprack.models import McpServer, User, UserServerSelection

PW = "hana-long-password-1"
HEADERS = {"Authorization": "Bearer ${MCPRACK_TOKEN}"}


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
    response = client.get("/download/omp")
    assert response.status_code == 200
    assert "mcp.json" in response.headers["Content-Disposition"]
    return json.loads(response.get_data(as_text=True))["mcpServers"]


def test_render_omp_config():
    servers = [{"name": "a", "url": "https://x.example/a"}]
    assert config_formats.render_omp_config(servers) == {
        "mcpServers": {"a": {"type": "http", "url": "https://x.example/a", "headers": HEADERS}}
    }
    assert "headers" not in config_formats.render_omp_config(servers, header=False)["mcpServers"]["a"]


def test_download_uses_the_bearer_url_without_a_path_token(client, hana):
    entry = _download(client)["zabbix"]
    assert entry["headers"] == HEADERS
    assert entry["url"] == f"https://mcprack.example.com/proxy/mcp/{hana['server']}"


def test_download_has_no_header_with_oauth(app, client, hana):
    app.config["OAUTH_ENABLED"] = True
    assert "headers" not in _download(client)["zabbix"]


def test_pages_offer_omp(client, hana):
    client.post("/login", data={"username": "hana", "password": PW})
    page = client.get("/view/omp")
    assert page.status_code == 200
    assert "mcprack-sync-omp" in page.get_data(as_text=True)
