from mcprack import client_apps
from tests.test_per_server_config import _setup


def test_selected_client_and_project_links(app, client):
    _setup(app, client)
    html = client.get("/client-config?app=cursor").get_data(as_text=True)
    assert 'href="https://cursor.com"' in html
    assert "github.com/VitexSoftware/mcprack-sync-cursor" in html
    assert "mcprack-sync-cursor configure --url" in html
    assert "config-json" not in html  # automatic tab
    for entry in client_apps.apps("cline"):
        assert f"client-logos/{entry['id']}.png" in html
        assert client.get(f"/static/client-logos/{entry['id']}.png").status_code == 200

    manual = client.get("/client-config?app=cursor&way=manual").get_data(as_text=True)
    assert 'id="config-json"' in manual and "mcpServers" in manual


def test_last_picked_client_is_remembered(app, client):
    _setup(app, client)
    client.get("/client-config?app=hermes")
    html = client.get("/client-config").get_data(as_text=True)
    assert 'href="https://github.com/NousResearch/hermes-agent"' in html


def test_unknown_client_falls_back_to_recommended(app, client):
    _setup(app, client)
    response = client.get("/client-config?app=nonsense")
    assert response.status_code == 200
    assert 'href="https://cline.bot"' in response.get_data(as_text=True)


def test_no_selected_servers_explains_itself(app, client):
    _setup(app, client, names=())
    html = client.get("/client-config?app=opencode").get_data(as_text=True)
    assert "config-json" not in html
    assert 'href="/servers"' in html


def test_allow_insecure_only_where_the_tool_knows_it(app):
    with app.test_request_context():
        assert "--allow-insecure" in client_apps.sync_commands("cline", "http://10.0.0.1")
        assert "--allow-insecure" not in client_apps.sync_commands("cursor", "http://10.0.0.1")
