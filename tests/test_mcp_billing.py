"""Billing of generation time reported by an MCP server (mcp_billing.py)."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from mcprack import llm_usage, mcp_billing
from mcprack.extensions import db
from mcprack.models import LlmUsage, McpJob, McpServer, User


@pytest.fixture
def billed(app):
    with app.app_context():
        user = User(username="painter", email="painter@example.com")
        user.set_password("x" * 20)
        server = McpServer(name="invokeai", label="InvokeAI", transport="stdio",
                           command="/usr/bin/true", price_gpu_second=0.01)
        db.session.add_all([user, server])
        db.session.commit()
        yield user.id, server.id


def answer(**usage):
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
        "content": [], "_meta": {mcp_billing.USAGE_META: {"job": "b1", "kind": "video", **usage}}}}).encode()


def test_billed_once(billed):
    user_id, server_id = billed
    for _ in range(2):
        mcp_billing.observe(answer(queued=True, state="done", seconds=30), user_id, server_id)
    mcp_billing.observe(answer(state="done", seconds=30), user_id, server_id)
    entry = LlmUsage.query.one()
    assert (entry.user_id, entry.cost_usd, entry.model_alias) == (user_id, pytest.approx(0.3), "invokeai: video")
    rows = llm_usage.summary(*llm_usage.month_range(), user_id=user_id)
    assert llm_usage.totals(rows)["gpu_seconds"] == 30


def test_pending_then_collected_over_sse(billed):
    user_id, server_id = billed
    mcp_billing.observe(answer(queued=True, state="pending"), user_id, server_id)
    assert LlmUsage.query.count() == 0
    mcp_billing.observe(b"event: message\ndata: " + answer(state="done", seconds=5) + b"\n\n", user_id, server_id)
    assert LlmUsage.query.one().cost_usd == pytest.approx(0.05)


@pytest.mark.parametrize("usage", [
    {"state": "done", "seconds": 5},  # nobody queued it here
    {"queued": True, "state": "done", "seconds": -5},
    {"queued": True, "state": "done", "seconds": "5"},
    {"queued": True, "state": "done", "seconds": 1e9},
])
def test_not_billed(billed, usage):
    mcp_billing.observe(answer(**usage), *billed)
    assert LlmUsage.query.count() == 0


def test_server_without_price(billed):
    db.session.get(McpServer, billed[1]).price_gpu_second = None
    db.session.commit()
    mcp_billing.observe(answer(queued=True, state="done", seconds=5), *billed)
    assert McpJob.query.count() == 0 and LlmUsage.query.count() == 0


def test_settle_bills_and_expires(billed):
    user_id, server_id = billed
    mcp_billing.observe(answer(queued=True, state="pending"), user_id, server_id)
    assert mcp_billing.settle(lambda user, job: None) == {"billed": 0, "pending": 1, "expired": 0}
    counts = mcp_billing.settle(lambda user, job: mcp_billing.observe(
        answer(state="done", seconds=2), user.id, job.relay_server_id))
    assert counts == {"billed": 1, "pending": 0, "expired": 0}

    mcp_billing.observe(answer(job="b2", queued=True, state="pending"), user_id, server_id)
    McpJob.query.filter_by(job_id="b2").one().created_at = datetime.now(timezone.utc) - timedelta(days=2)
    db.session.commit()
    assert mcp_billing.settle(lambda user, job: None) == {"billed": 0, "pending": 0, "expired": 1}
    assert LlmUsage.query.count() == 1


def test_settle_asks_through_the_relay(app, billed, monkeypatch):
    from mcprack import probe

    calls = []
    app.config["PUBLIC_BASE_URL"] = "https://rack.example.com"
    monkeypatch.setattr(probe, "rpc", lambda url, method, params, **kw: calls.append((url, method, params)))
    mcp_billing.observe(answer(queued=True, state="pending"), *billed)
    mcp_billing.settle()
    url, method, params = calls[0]
    assert url.startswith("https://rack.example.com/proxy/mcp/chat/")
    assert (method, params["name"], params["arguments"]["batch_id"]) == ("tools/call", "get_generation_result", "b1")
