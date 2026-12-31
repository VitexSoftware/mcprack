"""When the relay may repeat a request. A tool call has side effects
(status_post), so it must reach the backend at most once: only a request that
was never sent is repeated for any method. Against a real HTTP backend."""

import json
import socket
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest

from mcprack.extensions import db
from mcprack.models import McpServer, User, UserServerPermission, UserServerSelection


@contextmanager
def _backend(behaviour):
    """An HTTP server that records every request it receives, then behaves as
    told: answer late, drop the connection, answer 502 or answer too much."""
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            received.append(body)
            if behaviour == "slow":
                time.sleep(1.0)
            if behaviour == "drop":
                self.close_connection = True
                return
            answer = b'{"jsonrpc":"2.0","id":1,"result":{}}'
            if behaviour == "huge":
                answer = b"x" * 4096
            try:
                self.send_response(502 if behaviour == "bad_gateway" else 200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)
            except OSError:
                pass  # the relay gave up on a slow answer

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], received
    finally:
        server.shutdown()
        server.server_close()


def _closed_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def relay(app, client):
    """post(body) sends `body` through the per-user relay of a stdio server
    whose proxy is at the given port(s); returns (response, ensure mock)."""
    from mcprack.catalog import _make_proxy_token

    with app.app_context():
        user = User(username="retry", auth_type="local")
        user.set_password("pw")
        server = McpServer(name="slow", label="Slow", transport="stdio", command="/bin/true",
                           enabled=True, request_timeout=0.3)
        db.session.add_all([user, server])
        db.session.commit()
        db.session.add(UserServerPermission(user_id=user.id, server_id=server.id, is_allowed=True))
        db.session.add(UserServerSelection(user_id=user.id, server_id=server.id))
        db.session.commit()
        url = f"/proxy/mcp/{_make_proxy_token(user, server.id)}/{server.id}"

    def post(body, *ports):
        ports = list(ports)
        with patch("mcprack.catalog.user_proxy.ensure_user_server_proxy",
                   side_effect=lambda **kwargs: ports.pop(0) if len(ports) > 1 else ports[0]) as ensure:
            return client.post(url, data=json.dumps(body), content_type="application/json"), ensure

    return post


def _message(method, request_id=1):
    message = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    return message


@pytest.mark.parametrize("method", ["tools/call", "tools/list", "initialize"])
def test_a_timeout_is_never_repeated(relay, method):
    with _backend("slow") as (port, received):
        response, ensure = relay(_message(method), port)

    assert response.status_code == 502
    assert "did not respond within" in response.get_json()["error"]["message"]
    assert len(received) == 1
    assert ensure.call_count == 1


@pytest.mark.parametrize("method", ["tools/call", "tools/list"])
def test_a_refused_connection_is_retried_once_after_re_ensure(relay, method):
    with _backend("ok") as (port, received):
        response, ensure = relay(_message(method), _closed_port(), port)

    assert response.status_code == 200
    assert len(received) == 1
    assert ensure.call_count == 2


@pytest.mark.parametrize("body", [
    _message("tools/call"),
    _message("something/unknown"),
    [_message("tools/list"), _message("tools/call", 2)],
])
def test_a_dropped_connection_does_not_repeat_what_may_change_data(relay, body):
    with _backend("drop") as (port, received):
        response, ensure = relay(body, port)

    assert response.status_code == 502
    assert len(received) == 1
    assert ensure.call_count == 1


@pytest.mark.parametrize("method", ["initialize", "tools/list"])
def test_a_dropped_connection_repeats_a_method_without_side_effects_once(relay, method):
    with _backend("drop") as (port, received):
        response, ensure = relay(_message(method), port)

    assert response.status_code == 502
    assert len(received) == 2
    assert ensure.call_count == 2


def test_an_oversized_answer_is_not_repeated(app, relay):
    app.config["PROXY_MAX_RESPONSE_BYTES"] = 1024
    with _backend("huge") as (port, received):
        response, _ensure = relay(_message("tools/list"), port)

    assert response.status_code == 502
    assert "larger than" in response.get_json()["error"]["message"]
    assert len(received) == 1


def test_a_502_answered_by_the_backend_is_passed_through(relay):
    with _backend("bad_gateway") as (port, received):
        response, _ensure = relay(_message("tools/list"), port)

    assert response.status_code == 502
    assert response.get_json() == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert len(received) == 1
    assert not [name for name, _value in response.headers if "mcprack" in name.lower()]
