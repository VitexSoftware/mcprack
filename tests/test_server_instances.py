"""Private instances of a catalog server (vitex#332)."""

from mcprack import catalog, server_instances
from mcprack.extensions import db
from mcprack.models import McpServer, UserServerPermission, UserServerSelection

from test_api_agent_management import _create_user, _login


def _email(app, **kwargs):
    with app.app_context():
        server = McpServer(
            name="email", label="Email", transport="stdio", command="/bin/true",
            enabled=True, allow_user_override=True, **kwargs,
        )
        db.session.add(server)
        db.session.commit()
        return server.id


def _create(client, parent_id, short_name="finance"):
    return client.post(f"/api/v1/me/servers/{parent_id}/instances", json={"short_name": short_name})


def test_instance_has_own_prefix_and_follows_parent(app, client):
    user_id = _create_user(app, "alice")
    parent_id = _email(app)
    _login(client, "alice")

    response = _create(client, parent_id)
    assert response.status_code == 201, response.get_json()
    data = response.get_json()["data"]
    assert data["tool_prefix"] == "email_finance"
    assert data["parent_id"] == parent_id
    instance_id = data["id"]

    with app.app_context():
        assert db.session.get(UserServerSelection, (user_id, instance_id)) is not None
        assert catalog._server_permission_allowed(user_id, instance_id)
        db.session.get(McpServer, parent_id).command = "/bin/false"
        db.session.commit()
        assert db.session.get(McpServer, instance_id).command == "/bin/false"

    # a disabled parent takes its instances with it
    with app.app_context():
        db.session.get(McpServer, parent_id).enabled = False
        db.session.commit()
        assert instance_id not in catalog._allowed_enabled_server_ids(user_id)


def test_instance_is_private_and_needs_access_to_the_parent(app, client):
    _create_user(app, "alice")
    bob_id = _create_user(app, "bob")
    parent_id = _email(app)
    with app.app_context():
        db.session.add(UserServerPermission(user_id=bob_id, server_id=parent_id, is_allowed=False))
        db.session.commit()
    _login(client, "alice")
    instance_id = _create(client, parent_id).get_json()["data"]["id"]

    bob = app.test_client()
    _login(bob, "bob")
    assert _create(bob, parent_id).status_code == 403
    assert bob.patch(f"/api/v1/me/instances/{instance_id}", json={"label": "x"}).status_code == 404
    assert bob.delete(f"/api/v1/me/instances/{instance_id}").status_code == 404
    assert bob.get(f"/api/v1/servers/{instance_id}").status_code == 404
    names = [s["name"] for s in bob.get("/api/v1/servers").get_json()["data"]]
    assert not [name for name in names if name.startswith("email-u")]
    with app.app_context():
        assert not catalog._server_permission_allowed(bob_id, instance_id)


def test_short_name_is_validated_and_unique(app, client):
    _create_user(app, "alice")
    parent_id = _email(app)
    _login(client, "alice")
    for bad in ("", "1x", "a__b", "a_", "x" * 13, "A B"):
        assert _create(client, parent_id, bad).status_code == 400, bad
    assert _create(client, parent_id).status_code == 201
    assert _create(client, parent_id).status_code == 409


def test_delete_instance_and_parent(app, client):
    _create_user(app, "alice")
    _create_user(app, "root", is_admin=True)
    parent_id = _email(app)
    _login(client, "alice")
    first = _create(client, parent_id).get_json()["data"]["id"]
    second = _create(client, parent_id, "vitex").get_json()["data"]["id"]

    assert client.delete(f"/api/v1/me/instances/{first}").status_code == 204

    admin = app.test_client()
    _login(admin, "root")
    assert admin.put(f"/api/v1/admin/servers/{second}", json={"label": "x"}).status_code == 409
    assert [i["owner"] for i in admin.get("/api/v1/admin/instances").get_json()["data"]] == ["alice"]
    with app.app_context():
        server_instances.teardown_all(db.session.get(McpServer, parent_id).instances)
        db.session.delete(db.session.get(McpServer, parent_id))
        db.session.commit()
        assert McpServer.query.count() == 0


def test_web_pages_create_and_hide_instances(app, client):
    _create_user(app, "alice")
    _create_user(app, "bob")
    parent_id = _email(app)
    with app.app_context():
        parent_uuid = db.session.get(McpServer, parent_id).uuid
    _login(client, "alice")

    response = client.post(f"/server/{parent_uuid}/instances", data={"short_name": "finance"})
    assert response.status_code == 302
    with app.app_context():
        instance_uuid = McpServer.query.filter_by(parent_id=parent_id).one().uuid
    for url in (response.location, f"/server/{instance_uuid}", f"/server/{parent_uuid}", "/servers", "/groups", "/"):
        assert client.get(url).status_code == 200, url

    bob = app.test_client()
    _login(bob, "bob")
    assert bob.get(f"/server/{instance_uuid}").status_code == 404
    assert "email_finance" not in bob.get("/servers").data.decode()


def test_generic_delete_and_cli_never_touch_the_parents_defaults(app, client, monkeypatch):
    _create_user(app, "alice")
    _create_user(app, "root", is_admin=True)
    parent_id = _email(app)
    _login(client, "alice")
    first = _create(client, parent_id, "one").get_json()["data"]
    second = _create(client, parent_id, "two").get_json()["data"]

    torn_down = []
    monkeypatch.setattr(server_instances, "teardown", lambda server: torn_down.append(server.id))
    written = []
    monkeypatch.setattr(
        "mcprack.secret_store.save_server_secrets", lambda server, values: written.append(server.id)
    )

    runner = app.test_cli_runner()
    for args in (["secret", "set", first["name"], "K"], ["secret", "unset", first["name"], "K"]):
        result = runner.invoke(args=args, input="v\nv\n")
        assert result.exit_code != 0 and "private instance" in result.output, result.output
    result = runner.invoke(args=["server", "delete", first["name"]], input="y\n")
    assert result.exit_code == 0, result.output
    assert torn_down == [first["id"]]
    assert written == []

    client = app.test_client()
    _login(client, "root")
    assert client.post("/api/v1/auth/reauth", json={"password": "pw"}).status_code // 100 == 2
    response = client.delete(f"/api/v1/admin/servers/{second['id']}")
    assert response.status_code == 204, response.get_json()
    assert torn_down == [first["id"], second["id"]]
