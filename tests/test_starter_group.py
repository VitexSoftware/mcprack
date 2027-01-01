"""Every user can manage mcprack through an agent (vitex#440)."""
from unittest.mock import patch

import pytest

from mcprack import accounts, admin, catalog
from mcprack.extensions import db
from mcprack.management_mcp import CATALOG_NAME
from mcprack.models import (
    ChatPreset,
    ChatPresetServer,
    ConfigTemplate,
    ConfigTemplateServer,
    McpServer,
    User,
    UserServerPermission,
    UserServerSelection,
)

PASSWORD = "Str0ng-Passphrase-for-tests"


@pytest.fixture
def server(app):
    app.config["STRICT_SERVER_PERMISSIONS"] = True
    item = McpServer(
        name=CATALOG_NAME, label="MCPRack Management", transport="http",
        url="http://127.0.0.1/mcp/management", enabled=True,
    )
    other = McpServer(name="other", label="Other", transport="stdio", command="/usr/bin/true", enabled=True)
    db.session.add_all([item, other])
    db.session.commit()
    return item


def _user(name="dana", is_admin=False):
    user = User(username=name, is_admin=is_admin, auth_type="local")
    user.set_password(PASSWORD)
    db.session.add(user)
    db.session.commit()
    return user


def _assert_ready(username, server):
    user = User.query.filter_by(username=username).one()
    assert server.id in catalog._allowed_enabled_server_ids(user.id)
    assert server.id in {s.id for s in catalog._selected_enabled_allowed_servers(user)}
    group = ChatPreset.query.filter_by(owner_id=user.id, name="MCPRack").one()
    assert group.scope == "private"
    assert group.server_ids == [server.id]


def _login(client, username):
    assert client.post("/login", data={"username": username, "password": PASSWORD}).status_code == 302


def test_cli_create(app, server):
    result = app.test_cli_runner().invoke(
        args=["user", "create", "--username", "dana", "--password", PASSWORD]
    )
    assert result.exit_code == 0, result.output
    _assert_ready("dana", server)


def test_create_admin(app, server):
    result = app.test_cli_runner().invoke(
        args=["create-admin", "--username", "root", "--password", PASSWORD]
    )
    assert result.exit_code == 0, result.output
    _assert_ready("root", server)


def test_web_and_api_create(app, client, server):
    app.config["ADMIN_REAUTH_SECONDS"] = 3600
    _user("boss", is_admin=True)
    _login(client, "boss")

    response = client.post("/admin/users/new", data={"username": "web", "password": PASSWORD})
    assert response.status_code == 302, response.data
    _assert_ready("web", server)

    response = client.post("/api/v1/admin/users", json={"username": "api", "password": PASSWORD})
    assert response.status_code == 201, response.get_json()
    _assert_ready("api", server)


def test_first_ldap_login_only(app, client, server):
    app.config["LDAP_ENABLED"] = True
    attrs = {"first_name": "Lada", "last_name": "P", "email": "lada@example.test"}
    with patch("mcprack.auth._ldap_authenticate", return_value=attrs):
        client.post("/login", data={"username": "lada", "password": "x"})
    _assert_ready("lada", server)

    # Deleting the group is the user's choice: the next login keeps it gone.
    db.session.delete(ChatPreset.query.filter_by(name="MCPRack").one())
    db.session.commit()
    with patch("mcprack.auth._ldap_authenticate", return_value=attrs):
        app.test_client().post("/login", data={"username": "lada", "password": "x"})
    assert ChatPreset.query.count() == 0


@pytest.mark.parametrize("strict", [True, False])
def test_other_servers_stay_as_they_were_and_repeat_is_harmless(app, server, strict):
    app.config["STRICT_SERVER_PERMISSIONS"] = strict
    user = _user()
    other = McpServer.query.filter_by(name="other").one()
    before = other.id in catalog._allowed_enabled_server_ids(user.id)

    assert accounts.provision_starter_group(user) == "added"
    db.session.commit()
    assert accounts.provision_starter_group(user) == "unchanged"
    db.session.commit()

    assert (other.id in catalog._allowed_enabled_server_ids(user.id)) is before
    assert UserServerSelection.query.count() == 1
    _assert_ready("dana", server)


def test_deny_is_kept(app, server):
    user = _user()
    db.session.add(UserServerPermission(user_id=user.id, server_id=server.id, is_allowed=False))
    db.session.commit()

    assert accounts.provision_starter_group(user) == "denied"
    assert UserServerSelection.query.count() == 0
    assert ChatPreset.query.count() == 0


def test_without_management_server_nothing_happens(app, server):
    server.enabled = False
    db.session.commit()
    assert accounts.provision_starter_group(_user()) == "unavailable"
    assert ChatPreset.query.count() == 0
    assert UserServerPermission.query.count() == 0


def test_own_group_of_the_same_name_is_left_alone(app, server):
    user = _user()
    other = McpServer.query.filter_by(name="other").one()
    group = ChatPreset(owner_id=user.id, name="MCPRack", scope="private")
    group.entries.append(ChatPresetServer(server_id=other.id))
    db.session.add(group)
    db.session.commit()

    accounts.provision_starter_group(user)
    db.session.commit()

    assert ChatPreset.query.one().server_ids == [other.id]


def test_cli_for_existing_accounts(app, server):
    _user("dana")
    denied = _user("eve")
    db.session.add(UserServerPermission(user_id=denied.id, server_id=server.id, is_allowed=False))
    db.session.commit()
    runner = app.test_cli_runner()

    result = runner.invoke(args=["user", "starter-group", "--all"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == ["dana\tadded", "eve\tdenied"]
    _assert_ready("dana", server)

    assert runner.invoke(args=["user", "starter-group", "dana"]).output == "dana\tunchanged\n"
    assert runner.invoke(args=["user", "starter-group"]).exit_code != 0


@pytest.mark.parametrize("allowed", [True, False])
def test_template_keeps_the_subscription_unless_it_denies(app, server, allowed):
    user = _user()
    accounts.provision_starter_group(user)
    template = ConfigTemplate(name="t", label="T")
    template.entries.append(ConfigTemplateServer(server_id=server.id, is_allowed=allowed, is_selected=False))
    db.session.add(template)
    db.session.commit()

    admin.apply_template_to_user(user, template)
    db.session.commit()

    assert (UserServerSelection.query.filter_by(user_id=user.id, server_id=server.id).count() == 1) is allowed


def test_agent_walkthrough_through_the_relay(app, server):
    """The group URL's member answers, and the agent can extend the group."""
    user = _user()
    accounts.provision_starter_group(user)
    other = McpServer.query.filter_by(name="other").one()
    db.session.add(UserServerPermission(user_id=user.id, server_id=other.id, is_allowed=True))
    db.session.commit()
    group_id = ChatPreset.query.one().id
    server_id, other_id = server.id, other.id
    with app.test_request_context():
        url = catalog._signed_proxy_relay_url(user, server, aggregate=True)
    path = "/" + url.split("/", 3)[3]

    def call(tool, arguments):
        with app.app_context():
            response = app.test_client().post(path, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            })
        assert response.status_code == 200, response.data
        result = response.get_json()["result"]
        assert not result.get("isError"), result
        return result

    assert "dana" in str(call("mcprack_get_profile", {}))
    assert "other" in str(call("mcprack_list_catalog", {}))
    call("mcprack_subscribe", {"server_id": other_id})
    call("mcprack_update_group", {"group_id": group_id, "server_ids": [server_id, other_id]})

    db.session.expire_all()
    group = db.session.get(ChatPreset, group_id)
    assert group.server_ids == sorted([server_id, other_id])
    assert {s.id for s in catalog._selected_enabled_allowed_servers(group.owner)} == {server_id, other_id}
