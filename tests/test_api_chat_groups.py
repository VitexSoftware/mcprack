"""Token-accessible server groups and group-scoped chat with MCP tools
(/api/v1/groups, /api/v1/chat/complete, /api/v1/chat/tool), used by mcprack-tui.

The browser chat at /chat/api/* stays session-only; the /api/v1 routes require
the chat:access scope so a proxy:access token cannot reach the chat relay."""

import json
import time
from types import SimpleNamespace

import pytest

from mcprack import chat, group_prepare, user_proxy
from mcprack.extensions import db
from mcprack.models import (
    ApiToken,
    ChatPreset,
    ChatPresetServer,
    ChatToolApproval,
    McpServer,
    User,
    UserServerSelection,
)

from test_chat import PW, TOOLS, erin  # noqa: F401 (shared fixture)


def _token(app, user_id, scopes=("chat:access", "llm:access")):
    with app.app_context():
        raw, token = ApiToken.generate("tui", user_id, scopes=list(scopes))
        db.session.add(token)
        db.session.commit()
    return {"Authorization": f"Bearer {raw}"}


def _group(app, owner_id, name, server_ids, scope="private"):
    with app.app_context():
        preset = ChatPreset(owner_id=owner_id, name=name, scope=scope)
        preset.entries = [ChatPresetServer(server_id=sid) for sid in server_ids]
        db.session.add(preset)
        db.session.commit()
        return preset.id


def _second_server(app, user_id, name="netbox"):
    with app.app_context():
        server = McpServer(name=name, label=name.title(), transport="stdio", command="/bin/true", enabled=True)
        db.session.add(server)
        db.session.commit()
        db.session.add(UserServerSelection(user_id=user_id, server_id=server.id))
        db.session.commit()
        return server.id


def test_group_crud_through_the_api(app, client, erin):
    headers = _token(app, erin["user"])
    sid = db.session.get(McpServer, 1).id
    resp = client.post("/api/v1/groups", headers=headers,
                       json={"name": "Monitoring", "server_ids": [sid]})
    assert resp.status_code == 201
    group = resp.get_json()["data"]["group"]
    assert group["name"] == "Monitoring" and group["server_ids"] == [sid]
    assert group["server_names"] == ["Zabbix"] and group["editable"] is True

    resp = client.get("/api/v1/groups", headers=headers)
    assert resp.status_code == 200
    assert [g["id"] for g in resp.get_json()["data"]] == [group["id"]]

    resp = client.put(f"/api/v1/groups/{group['id']}", headers=headers,
                      json={"name": "Ops"})
    assert resp.status_code == 200 and resp.get_json()["data"]["group"]["name"] == "Ops"

    resp = client.delete(f"/api/v1/groups/{group['id']}", headers=headers)
    assert resp.status_code == 200 and resp.get_json()["data"]["deleted"] == group["id"]
    assert client.get("/api/v1/groups", headers=headers).get_json()["data"] == []


def test_token_scope_and_browser_chat_guard(app, client, erin):
    sid = db.session.get(McpServer, 1).id
    group_id = _group(app, erin["user"], "Private", [sid])
    for scopes in (["config:read"], ["proxy:access"]):
        headers = _token(app, erin["user"], scopes)
        listed = client.get("/api/v1/groups", headers=headers)
        if scopes == ["config:read"]:  # sync tools: names to choose from, nothing else
            assert listed.get_json()["data"] == [{"id": group_id, "name": "Private"}]
        else:
            assert listed.status_code == 403
        assert client.post("/api/v1/groups", headers=headers,
                           json={"name": "Nope", "server_ids": [sid]}).status_code == 403
        resp = client.post("/api/v1/chat/complete", headers=headers,
                           json={"group": group_id, "messages": [{"role": "user", "content": "hi"}]})
        assert resp.status_code == 403 and resp.get_json()["error"]["code"] == "insufficient_scope"
        assert client.post("/api/v1/chat/tool", headers=headers,
                           json={"group": group_id, "name": "zabbix_host_get"}).status_code == 403
        # /chat/api/* remains session-only even with chat:access
        assert client.post("/chat/api/complete", headers=headers,
                           json={"messages": [{"role": "user", "content": "hi"}]}).status_code == 403

    chat_headers = _token(app, erin["user"])
    assert client.post("/chat/api/complete", headers=chat_headers,
                       json={"messages": [{"role": "user", "content": "hi"}]}).status_code == 403


def test_group_scoped_chat_reaches_only_group_tools_and_runs_them(app, client, erin):
    sid = db.session.get(McpServer, 1).id
    other = _second_server(app, erin["user"])
    group_id = _group(app, erin["user"], "Zabbix only", [sid])
    headers = _token(app, erin["user"])

    erin["calls"]["answer"] = {"choices": [{"message": {
        "role": "assistant", "content": "",
        "tool_calls": [{"id": "c1", "type": "function",
                        "function": {"name": "zabbix_host_get", "arguments": "{}"}}],
    }}]}
    resp = client.post("/api/v1/chat/complete", headers=headers,
                       json={"group": group_id, "model": "qwen",
                             "servers": [other],  # must be ignored in favour of the group
                             "messages": [{"role": "user", "content": "hosts?"}]})
    assert resp.status_code == 200
    data = resp.get_json()["data"]
    assert list(data["tools"]) == ["zabbix_host_get"]
    assert data["tools"]["zabbix_host_get"]["server_id"] == sid
    offered = {t["function"]["name"] for t in erin["calls"]["llm"][-1].get("tools", [])}
    assert "zabbix_host_get" in offered and "netbox_host_get" not in offered
    system = erin["calls"]["llm"][-1]["messages"][0]["content"]
    assert "Zabbix" in system and "Netbox" not in system

    tool = client.post("/api/v1/chat/tool", headers=headers,
                       json={"group": group_id, "name": "zabbix_host_get", "arguments": {}})
    assert tool.status_code == 200
    assert tool.get_json()["data"]["content"] == "host1\nhost2"
    assert "/proxy/mcp/chat/" in erin["calls"]["mcp"][-1][0]
    # A tool of a server outside the group is refused.
    denied = client.post("/api/v1/chat/tool", headers=headers,
                         json={"group": group_id, "name": "netbox_host_get", "arguments": {}})
    assert denied.status_code == 400


def test_another_users_private_group_is_not_visible_or_usable(app, client, erin):
    sid = db.session.get(McpServer, 1).id
    with app.app_context():
        other = User(username="frank", auth_type="local")
        other.set_password("frank-long-password-1")
        db.session.add(other)
        db.session.commit()
        other_id = other.id
    group_id = _group(app, other_id, "Frank's group", [sid])
    headers = _token(app, erin["user"])
    assert group_id not in [g["id"] for g in client.get("/api/v1/groups", headers=headers).get_json()["data"]]
    resp = client.post("/api/v1/chat/complete", headers=headers,
                       json={"group": group_id, "messages": [{"role": "user", "content": "hi"}]})
    assert resp.status_code == 404
    assert client.put(f"/api/v1/groups/{group_id}", headers=headers,
                      json={"name": "Stolen"}).status_code == 404
    assert client.delete(f"/api/v1/groups/{group_id}", headers=headers).status_code == 404
    assert erin["calls"]["llm"] == []


def test_chat_disabled_for_account_denies_group_chat(app, client, erin):
    sid = db.session.get(McpServer, 1).id
    group_id = _group(app, erin["user"], "Zabbix", [sid])
    with app.app_context():
        user = db.session.get(User, erin["user"])
        user.chat_allowed = False
        db.session.commit()
    headers = _token(app, erin["user"])
    assert client.get("/api/v1/groups", headers=headers).status_code == 200
    resp = client.post("/api/v1/chat/complete", headers=headers,
                       json={"group": group_id, "messages": [{"role": "user", "content": "hi"}]})
    assert resp.status_code == 403 and "chat is not enabled" in resp.get_json()["error"]["message"]
    assert erin["calls"]["llm"] == []


def test_group_responses_carry_no_signed_url(app, client, erin):
    """The signed aggregate URL is a credential that would outlive the token."""
    sid = db.session.get(McpServer, 1).id
    headers = _token(app, erin["user"], ["chat:access", "proxy:access"])
    created = client.post("/api/v1/groups", headers=headers,
                          json={"name": "Ops", "server_ids": [sid]}).get_json()["data"]["group"]
    updated = client.put(f"/api/v1/groups/{created['id']}", headers=headers,
                         json={"name": "Ops 2"}).get_json()["data"]["group"]
    listed = client.get("/api/v1/groups", headers=headers).get_json()["data"]
    for view in (created, updated, *listed):
        assert "aggregate_url_signed" not in view
        assert view["aggregate_url"].endswith(f"/proxy/mcp/aggregate/p/{created['id']}")


@pytest.mark.parametrize("value", [True, "true", 1, None])
def test_token_cannot_approve_a_tool_permanently(app, client, erin, value):
    sid = db.session.get(McpServer, 1).id
    group_id = _group(app, erin["user"], "Zabbix", [sid])
    resp = client.post("/api/v1/chat/tool", headers=_token(app, erin["user"]),
                       json={"group": group_id, "name": "zabbix_host_get", "arguments": {},
                             "always_approve": value})
    assert resp.status_code == 403
    assert ChatToolApproval.query.count() == 0
    assert all(method != "tools/call" for _, method, _ in erin["calls"]["mcp"])


def test_token_must_name_a_group(app, client, erin):
    headers = _token(app, erin["user"])
    body = {"messages": [{"role": "user", "content": "hi"}]}
    for path, extra in (("complete", body), ("tool", {"name": "zabbix_host_get"})):
        for group in (None, 0, ""):
            resp = client.post(f"/api/v1/chat/{path}", headers=headers, json={**extra, "group": group})
            assert resp.status_code == 400 and "group" in resp.get_json()["error"]["message"]
    assert erin["calls"]["llm"] == []


def test_chat_step_needs_llm_access_too(app, client, erin):
    group_id = _group(app, erin["user"], "Zabbix", [db.session.get(McpServer, 1).id])
    body = {"group": group_id, "messages": [{"role": "user", "content": "hi"}]}
    for scopes in (["chat:access"], ["llm:access"]):
        resp = client.post("/api/v1/chat/complete", headers=_token(app, erin["user"], scopes), json=body)
        assert resp.status_code == 403 and resp.get_json()["error"]["code"] == "insufficient_scope"
    assert erin["calls"]["llm"] == []


def test_group_lists_the_servers_its_chat_leaves_out(app, client, erin):
    sid = db.session.get(McpServer, 1).id
    other = _second_server(app, erin["user"])
    group_id = _group(app, erin["user"], "Both", [sid, other])
    headers = _token(app, erin["user"])

    def inactive():
        (group,) = client.get("/api/v1/groups", headers=headers).get_json()["data"]
        assert group["id"] == group_id and sorted(group["server_ids"]) == sorted([sid, other])
        return group["inactive_server_names"]

    assert inactive() == []
    app.config["CHAT_MAX_SERVERS"] = 1
    assert inactive() == ["Zabbix"]  # the chat takes servers by name
    app.config["CHAT_MAX_SERVERS"] = 12
    UserServerSelection.query.filter_by(user_id=erin["user"], server_id=other).delete()
    db.session.commit()
    assert inactive() == ["Netbox"]


def test_prepare_reports_each_server_and_clears_the_cached_error(app, client, erin, tmp_path, monkeypatch):
    monkeypatch.setattr(user_proxy, "STATE_DIR", tmp_path / "proxies")
    monkeypatch.setattr(user_proxy, "running_proxy_port", lambda user_id, server_id: 1234)
    jobs = []
    monkeypatch.setattr(group_prepare, "_pool", SimpleNamespace(submit=lambda *job: jobs.append(job)))
    sid = db.session.get(McpServer, 1).id
    other = _second_server(app, erin["user"])
    group_id = _group(app, erin["user"], "Ops", [sid, other])
    headers = _token(app, erin["user"])
    url = f"/api/v1/groups/{group_id}/prepare"

    def states():
        data = client.post(url, headers=headers).get_json()["data"]
        return data["pending"], {s["name"]: (s["state"], s["error"]) for s in data["servers"]}

    assert states() == (True, {"zabbix": ("starting", ""), "netbox": ("starting", "")})
    assert states()[0] is True and len(jobs) == 2  # not started twice

    def list_tools(url, timeout, limit):
        if url.endswith(failing):
            raise chat.probe.McpCallError("did not start")
        return [], False

    netbox_url = next(job[4] for job in jobs if job[2] == other)
    failing = netbox_url
    monkeypatch.setattr(chat, "_list_tools", list_tools)
    before = time.time() - 1
    for job in jobs:
        job[0](*job[1:])
    assert states() == (False, {"zabbix": ("ready", ""), "netbox": ("failed", "did not start")})
    assert len(jobs) == 2  # a fresh failure is not retried at once
    assert group_prepare.ready_since(erin["user"], sid, before)
    assert not group_prepare.ready_since(erin["user"], other, before)

    # an idle proxy which has been stopped is started again
    monkeypatch.setattr(user_proxy, "running_proxy_port", lambda user_id, server_id: None)
    assert states()[1]["zabbix"] == ("starting", "")

    assert client.post(url, headers=_token(app, erin["user"], ["proxy:access"])).status_code == 403
    assert client.post("/api/v1/groups/999/prepare", headers=headers).status_code == 404


def _manage(app, headers, tool, **arguments):
    with app.app_context():
        return app.test_client().post(
            "/mcp/management", headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": tool, "arguments": arguments}},
        ).get_json()


def test_management_tools_manage_groups_without_chat_access(app, client, erin):
    sid = db.session.get(McpServer, 1).id
    other = _second_server(app, erin["user"])
    # what the management server's relay and mcprack:manage OAuth tokens grant
    headers = _token(app, erin["user"], ["servers:read", "selections:manage"])

    created = _manage(app, headers, "mcprack_create_group", name="Graphics", server_ids=[sid])["result"]
    assert created["isError"] is False
    group_id = created["structuredContent"]["data"]["group"]["id"]

    updated = _manage(app, headers, "mcprack_update_group", group_id=group_id, server_ids=[sid, other])["result"]
    group = updated["structuredContent"]["data"]["group"]
    assert group["name"] == "Graphics" and sorted(group["server_ids"]) == sorted([sid, other])

    listed = _manage(app, headers, "mcprack_list_groups")["result"]["structuredContent"]["data"]
    assert [g["id"] for g in listed] == [group_id]
    assert "aggregate_url_signed" not in listed[0]

    # managing groups does not open the chat with their tools
    assert client.post("/api/v1/chat/tool", headers=headers,
                       json={"group": group_id, "name": "zabbix_host_get"}).status_code == 403
    assert client.post(f"/api/v1/groups/{group_id}/prepare", headers=headers).status_code == 403

    assert _manage(app, headers, "mcprack_delete_group", group_id=group_id)["result"]["isError"] is False
    assert _manage(app, headers, "mcprack_list_groups")["result"]["structuredContent"]["data"] == []


def test_management_group_tools_respect_scope_owner_and_subscription(app, client, erin):
    sid = db.session.get(McpServer, 1).id
    with app.app_context():
        stranger = User(username="mallory", auth_type="local")
        stranger.set_password(PW)
        unsubscribed = McpServer(name="hidden", label="Hidden", transport="stdio",
                                 command="/bin/true", enabled=True)
        db.session.add_all([stranger, unsubscribed])
        db.session.commit()
        stranger_id, unsubscribed_id = stranger.id, unsubscribed.id
    foreign = _group(app, stranger_id, "Foreign", [sid])

    read_only = _token(app, erin["user"], ["servers:read"])
    assert "error" in _manage(app, read_only, "mcprack_create_group", name="X", server_ids=[sid])

    headers = _token(app, erin["user"], ["servers:read", "selections:manage"])
    assert _manage(app, headers, "mcprack_update_group", group_id=foreign, name="Mine")["result"]["isError"] is True
    assert _manage(app, headers, "mcprack_delete_group", group_id=foreign)["result"]["isError"] is True
    assert _manage(app, headers, "mcprack_create_group", name="X",
                   server_ids=[unsubscribed_id])["result"]["isError"] is True


def test_group_for_everybody_needs_more_than_selections_manage(app, client, erin):
    sid = db.session.get(McpServer, 1).id
    with app.app_context():
        db.session.get(User, erin["user"]).is_admin = True
        db.session.commit()
    group_id = _group(app, erin["user"], "Everybody", [sid], scope="all")
    url = f"/api/v1/groups/{group_id}"

    weak = _token(app, erin["user"], ["servers:read", "selections:manage"])
    assert client.put(url, headers=weak, json={"name": "No"}).status_code == 403
    assert client.put(url, headers=weak, json={"scope": "private"}).status_code == 403
    assert client.delete(url, headers=weak).status_code == 403
    assert client.post("/api/v1/groups", headers=weak,
                       json={"name": "New", "scope": "all", "server_ids": [sid]}).status_code == 403

    strong = _token(app, erin["user"], ["selections:manage", "admin:write"])
    assert client.put(url, headers=strong, json={"name": "Yes"}).status_code == 200
