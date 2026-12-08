"""Aggregate presets (named server groups): a named set of servers served at
its own aggregate URL (/proxy/mcp/aggregate/p/<id>), e.g. for a small model.
A group is limited by the user's ACL and by what they subscribe to: members they
do not subscribe to are inactive and are not served."""

from unittest.mock import patch

import pytest

from mcprack import catalog, composition_proxy
from mcprack.extensions import db
from mcprack.models import (
    ApiToken,
    ChatPreset,
    ChatPresetServer,
    ChatPresetShare,
    McpServer,
    User,
    UserServerPermission,
    UserServerSelection,
)

from test_oauth_proxy import oauth_app, oauth_client  # noqa: F401  (shared fixtures)


def _user(name):
    user = User(username=name, auth_type="local", is_admin=False)
    user.set_password("secret")
    db.session.add(user)
    db.session.commit()
    return user


def _server(name, selected_by=()):
    server = McpServer(name=name, label=name.title(), transport="http", url="http://127.0.0.1:9/mcp", enabled=True)
    db.session.add(server)
    db.session.commit()
    for user in selected_by:
        db.session.add(UserServerSelection(user_id=user.id, server_id=server.id))
    db.session.commit()
    return server


def _preset(owner, name, servers, scope="private", shared_with=()):
    preset = ChatPreset(owner_id=owner.id, name=name, scope=scope)
    preset.entries = [ChatPresetServer(server_id=server.id) for server in servers]
    preset.shares = [ChatPresetShare(user_id=user.id) for user in shared_with]
    db.session.add(preset)
    db.session.commit()
    return preset


def _bearer(user):
    raw, token = ApiToken.generate("agent", user.id, scopes=["proxy:access"])
    db.session.add(token)
    db.session.commit()
    return {"Authorization": f"Bearer {raw}"}


@pytest.fixture
def served(oauth_app):
    """Records what the composition would be started with, without spawning it."""
    calls = []

    def fake_ensure(user_id, connectors, fingerprint, preset_id=None):
        calls.append({"user_id": user_id, "labels": [c["label"] for c in connectors], "preset_id": preset_id,
                      "fingerprint": fingerprint})
        return 32123

    with patch.object(composition_proxy, "ensure_user_composition_proxy", side_effect=fake_ensure), patch(
        "mcprack.catalog._forward_to_user_proxy",
        return_value=oauth_app.response_class(b"ok", status=200),
    ):
        yield calls


def test_preset_aggregate_serves_the_subscribed_servers_of_the_group_only(oauth_app, oauth_client, served):
    alice = _user("alice")
    redmine = _server("redmine", selected_by=[alice])
    zabbix = _server("zabbix", selected_by=[alice])
    _server("abraflexi", selected_by=[alice])
    unselected = _server("nextcloud")
    preset = _preset(alice, "briefing", [redmine, zabbix, unselected])
    headers = _bearer(alice)

    assert oauth_client.post(f"/proxy/mcp/aggregate/p/{preset.id}", headers=headers).status_code == 200
    assert oauth_client.post("/proxy/mcp/aggregate", headers=headers).status_code == 200

    preset_call, full_call = served
    assert preset_call["preset_id"] == preset.id
    # the group is a subset of the subscription: the unsubscribed member is inactive
    assert preset_call["labels"] == [redmine.tool_prefix, zabbix.tool_prefix]
    assert unselected.tool_prefix not in preset_call["labels"]
    assert full_call["preset_id"] is None
    assert len(full_call["labels"]) == 3
    assert unselected.tool_prefix not in full_call["labels"]
    # own process per preset: a different fingerprint than the full aggregate
    assert preset_call["fingerprint"] != full_call["fingerprint"]
    # the group never changes the selection
    assert UserServerSelection.query.filter_by(user_id=alice.id, server_id=unselected.id).count() == 0


def test_preset_aggregate_never_reaches_a_server_the_acl_denies(oauth_app, oauth_client, served):
    alice = _user("alice")
    redmine = _server("redmine", selected_by=[alice])
    zabbix = _server("zabbix", selected_by=[alice])
    db.session.add(UserServerPermission(user_id=alice.id, server_id=redmine.id, is_allowed=True))
    db.session.add(UserServerPermission(user_id=alice.id, server_id=zabbix.id, is_allowed=False))
    db.session.commit()
    preset = _preset(alice, "mixed", [redmine, zabbix])

    assert oauth_client.post(f"/proxy/mcp/aggregate/p/{preset.id}", headers=_bearer(alice)).status_code == 200
    assert served[0]["labels"] == [redmine.tool_prefix]


def test_group_predefined_by_an_administrator_works_for_a_plain_user(oauth_app, oauth_client, served):
    admin = _user("boss")
    admin.is_admin = True
    bob = _user("bob")
    redmine = _server("redmine", selected_by=[bob])
    db.session.add(UserServerPermission(user_id=bob.id, server_id=redmine.id, is_allowed=True))
    db.session.commit()
    preset = _preset(admin, "starter", [redmine], scope="all")

    assert oauth_client.post(f"/proxy/mcp/aggregate/p/{preset.id}", headers=_bearer(bob)).status_code == 200
    assert served[0]["user_id"] == bob.id
    assert served[0]["labels"] == [redmine.tool_prefix]


def test_preset_of_someone_else_is_not_found(oauth_app, oauth_client, served):
    alice, bob = _user("alice"), _user("bob")
    server = _server("redmine", selected_by=[alice, bob])
    private = _preset(alice, "mine", [server])
    shared = _preset(alice, "shared", [server], scope="users", shared_with=[bob])
    for_all = _preset(alice, "everyone", [server], scope="all")
    headers = _bearer(bob)

    assert oauth_client.post(f"/proxy/mcp/aggregate/p/{private.id}", headers=headers).status_code == 404
    assert oauth_client.post("/proxy/mcp/aggregate/p/99999", headers=headers).status_code == 404
    assert oauth_client.post(f"/proxy/mcp/aggregate/p/{shared.id}", headers=headers).status_code == 200
    assert oauth_client.post(f"/proxy/mcp/aggregate/p/{for_all.id}", headers=headers).status_code == 200
    assert all(call["user_id"] == bob.id for call in served)


def test_preset_without_any_usable_server_is_refused(oauth_app, oauth_client, served):
    alice = _user("alice")
    denied = _server("nextcloud")
    db.session.add(UserServerPermission(user_id=alice.id, server_id=denied.id, is_allowed=False))
    db.session.commit()
    preset = _preset(alice, "empty", [denied])
    resp = oauth_client.post(f"/proxy/mcp/aggregate/p/{preset.id}", headers=_bearer(alice))
    assert resp.status_code == 403
    assert served == []


def test_group_with_only_unsubscribed_servers_serves_nothing(oauth_app, oauth_client, served):
    alice = _user("alice")
    preset = _preset(alice, "idle", [_server("nextcloud")])
    assert oauth_client.post(f"/proxy/mcp/aggregate/p/{preset.id}", headers=_bearer(alice)).status_code == 403
    assert served == []


def test_preset_aggregate_requires_bearer_and_names_its_resource(oauth_app, oauth_client):
    alice = _user("alice")
    preset = _preset(alice, "briefing", [_server("redmine", selected_by=[alice])])
    challenge = oauth_client.post(f"/proxy/mcp/aggregate/p/{preset.id}")
    assert challenge.status_code == 401
    assert f"/.well-known/oauth-protected-resource/proxy/mcp/aggregate/p/{preset.id}" in challenge.headers[
        "WWW-Authenticate"
    ]
    metadata = oauth_client.get(f"/.well-known/oauth-protected-resource/proxy/mcp/aggregate/p/{preset.id}").get_json()
    assert metadata["resource"] == f"https://mcprack.test/proxy/mcp/aggregate/p/{preset.id}"


def test_path_token_preset_url(oauth_app, oauth_client, served):
    alice = _user("alice")
    preset = _preset(alice, "briefing", [_server("redmine", selected_by=[alice])])
    with oauth_app.test_request_context():
        token = catalog._make_composition_token(alice)
    assert oauth_client.post(f"/proxy/mcp/aggregate/{token}/p/{preset.id}").status_code == 200
    assert oauth_client.post(f"/proxy/mcp/aggregate/not-a-token/p/{preset.id}").status_code == 403
    assert served[0]["preset_id"] == preset.id


def test_composition_state_is_kept_per_preset(tmp_path, monkeypatch):
    monkeypatch.setattr(composition_proxy, "STATE_DIR", tmp_path)
    assert composition_proxy._paths(7)["pid"].name == "u7-composition.pid"
    assert composition_proxy._paths(7, 3)["pid"].name == "u7p3-composition.pid"
    assert composition_proxy._base_port(7) != composition_proxy._base_port(7, 3)
    match = composition_proxy._STATE_NAME.match("u7p3-composition.pid")
    assert match.groups() == ("7", "3")
    assert composition_proxy._STATE_NAME.match("u7-composition.pid").groups() == ("7", None)

    stopped = []
    monkeypatch.setattr(composition_proxy, "_stop_locked", lambda user_id, paths: stopped.append(paths["pid"].name))
    for name in ("u7-composition.pid", "u7p3-composition.pid", "u7p4-composition.pid", "u8p3-composition.pid"):
        (tmp_path / name).write_text("1")
    composition_proxy.stop_user_composition(7)
    assert sorted(stopped) == ["u7-composition.pid", "u7p3-composition.pid", "u7p4-composition.pid"]


def test_cli_preset_set_list_delete(oauth_app):
    alice = _user("alice")
    _server("redmine", selected_by=[alice])
    _server("zabbix")
    runner = oauth_app.test_cli_runner()

    created = runner.invoke(args=["user", "preset", "set", "alice", "briefing", "--server", "redmine", "--server", "zabbix"])
    assert created.exit_code == 0, created.output
    preset = ChatPreset.query.filter_by(owner_id=alice.id, name="briefing").one()
    assert f"/proxy/mcp/aggregate/p/{preset.id}" in created.output
    assert "not selected, left out: zabbix" in created.output

    replaced = runner.invoke(args=["user", "preset", "set", "alice", "briefing", "--server", "redmine"])
    assert replaced.exit_code == 0, replaced.output
    db.session.expire_all()
    assert [entry.server.name for entry in ChatPreset.query.filter_by(name="briefing").one().entries] == ["redmine"]

    listed = runner.invoke(args=["user", "preset", "list", "alice"])
    assert "briefing" in listed.output and "redmine" in listed.output

    unknown = runner.invoke(args=["user", "preset", "set", "alice", "x", "--server", "nope"])
    assert unknown.exit_code != 0

    deleted = runner.invoke(args=["user", "preset", "delete", "alice", "briefing"])
    assert deleted.exit_code == 0, deleted.output
    assert ChatPreset.query.filter_by(owner_id=alice.id).count() == 0


def test_cli_preset_refuses_a_server_the_user_may_not_use(oauth_app):
    oauth_app.config["STRICT_SERVER_PERMISSIONS"] = True
    _user("alice")
    _server("secret")
    result = oauth_app.test_cli_runner().invoke(args=["user", "preset", "set", "alice", "p", "--server", "secret"])
    assert result.exit_code != 0
    assert "may not use" in result.output


def test_chat_preset_view_carries_its_aggregate_url(oauth_app):
    from mcprack import chat

    alice = _user("alice")
    server = _server("redmine", selected_by=[alice])
    preset = _preset(alice, "briefing", [server])
    with oauth_app.test_request_context():
        view = chat._preset_view(preset, alice, {server.id})
    assert view["aggregate_url"] == f"https://mcprack.test/proxy/mcp/aggregate/p/{preset.id}"


