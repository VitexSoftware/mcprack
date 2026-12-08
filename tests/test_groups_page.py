"""The /groups overview: server groups with round member icons and links to
edit the group in place (pillbox editor; /servers?group=ID redirects here) and to chat with it (/chat/?group=ID)."""

from mcprack.extensions import db
from mcprack.models import ChatPreset, ChatPresetServer, ChatPresetShare, McpServer, User, UserServerPermission

from test_chat import PW, _login, erin  # noqa: F401 - fixture


def _group(owner_id, name, servers, scope="private", shared_with=()):
    preset = ChatPreset(owner_id=owner_id, name=name, scope=scope)
    preset.entries = [ChatPresetServer(server_id=server.id) for server in servers]
    preset.shares = [ChatPresetShare(user_id=user_id) for user_id in shared_with]
    db.session.add(preset)
    db.session.commit()
    return preset.id


def _other(name="bob"):
    user = User(username=name, auth_type="local", is_admin=False)
    user.set_password(PW)
    db.session.add(user)
    db.session.commit()
    return user


def test_groups_page_requires_login(client, erin):  # noqa: F811
    assert client.get("/groups").status_code in (302, 401)


def test_groups_page_shows_round_icons_and_both_links(client, app, erin):  # noqa: F811
    with app.app_context():
        server = McpServer.query.filter_by(name="zabbix").one()
        group_id = _group(erin["user"], "Monitoring", [server])
        server_id = server.id
    _login(client)
    html = client.get("/groups").get_data(as_text=True)
    assert "Monitoring" in html
    assert f"/icon/server/{server_id}" in html and 'class="group-member"' in html
    assert f'data-group-id="{group_id}"' in html and "group-edit-open" in html
    assert f"/chat/?group={group_id}" in html


def test_groups_page_in_navigation(client, erin):  # noqa: F811
    _login(client)
    assert 'href="/groups"' in client.get("/").get_data(as_text=True)


def test_shared_group_of_someone_else_is_not_editable(client, app, erin):  # noqa: F811
    with app.app_context():
        server = McpServer.query.filter_by(name="zabbix").one()
        bob = _other()
        group_id = _group(bob.id, "Predefined", [server], scope="all")
        _group(bob.id, "Secret", [server], scope="private")
    _login(client)
    html = client.get("/groups").get_data(as_text=True)
    assert "Predefined" in html and "Secret" not in html
    assert "group-edit-open" not in html
    assert f"/chat/?group={group_id}" in html


def test_server_denied_by_acl_is_only_counted(client, app, erin):  # noqa: F811
    with app.app_context():
        allowed = McpServer.query.filter_by(name="zabbix").one()
        hidden = McpServer(name="hiddenone", label="Hiddenone", transport="stdio", command="/bin/true", enabled=True)
        db.session.add(hidden)
        db.session.commit()
        # an explicit ACL turns the default into an allow-list
        db.session.add(UserServerPermission(user_id=erin["user"], server_id=allowed.id, is_allowed=True))
        db.session.add(UserServerPermission(user_id=erin["user"], server_id=hidden.id, is_allowed=False))
        db.session.commit()
        _group(erin["user"], "Mixed", [allowed, hidden])
        hidden_id = hidden.id
    _login(client)
    html = client.get("/groups").get_data(as_text=True)
    assert f"/icon/server/{hidden_id}" not in html and "Hiddenone" not in html
    assert "1 not available to you" in html


def test_no_chat_link_when_chat_not_allowed(client, app, erin):  # noqa: F811
    with app.app_context():
        server = McpServer.query.filter_by(name="zabbix").one()
        group_id = _group(erin["user"], "Monitoring", [server])
        db.session.get(User, erin["user"]).chat_allowed = False
        db.session.commit()
    _login(client)
    html = client.get("/groups").get_data(as_text=True)
    assert "group-edit-open" in html and f"/chat/?group={group_id}" not in html


def test_empty_state(client, erin):  # noqa: F811
    _login(client)
    assert "No server groups yet." in client.get("/groups").get_data(as_text=True)


def test_chat_page_carries_the_requested_group(client, app, erin):  # noqa: F811
    with app.app_context():
        server = McpServer.query.filter_by(name="zabbix").one()
        group_id = _group(erin["user"], "Monitoring", [server])
    _login(client)
    assert f'data-initial-preset="{group_id}"' in client.get(f"/chat/?group={group_id}").get_data(as_text=True)
    assert 'data-initial-preset=""' in client.get("/chat/").get_data(as_text=True)


def test_old_servers_group_link_redirects_to_groups(client, erin):  # noqa: F811
    _login(client)
    response = client.get("/servers?group=3")
    assert response.status_code == 302 and response.headers["Location"].endswith("/groups?group=3")


def test_servers_page_no_longer_hosts_the_group_editor(client, erin):  # noqa: F811
    _login(client)
    body = client.get("/servers").get_data(as_text=True)
    assert "group-edit-bar" not in body and "server-groups.js" not in body
    assert 'href="/groups"' in body


def _unsubscribed_server(name="extra"):
    server = McpServer(name=name, label=name.title(), transport="stdio", command="/bin/true", enabled=True)
    db.session.add(server)
    db.session.commit()
    return server


def test_own_group_accepts_only_subscribed_servers(client, app, erin):  # noqa: F811
    with app.app_context():
        subscribed = McpServer.query.filter_by(name="zabbix").one().id
        extra = _unsubscribed_server().id
    _login(client)
    refused = client.post("/servers/groups", json={"name": "Mine", "server_ids": [extra]})
    assert refused.status_code == 400 and "subscribe" in refused.get_json()["error"]
    assert client.post("/servers/groups", json={"name": "Mine", "server_ids": [subscribed]}).status_code == 201


def test_unsubscribed_member_of_predefined_group_is_shown_inactive(client, app, erin):  # noqa: F811
    with app.app_context():
        extra = _unsubscribed_server()
        bob = _other()
        _group(bob.id, "Predefined", [extra], scope="all")
    _login(client)
    html = client.get("/groups").get_data(as_text=True)
    assert "group-member-inactive" in html and "not subscribed, inactive" in html
