"""A failing backend is named in the log, without the relay token, and a
single-threaded WSGI server is reported for the aggregate (vitex#218)."""

import socket
from unittest.mock import MagicMock

import pytest

from mcprack import catalog


def _conn(status=200, error=None):
    conn = MagicMock()
    conn.timeout = 10
    if error is not None:
        conn.getresponse.side_effect = error
        return conn
    upstream = conn.getresponse.return_value
    upstream.status = status
    headers = {"Content-Type": "application/json"}
    upstream.getheader.side_effect = lambda name, default=None: headers.get(name, default)
    upstream.getheaders.return_value = list(headers.items())
    upstream.read.return_value = b'{"jsonrpc":"2.0","id":7,"error":{"code":-32000,"message":"x"}}'
    return conn


def _relay(app, conn, method="tools/call", path="/proxy/mcp/SECRETTOKEN/28"):
    with app.test_request_context(path, method="POST", json={"jsonrpc": "2.0", "id": 7, "method": method}):
        catalog.g.mcprack_relay_user_id = 2
        return catalog._relay_request(conn, "/mcp", server_name="mcprack-management")


@pytest.mark.parametrize("status, level", [(502, "WARNING"), (500, "WARNING"), (400, "INFO"), (404, "INFO")])
def test_an_upstream_error_status_is_logged_with_server_user_and_method(app, caplog, status, level):
    with caplog.at_level("INFO", logger="mcprack.catalog"):
        _relay(app, _conn(status=status))
    records = [r for r in caplog.records if "MCP relay to" in r.getMessage()]
    assert len(records) == 1 and records[0].levelname == level
    assert records[0].getMessage() == f"MCP relay to 'mcprack-management' failed for user 2 (tools/call): HTTP {status}"


def test_a_backend_that_does_not_answer_is_logged(app, caplog):
    with caplog.at_level("INFO", logger="mcprack.catalog"):
        response = _relay(app, _conn(error=socket.timeout("timed out")), method="initialize")
    assert response.status_code == 502
    message = next(r.getMessage() for r in caplog.records if "MCP relay to" in r.getMessage())
    assert message.startswith("MCP relay to 'mcprack-management' failed for user 2 (initialize): no answer within 10s")
    assert "SECRETTOKEN" not in caplog.text


def test_a_successful_answer_is_not_logged(app, caplog):
    with caplog.at_level("INFO", logger="mcprack.catalog"):
        _relay(app, _conn(status=200))
    assert "MCP relay to" not in caplog.text


def test_a_single_threaded_server_is_reported_once_for_the_aggregate(app, caplog, monkeypatch):
    monkeypatch.setattr(catalog, "_single_thread_warned", False)
    with caplog.at_level("ERROR", logger="mcprack.catalog"):
        for _ in range(2):
            with app.test_request_context("/proxy/mcp/aggregate", environ_overrides={"wsgi.multithread": False}):
                catalog._warn_if_single_threaded()
        with app.test_request_context("/proxy/mcp/aggregate", environ_overrides={"wsgi.multithread": True}):
            catalog._warn_if_single_threaded()
    errors = [r for r in caplog.records if "needs a threaded WSGI server" in r.getMessage()]
    assert len(errors) == 1 and "gthread" in errors[0].getMessage()


def test_a_threaded_server_is_not_reported(app, caplog, monkeypatch):
    monkeypatch.setattr(catalog, "_single_thread_warned", False)
    with caplog.at_level("ERROR", logger="mcprack.catalog"):
        with app.test_request_context("/proxy/mcp/aggregate", environ_overrides={"wsgi.multithread": True}):
            catalog._warn_if_single_threaded()
    assert "threaded WSGI" not in caplog.text


def test_a_forged_method_cannot_break_the_log_line(app, caplog):
    conn = _conn(status=502)
    with caplog.at_level("INFO", logger="mcprack.catalog"):
        with app.test_request_context(
            "/", method="POST",
            json={"jsonrpc": "2.0", "id": 7, "method": "tools/call\nINFO forged entry " + "x" * 200},
        ):
            catalog._relay_request(conn, "/mcp", server_name="s")
    message = next(r.getMessage() for r in caplog.records if "MCP relay to" in r.getMessage())
    assert "\n" not in message
    method = message.split("(", 1)[1].split(")", 1)[0]
    assert method.startswith("tools/call?INFO?forged?entry?") and len(method) == 64
