"""vitex#414: an endless stream holds a gunicorn thread, so none is relayed."""

import itertools
from unittest.mock import MagicMock, patch

import pytest

from mcprack import catalog, user_proxy

PING = b": ping - 2026-12-26 18:00:00+00:00\r\n\r\n"
EVENT = b'event: message\r\ndata: {"jsonrpc": "2.0"}\r\n\r\n'


def _relay(app, chunks, method="tools/call", timeout=10):
    conn = MagicMock()
    conn.timeout = timeout
    upstream = conn.getresponse.return_value
    upstream.status = 200
    upstream.getheader.return_value = "text/event-stream"
    upstream.getheaders.return_value = [("Content-Type", "text/event-stream")]
    upstream.read1.side_effect = chunks
    with app.test_request_context("/", method="POST", json={"jsonrpc": "2.0", "id": 3, "method": method}):
        return catalog._relay_request(conn, "/mcp", server_name="s"), conn


def _read_with_clock(response, seconds_per_chunk=100):
    clock = itertools.count(step=seconds_per_chunk)
    with patch("mcprack.catalog.time.monotonic", side_effect=lambda: next(clock)):
        return list(response.response)


def test_subscriptions_listen_is_refused_without_asking_the_backend(app):
    response, conn = _relay(app, [], method="subscriptions/listen")

    assert response.status_code == 404
    assert response.get_json()["error"]["code"] == -32601 and response.get_json()["id"] == 3
    conn.request.assert_not_called()


def test_a_stream_of_keep_alives_is_closed(app, caplog):
    response, conn = _relay(app, itertools.repeat(PING))

    received = _read_with_clock(response)

    assert 1 < len(received) <= 4  # keep-alives are passed on until the limit
    conn.close.assert_called()
    assert "no event for 300 s" in caplog.text


def test_events_keep_a_stream_open(app):
    response, _ = _relay(app, [EVENT, PING, EVENT, PING, EVENT, PING, b""])

    assert len(_read_with_clock(response, seconds_per_chunk=140)) == 6


def test_a_longer_server_timeout_extends_the_limit(app):
    response, _ = _relay(app, [PING] * 6 + [EVENT, b""], timeout=900)

    assert _read_with_clock(response)[-1] == EVENT


@pytest.mark.parametrize("cut", range(1, len(PING)))
def test_a_keep_alive_cut_anywhere_is_not_an_event(cut):
    lines = catalog._SseLines()

    assert not lines.carry_event(PING[:cut]) and not lines.carry_event(PING[cut:])
    assert lines.carry_event(EVENT)


def test_spawned_proxies_do_not_offer_subscriptions():
    assert user_proxy._child_environment()["FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN"] == "false"
