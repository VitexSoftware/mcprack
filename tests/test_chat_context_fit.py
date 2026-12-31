"""Small context windows: tool planning, server routing, /compact, usage."""
import re

import pytest

from mcprack import chat, chat_context, probe
from mcprack.extensions import db
from mcprack.models import McpServer, User, UserServerSelection

PW = "erin-long-password-1"


def _tools(prefix, count, size=400):
    return [{"name": f"{prefix}_{i}", "description": f"{prefix} tool {i} " + "x" * size,
             "inputSchema": {"type": "object", "properties": {
                 "q": {"type": "string", "description": "query " + "y" * size}}}}
            for i in range(count)]


@pytest.fixture
def small(app, monkeypatch):
    app.config.update(RECOMMENDED_LLM_BASE_URL="http://llm.test:8080/v1", RECOMMENDED_LLM_MODEL="qwen",
                      RECOMMENDED_LLM_CONTEXT_WINDOW=8192, PUBLIC_BASE_URL="https://mcprack.example.com")
    chat._tools_cache.clear()
    chat._tools_errors.clear()
    with app.app_context():
        user = User(username="erin", auth_type="local")
        user.set_password(PW)
        image = McpServer(name="invokeai", label="InvokeAI", description="Generate images",
                          transport="stdio", command="/bin/true", enabled=True)
        erp = McpServer(name="abraflexi", label="AbraFlexi", description="ERP",
                        transport="stdio", command="/bin/true", enabled=True)
        db.session.add_all([user, image, erp])
        db.session.commit()
        for server in (image, erp):
            db.session.add(UserServerSelection(user_id=user.id, server_id=server.id))
        db.session.commit()
        ids = {"invokeai": image.id, "abraflexi": erp.id}

    calls = {"llm": [], "router": None}  # None: pick the InvokeAI line

    def fake_rpc(url, method, params=None, **kwargs):
        if method == "tools/list":
            server_id = int(url.rstrip("/").rsplit("/", 1)[-1]) if url.rstrip("/").rsplit("/", 1)[-1].isdigit() else None
            return {"tools": _tools("img", 3) if server_id == ids["invokeai"] else _tools("erp", 60)}
        raise AssertionError(method)

    def fake_llm(llm, payload, timeout):
        calls["llm"].append(payload)
        if payload["messages"][0]["content"] == chat_context.ROUTER_PROMPT:
            listing = payload["messages"][1]["content"]
            reply = calls["router"] or "[%s]" % re.search(r"(\d+)\. InvokeAI", listing).group(1)
            return {"choices": [{"message": {"content": reply}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 3}}
        if payload["messages"][0]["content"] == chat_context.COMPACT_PROMPT:
            return {"choices": [{"message": {"content": "Short summary"}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 5}}
        return {"choices": [{"message": {"content": "Done"}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 20}}

    monkeypatch.setattr(probe, "rpc", fake_rpc)
    monkeypatch.setattr(chat, "_llm_request", fake_llm)
    monkeypatch.setattr(chat.catalog, "_chat_relay_url",
                        lambda user, server_id: f"https://mcprack.example.com/relay/{server_id}")
    return {"calls": calls, "ids": ids}


def _login(client):
    client.post("/login", data={"username": "erin", "password": PW})


def test_plan_tools_sends_everything_that_fits():
    entries = {"a_x": {"server_id": 1, "description": "d", "schema": {"type": "object"}}}
    tools, sent, left, compacted = chat_context.plan_tools(entries, 10_000)
    assert [t["function"]["name"] for t in tools] == ["a_x"] and sent == [1] and not left and not compacted


def test_plan_tools_compacts_then_drops_whole_servers():
    entries = {}
    for sid, count in ((1, 3), (2, 60)):
        for tool in _tools(f"s{sid}", count):
            entries[tool["name"]] = {"server_id": sid, "description": tool["description"], "schema": tool["inputSchema"]}
    tools, sent, left, compacted = chat_context.plan_tools(entries, 2000)
    assert compacted and sent == [1] and left == [2]
    assert chat_context.estimate_tokens(tools) <= 2000
    assert all(len(t["function"]["description"]) <= chat_context.TOOL_DESCRIPTION_CHARS for t in tools)


def test_too_many_tools_route_to_the_servers_the_message_needs(client, small):
    _login(client)
    resp = client.post("/chat/api/complete",
                       json={"messages": [{"role": "user", "content": "Vygeneruj obrázek hořícího vejce"}]})
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()
    router, answer = small["calls"]["llm"]
    assert "InvokeAI" in router["messages"][1]["content"] and "AbraFlexi" in router["messages"][1]["content"]
    names = {t["function"]["name"] for t in answer["tools"] if not t["function"]["name"].startswith("mcprack_")}
    assert names and all(name.startswith("invokeai_") for name in names)
    assert data["tool_servers"] == [small["ids"]["invokeai"]]
    assert "InvokeAI" in data["note"]
    assert data["usage"] == {"prompt_tokens": 1100, "completion_tokens": 23}


def test_a_later_round_reuses_the_routed_servers(client, small):
    _login(client)
    resp = client.post("/chat/api/complete", json={
        "messages": [{"role": "user", "content": "picture"}],
        "tool_servers": [small["ids"]["invokeai"]],
    })
    assert resp.status_code == 200
    assert len(small["calls"]["llm"]) == 1  # no routing request


def test_unreadable_router_answer_falls_back_to_server_order(client, small):
    small["calls"]["router"] = "no idea"
    _login(client)
    resp = client.post("/chat/api/complete", json={"messages": [{"role": "user", "content": "x"}]})
    assert resp.status_code == 200
    assert small["calls"]["llm"][-1]["tools"]


def test_compact_summarizes_the_conversation(client, small):
    _login(client)
    resp = client.post("/chat/api/compact", json={"messages": [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "answer"},
    ]})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["summary"] == "Short summary" and data["compacted"] == 2
    assert data["usage"] == {"prompt_tokens": 50, "completion_tokens": 5}
    transcript = small["calls"]["llm"][0]["messages"][1]["content"]
    assert "User: first question" in transcript and "Assistant: answer" in transcript


def test_compact_transcript_keeps_first_and_latest_messages():
    messages = [{"role": "user", "content": "FIRST"}] + [
        {"role": "assistant", "content": f"m{i} " + "z" * 500} for i in range(100)
    ]
    text = chat_context.compact_transcript(messages, 1000)
    assert text.startswith("User: FIRST") and "m99" in text and "m0 " not in text


def test_page_shows_subscribed_servers_checking_and_usage(client, small):
    _login(client)
    html = client.get("/chat/").get_data(as_text=True)
    assert html.count("chat-server-item is-checking") == 2
    assert 'id="chat-usage-label"' in html and 'id="chat-compact"' in html
    assert "data-compact-url" in html and "data-price-input" in html


def test_failed_tool_listing_is_not_retried_at_once(app, client, small, monkeypatch):
    attempts = []

    def failing(url, method, params=None, **kwargs):
        attempts.append(url)
        raise probe.McpCallError("down")

    monkeypatch.setattr(probe, "rpc", failing)
    _login(client)
    client.get("/chat/api/servers")
    first = len(attempts)
    client.get("/chat/api/servers")
    assert first == 2 and len(attempts) == first


def test_excluded_servers_are_left_out_of_the_request(client, small):
    _login(client)
    resp = client.post("/chat/api/complete", json={
        "messages": [{"role": "user", "content": "x"}],
        "servers": [small["ids"]["invokeai"]],  # the page left AbraFlexi out
    })
    assert resp.status_code == 200
    assert len(small["calls"]["llm"]) == 1  # both tools fit now: no routing request
    names = {t["function"]["name"] for t in small["calls"]["llm"][0]["tools"] if not t["function"]["name"].startswith("mcprack_")}
    assert names and all(name.startswith("invokeai_") for name in names)
    context = client.post("/chat/api/context", json={
        "messages": [{"role": "user", "content": "x"}], "servers": [small["ids"]["invokeai"]],
    }).get_json()
    full = client.post("/chat/api/context", json={"messages": [{"role": "user", "content": "x"}]}).get_json()
    assert context["used"] < full["used"] and not context["tools_selected"] and full["tools_selected"]


def test_server_strip_reports_tool_tokens(client, small):
    _login(client)
    servers = {s["name"]: s for s in client.get("/chat/api/servers").get_json()["servers"]}
    assert 0 < servers["invokeai"]["tool_tokens"] < servers["abraflexi"]["tool_tokens"]


def test_prices_come_from_the_gateway_model_when_there_is_one(app):
    from types import SimpleNamespace

    with app.test_request_context("/chat/"):
        app.config.update(CHAT_PRICE_INPUT_PER_MTOK=1.5, CHAT_PRICE_OUTPUT_PER_MTOK=3, CHAT_CREDIT_UNIT="Kč")
        assert chat._chat_prices({"model": "x"}) == (1.5, 3.0, "Kč")
        model = SimpleNamespace(price_input=0.2, price_output=0.8)
        assert chat._chat_prices({"model": "x", "ledger_model": model}) == (0.2, 0.8, "USD")
