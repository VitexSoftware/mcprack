"""The home page as a dashboard: problems, own servers, client connection."""

import json
import time
from datetime import datetime, timezone

from mcprack import monitoring
from mcprack.extensions import db
from mcprack.models import AuditLogEntry, McpServer, UserServerAccessRequest, UserServerSelection


def _subscribe(app, user_id, name, **kwargs):
    with app.app_context():
        server = McpServer(name=name, label=name.title(), transport="stdio", command="/bin/true",
                           enabled=True, **kwargs)
        db.session.add(server)
        db.session.commit()
        db.session.add(UserServerSelection(user_id=user_id, server_id=server.id))
        db.session.commit()
        return server.id


def _snapshot(results, age=0):
    path, _ = monitoring._snapshot_paths()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "generated_at": int(time.time()) - age,
        "servers": [{"id": server_id, "ok": ok} for server_id, ok in results.items()],
    }))


def _login(client):
    from mcprack.models import User

    with client.application.app_context():
        user = User(username="dana", auth_type="local")
        user.set_password("pw")
        db.session.add(user)
        db.session.commit()
        user_id = user.id
    client.post("/login", data={"username": "dana", "password": "pw"})
    return user_id


def test_new_user_gets_the_three_steps(client):
    _login(client)
    body = client.get("/").get_data(as_text=True)
    assert "Get started in three steps" in body
    assert "Needs attention" not in body


def test_servers_without_a_group_are_listed_with_state(app, client):
    user_id = _login(client)
    ok = _subscribe(app, user_id, "alpha")
    down = _subscribe(app, user_id, "beta")
    _subscribe(app, user_id, "gamma", required_env_keys=["GAMMA_TOKEN"])
    _snapshot({ok: True, down: False})
    body = client.get("/").get_data(as_text=True)
    assert "dash-state-ok" in body
    assert "dash-state-down" in body
    assert "dash-state-needs_config" in body
    assert "Needs attention" in body
    assert "No client has connected yet." in body


def test_old_snapshot_is_ignored(app, client):
    user_id = _login(client)
    down = _subscribe(app, user_id, "beta")
    _snapshot({down: False}, age=2 * 24 * 3600)
    body = client.get("/").get_data(as_text=True)
    assert "dash-state-unknown" in body
    assert "Needs attention" not in body


def test_decided_request_and_last_client_contact(app, client):
    user_id = _login(client)
    server_id = _subscribe(app, user_id, "alpha")
    with app.app_context():
        other = McpServer(name="delta", label="Delta", transport="stdio", command="/bin/true", enabled=True)
        db.session.add(other)
        db.session.commit()
        db.session.add(UserServerAccessRequest(
            user_id=user_id, server_id=other.id, status="approved",
            resolved_at=datetime.now(timezone.utc)))
        db.session.add(AuditLogEntry(user_id=user_id, server_id=server_id, action="tool_call",
                                     timestamp=datetime(2026, 12, 30, 8, 15, tzinfo=timezone.utc)))
        db.session.commit()
    body = client.get("/").get_data(as_text=True)
    assert "Your access request was approved." in body
    assert "2026-12-30 08:15 UTC" in body


def test_page_view_never_probes(app, client, monkeypatch):
    user_id = _login(client)
    _subscribe(app, user_id, "alpha")
    monkeypatch.setattr(monitoring, "check_server", lambda *a, **k: (_ for _ in ()).throw(AssertionError("probe")))
    monkeypatch.setattr(monitoring, "get_snapshot", lambda *a, **k: (_ for _ in ()).throw(AssertionError("refresh")))
    assert client.get("/").status_code == 200
