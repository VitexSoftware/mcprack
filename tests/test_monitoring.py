import json
import re
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from mcprack import health, llm_gateway, monitoring, secret_store, user_proxy
from mcprack.extensions import db
from mcprack.models import LlmBackend, McpServer, User


@pytest.fixture(autouse=True)
def _serialise_probe_pool(monkeypatch):
    """check_servers() probes in a thread pool, and each worker opens its own
    app context and reads the McpServer row back. That is fine in production,
    where the engine pool hands every thread its own connection — but the test
    config is `sqlite:///:memory:`, for which Flask-SQLAlchemy uses a
    StaticPool holding ONE shared DBAPI connection. Two workers touching it at
    once intermittently yields sqlite3.InterfaceError, a session.get() that
    returns None for a row that exists, or an IndexError from inside the
    driver (measured: 19 of 60 runs with 6 servers). Nothing here asserts
    parallelism, so probe serially and keep these tests deterministic."""
    monkeypatch.setattr(monitoring, "_MAX_PARALLEL", 1)


def _server(**kw):
    server = McpServer(name="email", label="Email", transport="stdio", command="/bin/x", **kw)
    db.session.add(server)
    db.session.commit()
    return server


def _user():
    user = User(username="monitor")
    db.session.add(user)
    db.session.commit()
    return user


def test_endpoint_disabled_without_token(client):
    assert client.get("/health/servers").status_code == 404


def test_endpoint_requires_matching_bearer(app, client):
    app.config["MONITORING_TOKEN"] = "s3cret"
    assert client.get("/health/servers").status_code == 401
    assert client.get("/health/servers", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_endpoint_returns_snapshot(app, client):
    app.config["MONITORING_TOKEN"] = "s3cret"
    snap = {"servers": [], "total": 0, "failed": 0, "age_seconds": 3}
    with patch("mcprack.monitoring.get_snapshot", return_value=snap):
        resp = client.get("/health/servers", headers={"Authorization": "Bearer s3cret"})
    assert resp.status_code == 200
    assert resp.get_json()["failed"] == 0


def test_check_server_reports_zero_tools_as_failure(app):
    server, user = _server(), _user()
    with patch("mcprack.monitoring.user_proxy.ensure_user_server_proxy", return_value=4321), \
         patch("mcprack.monitoring.health.probe_tools", return_value=(False, 0, "backend serves no tools")):
        result = monitoring.check_server(server, user)
    assert result["ok"] is False
    assert result["tools"] == 0
    assert "no tools" in result["error"]


def test_check_server_reports_spawn_failure(app):
    server, user = _server(), _user()
    with patch(
        "mcprack.monitoring.user_proxy.ensure_user_server_proxy",
        side_effect=user_proxy.UserProxyError("failed its startup handshake"),
    ):
        result = monitoring.check_server(server, user)
    assert result["ok"] is False
    assert "startup handshake" in result["error"]


def test_check_server_healthy(app):
    server, user = _server(), _user()
    with patch("mcprack.monitoring.user_proxy.ensure_user_server_proxy", return_value=4321), \
         patch("mcprack.monitoring.health.probe_tools", return_value=(True, 18, None)):
        result = monitoring.check_server(server, user)
    assert (result["ok"], result["tools"]) == (True, 18)


def test_credential_error_keeps_the_cause_in_the_zabbix_item(app):
    server, user = _server(), _user()
    cause = "bw unlock failed: ErrorResponse { message: 'Rate limit exceeded' }"
    with patch("mcprack.monitoring.secret_store.resolve_server_env",
               side_effect=monitoring.vaultwarden.VaultwardenError(cause + " " + "x" * 400)):
        result = monitoring.check_server(server, user)
    assert result["ok"] is None
    assert "Rate limit exceeded" in result["error"]


def test_check_server_missing_required_env_is_unconfigured_not_failed(app):
    server, user = _server(required_env_keys_json='["IMAP_PASSWORD"]'), _user()
    with patch("mcprack.monitoring.user_proxy.ensure_user_server_proxy") as spawn:
        result = monitoring.check_server(server, user)
    spawn.assert_not_called()
    assert result["ok"] is None and result["error"] == "unconfigured"


def test_check_server_warm_proxy_never_resolves_credentials(app):
    """A running instance is probed on its port directly: no credential
    resolution, no spawn path — /health/servers refreshes periodically and
    must not be a periodic Vaultwarden client."""
    server, user = _server(), _user()
    with patch("mcprack.monitoring.user_proxy.running_proxy_port", return_value=4321), \
         patch("mcprack.monitoring.user_proxy.mark_proxy_used") as mark, \
         patch("mcprack.monitoring.user_proxy.ensure_user_server_proxy") as spawn, \
         patch("mcprack.monitoring.secret_store.resolve_server_env") as resolve, \
         patch("mcprack.monitoring.health.probe_tools", return_value=(True, 18, None)):
        result = monitoring.check_server(server, user)
    resolve.assert_not_called()
    spawn.assert_not_called()
    mark.assert_called_once_with(user.id, server.id)
    assert (result["ok"], result["tools"]) == (True, 18)


def test_check_server_warm_but_broken_falls_back_to_restart(app):
    """A warm instance failing the handshake goes through the full start
    path, which resolves credentials (a server start) and restarts it."""
    server, user = _server(), _user()
    with patch("mcprack.monitoring.user_proxy.running_proxy_port", return_value=4321), \
         patch("mcprack.monitoring.secret_store.resolve_server_env", return_value={"X": "1"}), \
         patch("mcprack.monitoring.user_proxy.ensure_user_server_proxy", return_value=4322) as spawn, \
         patch("mcprack.monitoring.health.probe_tools",
               side_effect=[(False, 0, "connection refused"), (True, 18, None)]):
        result = monitoring.check_server(server, user)
    spawn.assert_called_once()
    assert (result["ok"], result["tools"]) == (True, 18)


def test_check_servers_resolves_only_cold_and_network_servers(app):
    """Warm instances are excluded from the batched credential lookup."""
    warm = McpServer(name="warm", label="Warm", transport="stdio", command="/bin/x")
    cold = McpServer(name="cold", label="Cold", transport="stdio", command="/bin/x")
    db.session.add_all([warm, cold])
    db.session.commit()
    user = _user()
    app.config["MONITORING_USER_ID"] = user.id
    ports = {user.id: {warm.id: 4001}}

    with patch("mcprack.monitoring.user_proxy.running_proxy_port",
               side_effect=lambda uid, sid: ports.get(uid, {}).get(sid)), \
         patch("mcprack.monitoring.resolve_envs",
               return_value={cold.id: ({"E": "1"}, None)}) as batch, \
         patch("mcprack.monitoring.check_server") as probe:
        probe.side_effect = lambda server, user, env=None: {
            "id": server.id, "name": server.name, "transport": server.transport,
            "ok": True, "tools": 1, "latency_ms": 1, "error": None,
        }
        snapshot = monitoring.check_servers(app)

    batch.assert_called_once()
    assert [s.id for s in batch.call_args[0][0]] == [cold.id]
    probe_calls = {c.args[0].id for c in probe.call_args_list}
    assert probe_calls == {warm.id, cold.id}
    assert snapshot["total"] == 2 and snapshot["failed"] == 0


def _unconfigured_early(server):
    return (None, {
        "id": server.id, "name": server.name, "transport": server.transport,
        "ok": None, "tools": None, "latency_ms": 0, "error": "unconfigured",
    })


def test_check_servers_caches_unconfigured_verdict(app):
    """A cold server the monitoring user cannot start resolves once, then
    its unconfigured verdict is served from the negative cache without a
    Vaultwarden lookup."""
    cold = McpServer(name="cold", label="Cold", transport="stdio", command="/bin/x",
                     required_env_keys_json='["PW"]')
    db.session.add(cold)
    db.session.commit()
    user = _user()
    app.config["MONITORING_USER_ID"] = user.id

    with patch("mcprack.monitoring.resolve_envs",
               return_value={cold.id: _unconfigured_early(cold)}) as batch:
        first = monitoring.check_servers(app)
    batch.assert_called_once()
    assert first["servers"][0]["ok"] is None and first["servers"][0]["error"] == "unconfigured"

    with patch("mcprack.monitoring.resolve_envs") as batch:
        second = monitoring.check_servers(app)
    batch.assert_not_called()
    assert second["servers"][0]["ok"] is None and second["servers"][0]["error"] == "unconfigured"


def test_unconfigured_verdict_invalidated_by_server_edit(app):
    cold = McpServer(name="cold", label="Cold", transport="stdio", command="/bin/x",
                     required_env_keys_json='["PW"]')
    db.session.add(cold)
    db.session.commit()
    user = _user()
    app.config["MONITORING_USER_ID"] = user.id
    # Verdict recorded against an older config fingerprint (pre-edit).
    monitoring._write_unconfigured({str(cold.id): {
        "ts": time.time(), "fp": json.dumps({"command": "/bin/old"}),
    }})

    with patch("mcprack.monitoring.resolve_envs",
               return_value={cold.id: _unconfigured_early(cold)}) as batch:
        result = monitoring.check_servers(app)
    batch.assert_called_once()
    assert result["servers"][0]["error"] == "unconfigured"


def test_unconfigured_verdict_expires(app):
    cold = McpServer(name="cold", label="Cold", transport="stdio", command="/bin/x",
                     required_env_keys_json='["PW"]')
    db.session.add(cold)
    db.session.commit()
    user = _user()
    app.config["MONITORING_USER_ID"] = user.id
    monitoring._write_unconfigured({str(cold.id): {
        "ts": time.time() - monitoring._UNCONFIGURED_TTL - 1, "updated_at": None,
    }})

    with patch("mcprack.monitoring.resolve_envs",
               return_value={cold.id: _unconfigured_early(cold)}) as batch:
        result = monitoring.check_servers(app)
    batch.assert_called_once()
    assert result["servers"][0]["error"] == "unconfigured"


def test_get_snapshot_is_pending_then_served_from_shared_file(app):
    app.config["MONITORING_USER_ID"] = 1
    with patch("mcprack.monitoring.threading.Thread") as thread:
        first = monitoring.get_snapshot(app)
        # A second worker asking while the first holds the flock must not
        # start another refresh.
        second = monitoring.get_snapshot(app)
    assert first["pending"] is True and second["pending"] is True
    thread.assert_called_once()

    path, _ = monitoring._snapshot_paths()
    path.write_text(json.dumps({"generated_at": time.time(), "servers": [], "total": 0, "failed": 0}))
    with patch("mcprack.monitoring.threading.Thread") as thread:
        cached = monitoring.get_snapshot(app)
    assert "pending" not in cached and cached["age_seconds"] >= 0
    thread.assert_not_called()


def _rpc(responses):
    """Fake health._send/probe HTTP layer: initialize then tools/list."""
    class Resp:
        def __init__(self, status, body, sid="sid"):
            self.status, self._b, self._sid = status, body.encode(), sid
        def read(self): return self._b
        def getheader(self, _): return self._sid
    it = iter(responses)
    class Conn:
        def __init__(self, *a, **k): pass
        def request(self, *a, **k): self.r = next(it)
        def getresponse(self): return self.r
        def close(self): pass
    return Conn, Resp


def test_probe_tools_empty_list_is_failure():
    _, Resp = _rpc([])
    init = Resp(200, '{"jsonrpc":"2.0","id":1,"result":{}}')
    lst = Resp(200, 'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"tools":[]}}\n')
    Conn, _ = _rpc([init, lst])
    with patch("mcprack.health.http.client.HTTPConnection", Conn):
        ok, count, error = health.probe_tools("127.0.0.1", 1)
    assert (ok, count) == (False, 0)
    assert "no tools" in error


def test_probe_tools_counts_tools():
    _, Resp = _rpc([])
    init = Resp(200, '{"jsonrpc":"2.0","id":1,"result":{}}')
    lst = Resp(200, '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"a"},{"name":"b"}]}}')
    Conn, _ = _rpc([init, lst])
    with patch("mcprack.health.http.client.HTTPConnection", Conn):
        assert health.probe_tools("127.0.0.1", 1) == (True, 2, None)


def test_relay_flags_empty_tools_list():
    from mcprack.catalog import _is_empty_tools_list

    body = b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
    assert _is_empty_tools_list(body, b'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"tools":[]}}\n')
    assert not _is_empty_tools_list(body, b'{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"a"}]}}')
    assert not _is_empty_tools_list(b'{"method":"initialize"}', b'{"result":{"tools":[]}}')
    assert not _is_empty_tools_list(body, b"not json")


def test_spawn_probe_requires_tools_when_asked():
    import json as _json

    body = _json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode()

    class Resp:
        status = 200
        def read(self): return body
        def getheader(self, name): return None

    class Conn:
        def __init__(self, *a, **k): pass
        def request(self, *a, **k): pass
        def getresponse(self): return Resp()
        def close(self): pass

    with patch("mcprack.user_proxy.http.client.HTTPConnection", Conn):
        with patch("mcprack.user_proxy.health.probe_tools", return_value=(False, 0, "no tools")):
            assert user_proxy._probe_upstream_health(1234, require_tools=True) is False
        with patch("mcprack.user_proxy.health.probe_tools", return_value=(True, 3, None)):
            assert user_proxy._probe_upstream_health(1234, require_tools=True) is True
        # Recheck path (no require_tools) must not pay for tools/list.
        with patch("mcprack.user_proxy.health.probe_tools") as deep:
            assert user_proxy._probe_upstream_health(1234) is True
        deep.assert_not_called()


def test_resolve_server_envs_uses_one_unlock_and_one_list_for_all_servers(app):
    from unittest.mock import MagicMock
    from mcprack import secret_store

    def srv(i, name):
        return SimpleNamespace(
            id=i, name=name, env_config={"E": name}, vault_item=f"MCP-{name}", user_vault_item=f"MCP-{name}",
            vault_item_id=None, env_var_names=["PW"], url=None, auth_env_key=None,
        )

    servers = [srv(1, "a"), srv(2, "b"), srv(3, "c")]
    user = SimpleNamespace(id=9, username="mon")
    notes = {"MCP-a": ("ida", "PW=1"), "MCP-b": ("idb", "PW=2\n"), "MCP-b-user-mon": ("x", "PW=22")}

    with app.app_context():
        with patch("mcprack.secret_store.is_vaultwarden_configured", return_value=True), \
             patch("mcprack.secret_store._get_cached_secrets", return_value=None), \
             patch("mcprack.secret_store._set_cached_secrets"), \
             patch("mcprack.secret_store.audit.log_audit_event"), \
             patch("mcprack.secret_store.vaultwarden._serialized", MagicMock()), \
             patch("mcprack.secret_store.vaultwarden.unlock", return_value="sess") as unlock, \
             patch("mcprack.secret_store.vaultwarden.lock") as lock, \
             patch("mcprack.secret_store.vaultwarden.list_notes", return_value=notes) as lst, \
             patch("mcprack.extensions.db.session.commit"):
            out = secret_store.resolve_server_envs(servers, user=user)

    assert (unlock.call_count, lst.call_count, lock.call_count) == (1, 1, 1)
    assert out[1] == {"E": "a", "PW": "1"}
    assert out[2] == {"E": "b", "PW": "22"}  # per-user override wins
    assert out[3] == {"E": "c"}              # no vault item: empty, no extra lookup
    assert servers[0].vault_item_id == "ida" and servers[2].vault_item_id is None


# --- LLM engines ----------------------------------------------------------------------------


def _backend(name, url, **kw):
    row = LlmBackend(name=name, base_url=url, **kw)
    db.session.add(row)
    db.session.commit()
    return row


def _models(up, path):
    if "down" in up["base_url"]:
        raise OSError("connection refused")
    return {"data": [{"id": "m1"}, {"id": "m2"}]}


@pytest.fixture
def no_env_llm(app, monkeypatch):
    """Only what the test configures, and no real network traffic."""
    app.config.update(LLM_UPSTREAM_BASE_URL="", LLM_OPENROUTER_API_KEY="", LLM_OPENROUTER_API_KEY_FILE="",
                      RECOMMENDED_LLM_BASE_URL="", RECOMMENDED_LLM_MODEL="")
    monkeypatch.setattr(llm_gateway, "_upstream_get", _models)
    return app


def test_check_llm_reports_up_and_down_but_not_disabled(no_env_llm):
    _backend("good", "http://good.example/v1")
    _backend("bad", "http://down.example/v1")
    _backend("off", "http://down.example/off", enabled=False)
    results = {r["id"]: r for r in monitoring.check_llm(no_env_llm)}
    assert set(results) == {"backend-good", "backend-bad"}
    assert (results["backend-good"]["ok"], results["backend-good"]["models"]) == (True, 2)
    assert results["backend-bad"]["ok"] is False
    assert "connection refused" in results["backend-bad"]["error"]


def test_check_llm_reports_env_backend_without_secrets(no_env_llm):
    no_env_llm.config.update(LLM_UPSTREAM_BASE_URL="http://user:pw@down.example/v1",
                             LLM_UPSTREAM_API_KEY="sk-very-secret")
    [result] = monitoring.check_llm(no_env_llm)
    assert result["base_url"] == "http://down.example/v1"
    assert "sk-very-secret" not in json.dumps(result) and "pw@" not in json.dumps(result)


def test_check_llm_reports_backend_with_unreadable_key(no_env_llm):
    _backend("locked", "http://good.example/v1", api_key_encrypted="garbage")
    with patch("mcprack.llm_backends.api_key", side_effect=secret_store.SecretStoreError("bad key")):
        [result] = monitoring.check_llm(no_env_llm)
    assert (result["id"], result["ok"]) == ("backend-locked", False)


@pytest.mark.parametrize("url, expected", [
    ("http://down.example/v1", ["recommended"]),
    ("http://127.0.0.1:11434/v1", []),
    ("http://localhost:11434/v1", []),
])
def test_check_llm_recommended(no_env_llm, url, expected):
    no_env_llm.config.update(RECOMMENDED_LLM_BASE_URL=url, RECOMMENDED_LLM_MODEL="m1")
    assert [r["id"] for r in monitoring.check_llm(no_env_llm)] == expected


def test_check_llm_does_not_repeat_the_recommended_backend(no_env_llm):
    no_env_llm.config.update(LLM_UPSTREAM_BASE_URL="http://good.example/v1",
                             RECOMMENDED_LLM_BASE_URL="http://good.example/v1/", RECOMMENDED_LLM_MODEL="m1")
    assert len(monitoring.check_llm(no_env_llm)) == 1


def _refreshed(app, tmp_path):
    with patch("mcprack.monitoring._snapshot_paths",
               return_value=(tmp_path / "m.json", tmp_path / "m.lock")):
        monitoring._refresh(app, open(tmp_path / "m.lock", "w"))
    return json.loads((tmp_path / "m.json").read_text())


def test_refresh_keeps_llm_when_server_probing_fails(app, tmp_path):
    down = [{"id": "backend-x", "ok": False}]
    with patch("mcprack.monitoring.check_servers", side_effect=RuntimeError("no monitoring user")), \
         patch("mcprack.monitoring.check_llm", return_value=down):
        snapshot = _refreshed(app, tmp_path)
    assert (snapshot["llm"], snapshot["llm_failed"]) == (down, 1)
    assert "no monitoring user" in snapshot["error"]


def test_refresh_keeps_servers_when_llm_check_fails(app, tmp_path):
    servers = {"generated_at": 1, "servers": [{"id": 1}], "total": 1, "failed": 0}
    with patch("mcprack.monitoring.check_servers", return_value=dict(servers)), \
         patch("mcprack.monitoring.check_llm", side_effect=OSError("key file")):
        snapshot = _refreshed(app, tmp_path)
    assert (snapshot["total"], snapshot["llm"], snapshot["llm_failed"]) == (1, [], 0)
    assert "key file" in snapshot["llm_error"]


def test_zabbix_template_is_consistent():
    text = (Path(__file__).parent.parent / "zabbix" / "template_mcprack.yaml").read_text()
    uuids = re.findall(r"uuid: (\S+)", text)
    assert len(uuids) == len(set(uuids))
    keys = set(re.findall(r"key: '?([^'\n]+?)'?\n", text))
    for key in re.findall(r"/MCPrack by HTTP/(mcprack\.[^,)]+)", text):
        assert key in keys


@pytest.mark.parametrize("base_url, api_key, secret", [
    ("http://bob:s3cretpw@127.0.0.1/v1", "", "s3cretpw"),
    ("http://127.0.0.1:9/v1", "sk-secret\nkey", "sk-secret"),
])
def test_llm_check_error_never_quotes_a_secret(app, base_url, api_key, secret):
    up = {"base_url": base_url, "api_key": api_key, "timeout": 2.0, "headers": {}}
    with app.app_context():
        check = llm_gateway._check_upstream("x", up)
    assert check["ok"] is False
    assert check["error"] == "invalid URL or API key format"
    assert secret not in check["error"]
