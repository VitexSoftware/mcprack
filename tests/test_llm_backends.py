"""Several local LLM backends behind the gateway (llm_backends.py), against fake
llama.cpp servers that speak real HTTP."""

import json
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from mcprack import llm_backends, llm_gateway
from mcprack.endpoint_policy import destination_errors
from mcprack.extensions import db
from mcprack.models import ApiToken, LlmBackend, LlmInflight, LlmModel, LlmUsage, User


class FakeLlama(ThreadingHTTPServer):
    """A llama-server router: `GET /v1/models` and `POST /v1/chat/completions`."""

    daemon_threads = True

    def __init__(self, models, loaded=()):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.models, self.loaded = list(models), set(loaded)
        self.context = 32768
        self.status, self.delay, self.calls, self.keys = 200, 0.0, [], []
        threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}/v1"

    def handle_error(self, request, client_address):
        pass  # a caller that gave up waiting


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, body, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        server = self.server
        server.keys.append(self.headers.get("Authorization"))
        self._send(200, json.dumps({"data": [
            {"id": m, "context_length": server.context,
             "status": {"value": "loaded" if m in server.loaded else "unloaded"}}
            for m in server.models
        ]}).encode())

    def do_POST(self):
        server = self.server
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        server.calls.append(payload)
        server.keys.append(self.headers.get("Authorization"))
        time.sleep(server.delay)
        if server.status != 200:
            return self._send(server.status, b'{"error": {"message": "no"}}')
        usage = {"prompt_tokens": 10, "completion_tokens": 2}
        if payload.get("stream"):
            chunks = [{"model": payload["model"], "choices": [{"index": 0, "delta": {"content": "hi"}}]},
                      {"model": payload["model"], "choices": [], "usage": usage}]
            body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
            return self._send(200, body.encode(), "text/event-stream")
        self._send(200, json.dumps({"model": payload["model"], "usage": usage, "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}
        ]}).encode())


@pytest.fixture
def servers():
    started = []

    def start(models, **kwargs):
        server = FakeLlama(models, **kwargs)
        started.append(server)
        return server

    yield start
    for server in started:
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def _forget():
    llm_backends.reset_state()


@pytest.fixture
def key(app):
    app.config["LLM_UPSTREAM_BASE_URL"] = ""
    user = User(username="alice", auth_type="local")
    user.set_password("pw")
    db.session.add(user)
    db.session.commit()
    raw, token = ApiToken.generate("llm:cline", user.id, scopes=["llm:access"])
    db.session.add(token)
    db.session.commit()
    return {"Authorization": f"Bearer {raw}"}


def add_backend(name, server, **data):
    return llm_backends.save_backend(None, {"name": name, "base_url": server.url, **data})


def sync_and_enable():
    result = llm_gateway.sync_upstream_models()
    for model in LlmModel.query.all():
        model.enabled = True
    db.session.commit()
    return result


def chat(client, key, model="shared", **extra):
    return client.post("/llm/v1/chat/completions", headers=key,
                       json={"model": model, "messages": [{"role": "user", "content": "x"}], **extra})


def used():
    return [row.backend for row in LlmUsage.query.order_by(LlmUsage.id).all()]


def busy(name, calls=1):
    row = LlmBackend.query.filter_by(name=name).one()
    for _ in range(calls):
        db.session.add(LlmInflight(backend_id=row.id, expires_at=datetime.now(timezone.utc) + timedelta(minutes=5)))
    db.session.commit()


def closed_url():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}/v1"


def test_each_model_goes_to_the_machine_that_has_it(client, key, servers):
    one, two = servers(["small"]), servers(["big"])
    add_backend("one", one)
    add_backend("two", two)
    assert sync_and_enable()["created"] == ["small", "big"]
    assert chat(client, key, "big").status_code == 200
    assert chat(client, key, "small").status_code == 200
    assert [c["model"] for c in two.calls] == ["big"]
    assert used() == ["two", "one"]
    assert LlmInflight.query.count() == 0


def test_a_shared_model_is_listed_once_and_load_is_spread(client, key, servers):
    one, two = servers(["shared"]), servers(["shared"])
    add_backend("one", one, max_parallel=1)
    add_backend("two", two, max_parallel=1)
    sync_and_enable()
    assert [m["id"] for m in client.get("/llm/v1/models", headers=key).get_json()["data"]] == ["shared"]
    busy("one")
    chat(client, key)
    assert used() == ["two"]


def test_a_conversation_stays_on_its_machine_while_it_has_room(client, key, servers):
    one, two = servers(["shared"]), servers(["shared"])
    add_backend("one", one, priority=1)
    add_backend("two", two, max_parallel=2)
    sync_and_enable()
    chat(client, key)
    busy("two")  # half full: still has a slot
    chat(client, key)
    assert used() == ["two", "two"]
    busy("two")  # full
    chat(client, key)
    assert used()[-1] == "one"


def test_the_machine_with_the_model_loaded_is_preferred(client, key, servers):
    one, two = servers(["shared"]), servers(["shared"], loaded=["shared"])
    add_backend("one", one)
    add_backend("two", two)
    sync_and_enable()
    chat(client, key)
    assert used() == ["two"]


@pytest.mark.parametrize("status", [502, 503])
def test_failover_when_a_machine_cannot_take_the_call(client, key, servers, status):
    one, two = servers(["shared"]), servers(["shared"])
    add_backend("one", one)
    add_backend("two", two, priority=1)
    sync_and_enable()
    one.status = status
    assert chat(client, key).status_code == 200
    assert used() == ["two"] and len(one.calls) == 1
    chat(client, key)
    assert len(one.calls) == 1  # left alone for a while
    assert LlmInflight.query.count() == 0


def test_failover_when_a_machine_is_off(client, key, servers):
    one, two = servers(["shared"]), servers(["shared"])
    add_backend("one", one)
    add_backend("two", two, priority=1)
    sync_and_enable()
    llm_backends.save_backend(LlmBackend.query.filter_by(name="one").one(), {"base_url": closed_url()})
    assert b"[DONE]" in chat(client, key, stream=True).data
    assert used() == ["two"]


def test_a_refused_request_is_not_repeated(client, key, servers):
    one, two = servers(["shared"]), servers(["shared"])
    add_backend("one", one)
    add_backend("two", two, priority=1)
    sync_and_enable()
    one.status = 400
    assert chat(client, key).status_code == 400
    assert not two.calls and used() == ["one"]
    assert LlmInflight.query.count() == 0


def test_a_read_timeout_is_not_repeated(client, key, servers):
    one, two = servers(["shared"]), servers(["shared"])
    add_backend("one", one, timeout=1)
    add_backend("two", two, priority=1)
    sync_and_enable()
    one.delay = 1.5
    assert chat(client, key).status_code == 502
    assert not two.calls and used() == ["one"]
    assert LlmInflight.query.count() == 0


def test_a_stream_is_counted_until_it_ends(client, key, servers):
    one = servers(["shared"])
    add_backend("one", one)
    sync_and_enable()
    response = chat(client, key, stream=True)
    assert LlmInflight.query.count() == 1
    assert b"[DONE]" in response.data
    assert LlmInflight.query.count() == 0
    chat(client, key, stream=True).close()  # the client gave up
    assert LlmInflight.query.count() == 0


def test_sync_keeps_what_a_silent_machine_offered(app, key, servers):
    one, two = servers(["small"]), servers(["big"])
    add_backend("one", one)
    add_backend("two", two)
    sync_and_enable()
    row = LlmBackend.query.filter_by(name="two").one()
    llm_backends.save_backend(row, {"base_url": closed_url()})
    result = llm_gateway.sync_upstream_models()
    assert result["missing"] == [] and list(result["errors"]) == ["two"]
    assert row.last_error


def test_disabling_and_deleting_hides_only_what_no_other_machine_has(app, key, servers):
    one, two = servers(["shared"]), servers(["shared", "big"])
    add_backend("one", one)
    add_backend("two", two)
    sync_and_enable()
    row = LlmBackend.query.filter_by(name="two").one()
    llm_backends.save_backend(row, {"enabled": False})
    assert [m.alias for m in llm_gateway.all_models()] == ["shared"]
    llm_backends.save_backend(row, {"enabled": True})
    assert len(llm_gateway.all_models()) == 2
    llm_backends.delete_backend(row)
    assert [m.alias for m in llm_gateway.all_models()] == ["shared"]


def test_the_configured_upstream_keeps_serving_before_and_after_sync(app, client, key, servers):
    env, extra = servers(["shared"]), servers(["big"])
    app.config["LLM_UPSTREAM_BASE_URL"] = env.url
    db.session.add(LlmModel(alias="shared", upstream_model="shared"))
    db.session.add(LlmModel(alias="manual", upstream_model="manual"))
    db.session.commit()
    add_backend("extra", extra)
    assert chat(client, key).status_code == 200
    assert chat(client, key, "manual").status_code == 200
    assert used() == ["local", "local"]
    result = llm_gateway.sync_upstream_models(backend="extra")
    assert result["missing"] == []
    llm_gateway.sync_upstream_models()
    assert chat(client, key).status_code == 200


def test_the_key_is_stored_encrypted_and_never_shown(app, client, key, servers):
    one = servers(["shared"])
    add_backend("one", one, api_key="sk-backend-secret")
    sync_and_enable()
    chat(client, key)
    assert "Bearer sk-backend-secret" in one.keys
    row = LlmBackend.query.one()
    assert "sk-backend-secret" not in row.api_key_encrypted
    shown = json.dumps([llm_backends.list_views(), llm_gateway.diagnose()])
    assert "sk-backend-secret" not in shown


def test_backend_input_is_checked(app, key):
    for data in ({"name": "local", "base_url": "http://a/v1"}, {"name": "a b", "base_url": "http://a/v1"},
                 {"name": "a", "base_url": "ftp://a"}, {"name": "a", "base_url": "http://u:p@a/v1"},
                 {"name": "a", "base_url": "http://169.254.169.254/v1"},
                 {"name": "a", "base_url": "http://a/v1", "max_parallel": 0}):
        with pytest.raises(ValueError):
            llm_backends.save_backend(None, data)
    assert LlmBackend.query.count() == 0


def test_the_web_chat_is_routed_too(app, key, servers):
    from mcprack import chat as web_chat

    one = servers(["shared"])
    add_backend("one", one)
    sync_and_enable()
    user = User.query.filter_by(username="alice").one()
    with app.test_request_context():
        llm = llm_gateway.chat_engine(app.config, user)
        answer = web_chat._llm_request(llm, {"model": llm["model"], "messages": []}, 30)
    assert answer["choices"][0]["message"]["content"] == "hi"
    assert used() == ["one"]


@pytest.fixture
def admin(app, client):
    user = User(username="root", auth_type="local", is_admin=True)
    user.set_password("pw")
    db.session.add(user)
    db.session.commit()
    raw, token = ApiToken.generate("admin", user.id, scopes=["admin:read", "admin:write"])
    db.session.add(token)
    db.session.commit()
    return {"Authorization": f"Bearer {raw}"}


def test_api_manages_backends_without_showing_keys(client, admin):
    url = "/api/v1/admin/llm/backends"
    created = client.post(url, headers=admin, json={"name": "two", "base_url": "http://10.0.0.2:8080/v1",
                                                    "api_key": "sk-secret"})
    assert created.status_code == 201, created.get_json()
    assert created.get_json()["data"]["api_key_configured"] is True
    assert client.put(f"{url}/two", headers=admin, json={"priority": 3}).get_json()["data"]["priority"] == 3
    assert client.put(f"{url}/two", headers=admin, json={"name": "x"}).status_code == 400
    assert client.post(url, headers=admin, json={"name": "c", "base_url": "nope"}).status_code == 400
    listed = client.get(url, headers=admin)
    assert [b["name"] for b in listed.get_json()["data"]] == ["two"]
    assert b"sk-secret" not in listed.data + created.data
    assert client.delete(f"{url}/two", headers=admin).status_code == 200
    assert client.delete(f"{url}/two", headers=admin).status_code == 404


def test_web_pages_manage_backends(app, client, admin, servers):
    one = servers(["shared"])
    client.post("/login", data={"username": "root", "password": "pw"})
    assert client.get("/admin/llm/backends/new").status_code == 200
    response = client.post("/admin/llm/backends/new", data={"name": "one", "base_url": one.url, "enabled": "on",
                                                            "max_parallel": "4", "priority": "0", "timeout": "",
                                                            "api_key": "sk-secret"})
    assert response.status_code == 302, response.data
    row = LlmBackend.query.one()
    page = client.get(f"/admin/llm/backends/{row.id}/edit")
    assert page.status_code == 200 and b"sk-secret" not in page.data
    assert client.post("/admin/llm/sync", data={"backend": "one"}).status_code == 302
    assert b"shared" in client.get("/admin/llm/backends").data
    assert b"one" in client.get("/admin/llm").data
    assert client.post(f"/admin/llm/backends/{row.id}/test").status_code == 302
    assert client.post("/admin/llm/diagnostics").status_code == 200
    assert client.post(f"/admin/llm/backends/{row.id}/delete").status_code == 302
    assert LlmBackend.query.count() == 0


def test_cli_manages_backends(app, key, servers, tmp_path):
    one = servers(["shared"])
    secret = tmp_path / "key"
    secret.write_text("sk-secret\n")
    run = app.test_cli_runner().invoke
    for args in (["add", "one", "--url", one.url, "--api-key-file", str(secret)], ["set", "one", "--priority", "2"],
                 ["test", "one"], ["list"]):
        result = run(args=["llm", "backend", *args])
        assert result.exit_code == 0, result.output
        assert "sk-secret" not in result.output
    assert run(args=["llm", "sync", "--backend", "one"]).exit_code == 0
    assert "Bearer sk-secret" in one.keys
    assert run(args=["llm", "backend", "remove", "one"]).exit_code == 0


def test_usage_by_backend_is_for_administrators(app, client, key, admin, servers):
    add_backend("one", servers(["shared"]))
    sync_and_enable()
    chat(client, key)
    rows = client.get("/api/v1/admin/llm/usage?group_by=backend", headers=admin).get_json()["data"]["rows"]
    assert [row["key"] for row in rows] == ["one"]
    mine = client.get("/api/v1/me/llm/usage?group_by=backend", headers=key).get_json()["data"]
    assert mine["group_by"] == "model"


@pytest.mark.parametrize("path", ["diagnose", "sync"])
def test_refused_destination_is_never_contacted(app, monkeypatch, path):
    """A row written past the validation must not be reached by any path."""
    def fail(*args, **kwargs):
        raise AssertionError("request sent")

    monkeypatch.setattr(llm_gateway, "_upstream_get", fail)
    up = {"base_url": "http://169.254.169.254/v1", "api_key": "", "timeout": 5}
    if path == "diagnose":
        check = llm_gateway._check_upstream("evil", up)
        assert not check["ok"] and "Link-local" in check["error"]
    else:
        with pytest.raises(RuntimeError, match="Link-local"):
            llm_gateway._listed_models("evil", up)


def test_redirects_are_not_followed(app, servers):
    target = servers(["m"])

    class Redirect(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", target.url + "/models")
            self.end_headers()

    front = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    threading.Thread(target=front.serve_forever, args=(0.05,), daemon=True).start()
    try:
        up = {"base_url": f"http://127.0.0.1:{front.server_address[1]}/v1", "api_key": "secret", "timeout": 5}
        check = llm_gateway._check_upstream("front", up)
    finally:
        front.shutdown()
        front.server_close()
    assert check["error"].startswith("HTTP 302") and target.keys == []


def test_stored_key_does_not_follow_a_new_address(app):
    row = llm_backends.save_backend(None, {"name": "gpu", "base_url": "http://10.0.0.2:8080/v1",
                                           "api_key": "secret"})
    with pytest.raises(ValueError, match="enter the API key again"):
        llm_backends.save_backend(row, {"base_url": "http://10.0.0.3:8080/v1"})
    llm_backends.save_backend(row, {"base_url": "http://10.0.0.2:8080/api/v1"})  # same server
    llm_backends.save_backend(row, {"base_url": "http://10.0.0.3:8080/v1", "api_key": "other"})
    llm_backends.save_backend(row, {"base_url": "http://10.0.0.4:8080/v1", "api_key": ""})
    assert row.api_key_encrypted is None


def test_key_with_a_line_break_is_refused_without_echoing_it(app):
    with pytest.raises(ValueError) as error:
        llm_backends.save_backend(None, {"name": "gpu", "base_url": "http://10.0.0.2:8080/v1",
                                         "api_key": "first\nsecond"})
    assert "first" not in str(error.value)


@pytest.mark.parametrize("host", [
    "169.254.169.25%34",
    "%31%36%39.254.169.254",
    "\uff11\uff16\uff19.254.169.254",
    "169\u3002254\u3002169\u3002254",
])
def test_disguised_metadata_address_is_refused(app, host):
    assert destination_errors(f"http://{host}/v1")


@pytest.mark.parametrize("entry,expected", [
    ({"meta": {"n_ctx": 16384}, "status": {"args": ["--ctx-size", "99999"]}}, 16384),
    ({"owned_by": "llamacpp", "context_length": 262144,
      "status": {"args": ["llama-server", "--ctx-size", "32768", "--parallel", "2"]}}, 16384),
    ({"status": {"args": ["--ctx-size", "32768", "--parallel", "4", "--kv-unified"]}}, 32768),
    ({"status": {"args": ["--ctx-size", "32768"]}}, 32768),
    ({"status": {"args": ["--ctx-size", "0"]}, "context_length": 262144}, None),
    ({"owned_by": "llamacpp", "context_length": 262144}, None),
    ({"context_length": 8192}, 8192),
    ({}, None),
])
def test_served_context(entry, expected):
    assert llm_backends.served_context(entry) == expected
