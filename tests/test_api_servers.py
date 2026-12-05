from mcprack.extensions import db
from mcprack.models import McpServer, User, UserServerPermission


def _create_user(app, username, is_admin=False):
    with app.app_context():
        user = User(username=username, auth_type="local", is_admin=is_admin)
        user.set_password("pw")
        db.session.add(user)
        db.session.commit()
        return user.id


def _login(client, username):
    return client.post("/login", data={"username": username, "password": "pw"})


def test_admin_server_crud_round_trip(app, client):
    _create_user(app, "admin", is_admin=True)
    _login(client, "admin")

    resp = client.post(
        "/api/v1/admin/servers",
        json={
            "name": "svc", "label": "Svc", "transport": "stdio",
            "command": "/bin/true", "enabled": True, "request_timeout": 300,
        },
    )
    assert resp.status_code == 201
    server_id = resp.get_json()["data"]["id"]

    resp = client.get(f"/api/v1/admin/servers/{server_id}")
    assert resp.status_code == 200
    assert resp.get_json()["data"]["name"] == "svc"
    assert resp.get_json()["data"]["request_timeout"] == 300

    resp = client.put(
        f"/api/v1/admin/servers/{server_id}",
        json={"label": "Updated Svc", "request_timeout": None},
    )
    assert resp.status_code == 200
    assert resp.get_json()["data"]["label"] == "Updated Svc"
    assert resp.get_json()["data"]["request_timeout"] is None

    resp = client.get(f"/api/v1/admin/servers/{server_id}")
    assert resp.get_json()["data"]["label"] == "Updated Svc"

    resp = client.delete(f"/api/v1/admin/servers/{server_id}")
    assert resp.status_code == 204

    resp = client.get(f"/api/v1/admin/servers/{server_id}")
    assert resp.status_code == 404
    assert resp.get_json()["error"]["code"] == "not_found"


def test_admin_server_rejects_invalid_request_timeout(app, client):
    _create_user(app, "admin", is_admin=True)
    _login(client, "admin")

    payload = {
        "name": "svc", "transport": "stdio", "command": "/bin/true",
        "enabled": True, "request_timeout": 0,
    }
    response = client.post("/api/v1/admin/servers", json=payload)

    assert response.status_code == 400
    assert "timeout" in response.get_json()["error"]["message"].lower()


def test_admin_server_create_requires_transport(app, client):
    _create_user(app, "admin", is_admin=True)
    _login(client, "admin")

    resp = client.post("/api/v1/admin/servers", json={"name": "svc"})
    assert resp.status_code == 400


def test_admin_server_create_rejects_http_without_url(app, client):
    _create_user(app, "admin", is_admin=True)
    _login(client, "admin")

    resp = client.post(
        "/api/v1/admin/servers",
        json={"name": "svc", "label": "Svc", "transport": "http", "enabled": True},
    )
    assert resp.status_code == 400
    assert "url" in resp.get_json()["error"]["message"].lower()


def test_admin_server_create_returns_warning_for_stdio_with_url(app, client):
    _create_user(app, "admin", is_admin=True)
    _login(client, "admin")

    resp = client.post(
        "/api/v1/admin/servers",
        json={
            "name": "svc",
            "label": "Svc",
            "transport": "stdio",
            "command": "/bin/true",
            "url": "http://example.test/mcp/",
            "enabled": True,
        },
    )
    assert resp.status_code == 201
    body = resp.get_json()["data"]
    assert body["url"] == "http://example.test/mcp/"
    assert any("ignore the URL" in w for w in body.get("warnings", []))


def test_non_admin_gets_json_403_not_html(app, client):
    _create_user(app, "alice", is_admin=False)
    _login(client, "alice")

    raw_token = client.post("/api/v1/tokens", json={"name": "ci"}).get_json()["data"]["token"]

    # See test_api_tokens.py::test_bearer_token_authenticates_without_cookies
    # for why this needs its own nested app context.
    with app.app_context():
        fresh = app.test_client()
        resp = fresh.get("/api/v1/admin/servers", headers={"Authorization": f"Bearer {raw_token}"})
    assert resp.status_code == 403
    body = resp.get_json()
    assert body["error"]["code"] == "forbidden"


def test_servers_list_respects_strict_permissions(app, client):
    user_id = _create_user(app, "alice", is_admin=False)
    _login(client, "alice")

    with app.app_context():
        app.config["STRICT_SERVER_PERMISSIONS"] = True
        allowed = McpServer(name="allowed", label="Allowed", transport="stdio", command="/bin/true", enabled=True)
        denied = McpServer(name="denied", label="Denied", transport="stdio", command="/bin/true", enabled=True)
        db.session.add_all([allowed, denied])
        db.session.commit()
        db.session.add(UserServerPermission(user_id=user_id, server_id=allowed.id, is_allowed=True))
        db.session.add(UserServerPermission(user_id=user_id, server_id=denied.id, is_allowed=False))
        db.session.commit()

    resp = client.get("/api/v1/servers")
    assert resp.status_code == 200
    names = {s["name"] for s in resp.get_json()["data"]}
    assert names == {"allowed"}
