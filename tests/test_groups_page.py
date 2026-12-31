"""The /groups overview: server groups with round member icons and links to
edit the group in place (pillbox editor; /servers?group=ID redirects here) and to chat with it (/chat/?group=ID)."""

from mcprack.extensions import db
from mcprack.models import (
    ChatPreset, ChatPresetServer, ChatPresetShare, McpServer, User, UserServerPermission, UserServerSelection)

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


# --- drag & drop: POST /servers/groups/move ---------------------------------


def _subscribed_server(user_id, name):
    server = _unsubscribed_server(name)
    db.session.add(UserServerSelection(user_id=user_id, server_id=server.id))
    db.session.commit()
    return server


def _members(app, group_id):
    with app.app_context():
        group = db.session.get(ChatPreset, group_id)
        return None if group is None else set(group.server_ids)


def _two_groups(app, erin):  # noqa: F811
    """Source holds zabbix + netbox, Target holds redmine."""
    with app.app_context():
        zabbix = McpServer.query.filter_by(name="zabbix").one()
        netbox = _subscribed_server(erin["user"], "netbox")
        redmine = _subscribed_server(erin["user"], "redmine")
        return {
            "zabbix": zabbix.id, "netbox": netbox.id, "redmine": redmine.id,
            "source": _group(erin["user"], "Source", [zabbix, netbox]),
            "target": _group(erin["user"], "Target", [redmine]),
        }


def _move(client, **body):
    body = {"from": body.pop("source", None), "to": body.pop("target", None), **body}
    return client.post("/servers/groups/move", json=body)


def test_unassigned_lists_only_subscribed_servers_outside_groups(client, app, erin):  # noqa: F811
    with app.app_context():
        zabbix = McpServer.query.filter_by(name="zabbix").one()
        _group(erin["user"], "Monitoring", [zabbix])
        free = _subscribed_server(erin["user"], "free").id
        other = _unsubscribed_server("other").id
        grouped = zabbix.id
    _login(client)
    html = client.get("/groups").get_data(as_text=True)
    section = html.split('id="group-unassigned"')[1].split("</section>")[0]
    assert f'data-server-id="{free}"' in section
    assert f'data-server-id="{grouped}"' not in section and f'data-server-id="{other}"' not in section


def test_move_between_groups(client, app, erin):  # noqa: F811
    ids = _two_groups(app, erin)
    _login(client)
    assert _move(client, server_id=ids["zabbix"], source=ids["source"], target=ids["target"]).status_code == 200
    assert _members(app, ids["source"]) == {ids["netbox"]}
    assert _members(app, ids["target"]) == {ids["redmine"], ids["zabbix"]}


def test_copy_keeps_the_source_and_removal_needs_no_target(client, app, erin):  # noqa: F811
    ids = _two_groups(app, erin)
    _login(client)
    response = _move(client, server_id=ids["zabbix"], source=ids["source"], target=ids["target"], copy=True)
    assert response.status_code == 200
    assert ids["zabbix"] in _members(app, ids["source"]) and ids["zabbix"] in _members(app, ids["target"])
    assert _move(client, server_id=ids["zabbix"], source=ids["source"]).status_code == 200
    assert _members(app, ids["source"]) == {ids["netbox"]}


def test_move_to_a_new_group(client, app, erin):  # noqa: F811
    ids = _two_groups(app, erin)
    _login(client)
    response = _move(client, server_id=ids["zabbix"], source=ids["source"], new_name="Fresh")
    assert response.status_code == 200
    assert _members(app, response.get_json()["group"]) == {ids["zabbix"]}
    assert _members(app, ids["source"]) == {ids["netbox"]}


def test_taken_name_changes_nothing(client, app, erin):  # noqa: F811
    ids = _two_groups(app, erin)
    _login(client)
    response = _move(client, server_id=ids["zabbix"], source=ids["source"], new_name="Target")
    assert response.status_code == 409 and "empty" not in response.get_json()
    assert _members(app, ids["source"]) == {ids["zabbix"], ids["netbox"]}


def test_last_server_needs_delete_empty(client, app, erin):  # noqa: F811
    ids = _two_groups(app, erin)
    _login(client)
    refused = _move(client, server_id=ids["redmine"], source=ids["target"], target=ids["source"])
    assert refused.status_code == 409 and refused.get_json()["empty"] is True
    assert _members(app, ids["source"]) == {ids["zabbix"], ids["netbox"]}
    assert _members(app, ids["target"]) == {ids["redmine"]}
    done = _move(client, server_id=ids["redmine"], source=ids["target"], target=ids["source"], delete_empty=True)
    assert done.status_code == 200 and done.get_json()["deleted"] == ids["target"]
    assert _members(app, ids["target"]) is None
    assert ids["redmine"] in _members(app, ids["source"])


def test_hidden_member_survives_a_move(client, app, erin):  # noqa: F811
    ids = _two_groups(app, erin)
    with app.app_context():
        hidden = _unsubscribed_server("hidden").id
        source = db.session.get(ChatPreset, ids["source"])
        source.entries.append(ChatPresetServer(server_id=hidden))
        for server_id in (ids["zabbix"], ids["netbox"], ids["redmine"]):
            db.session.add(UserServerPermission(user_id=erin["user"], server_id=server_id, is_allowed=True))
        db.session.add(UserServerPermission(user_id=erin["user"], server_id=hidden, is_allowed=False))
        db.session.commit()
    _login(client)
    assert _move(client, server_id=ids["zabbix"], source=ids["source"], target=ids["target"]).status_code == 200
    assert _members(app, ids["source"]) == {ids["netbox"], hidden}


def test_move_refusals_change_nothing(client, app, erin):  # noqa: F811
    ids = _two_groups(app, erin)
    with app.app_context():
        redmine = db.session.get(McpServer, ids["redmine"])
        extra = _unsubscribed_server()
        bob = _other()
        readonly = _group(bob.id, "Predefined", [redmine, extra], scope="all")
        private = _group(bob.id, "Secret", [redmine])
        extra_id = extra.id
    _login(client)
    for status, body in [
        (404, {"server_id": ids["zabbix"], "source": ids["source"], "target": readonly}),
        (404, {"server_id": ids["zabbix"], "source": ids["source"], "target": private}),
        (404, {"server_id": ids["redmine"], "source": readonly, "target": ids["source"]}),
        (400, {"server_id": extra_id, "target": ids["target"]}),
        (400, {"server_id": extra_id, "new_name": "Extra"}),
        (400, {"server_id": ids["redmine"], "source": ids["source"], "target": ids["target"]}),
        (400, {"server_id": ids["zabbix"], "source": ids["source"], "target": ids["source"]}),
        (400, {"server_id": ids["zabbix"]}),
    ]:
        assert _move(client, **body).status_code == status, body
    assert _members(app, ids["source"]) == {ids["zabbix"], ids["netbox"]}
    assert _members(app, ids["target"]) == {ids["redmine"]}
    # copying out of a read-only group is fine
    assert _move(client, server_id=ids["redmine"], source=readonly, target=ids["source"], copy=True).status_code == 200
    assert _members(app, readonly) == {ids["redmine"], extra_id}


def test_member_names_counts_sections_and_controls(client, app, erin):  # noqa: F811
    with app.app_context():
        server = McpServer.query.filter_by(name="zabbix").one()
        _group(erin["user"], "mine", [server])
        _group(_other().id, "theirs", [server], scope="all")
    _login(client)

    html = client.get("/groups").get_data(as_text=True)

    mine, others = html.split('id="groups-mine-title"')[1].split('id="groups-others-title"')
    others = others.split("</section>")[0]
    assert "<h3>mine</h3>" in mine and "<h3>theirs</h3>" in others
    for part in (mine, others):
        assert 'class="group-member-name">' in part
        assert "Servers in this group (1)" in part
    assert "group-member-remove" in mine and "group-add" in mine
    assert "group-member-remove" not in others and "group-add" not in others
