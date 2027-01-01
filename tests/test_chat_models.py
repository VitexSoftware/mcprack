"""Web chat: the user picks the model (when several are offered) and its
reasoning - effort level or thinking off - where the model allows it."""

import json

import pytest

from mcprack import llm_gateway
from mcprack.extensions import db
from mcprack.models import ApiToken, LlmModel, User, UserLlmModel

from test_chat import _login, erin  # noqa: F401 - fixture

HI = {"messages": [{"role": "user", "content": "hi"}]}


def _models(html):
    start = html.index("data-models='") + len("data-models='")
    return json.loads(html[start:html.index("'", start)])


@pytest.fixture
def gateway_models(app, erin):  # noqa: F811
    app.config.update(LLM_UPSTREAM_BASE_URL="http://llm.test:8080/v1", LLM_UPSTREAM_API_KEY="k")
    with app.app_context():
        db.session.add(LlmModel(alias="big", upstream_model="/models/big.gguf", display_name="Big",
                                context_window=32768, price_input=1.0, price_output=10.0, is_default=True,
                                reasoning_efforts="low,medium,high", thinking_toggle=True))
        db.session.add(LlmModel(alias="small", upstream_model="/models/small.gguf", context_window=8192,
                                price_input=0.1, price_output=1.0, sort=1))
        db.session.add(LlmModel(alias="hidden", upstream_model="/models/hidden.gguf", enabled=False))
        db.session.commit()
    return erin


# --- without the gateway: one model, reasoning from RECOMMENDED_LLM_* ----------------------


def test_single_model_has_no_picker_and_no_reasoning_by_default(client, erin):  # noqa: F811
    _login(client)
    html = client.get("/chat/").get_data(as_text=True)
    assert 'id="chat-model"' not in html and 'id="chat-model-name"' in html
    assert _models(html) == [{"id": "qwen", "name": "qwen", "reasoning": [], "thinking_toggle": False,
                              "efforts": [], "context_window": None, "price_input": 0.0,
                              "price_output": 0.0, "local": True}]
    client.post("/chat/api/complete", json=HI)
    payload = erin["calls"]["llm"][-1]
    assert "reasoning_effort" not in payload and "chat_template_kwargs" not in payload


def test_reasoning_off_and_effort_are_sent_to_the_llm(app, client, erin):  # noqa: F811
    app.config.update(RECOMMENDED_LLM_REASONING_EFFORTS="Low, high", RECOMMENDED_LLM_THINKING_TOGGLE="true")
    _login(client)
    model = _models(client.get("/chat/").get_data(as_text=True))[0]
    # one switch and one effort list for the page's two controls
    assert model["reasoning"] == ["off", "low", "high"]
    assert model["thinking_toggle"] is True and model["efforts"] == ["low", "high"]

    assert client.post("/chat/api/complete", json={**HI, "reasoning": "off"}).status_code == 200
    assert erin["calls"]["llm"][-1]["chat_template_kwargs"] == {"enable_thinking": False}

    assert client.post("/chat/api/complete", json={**HI, "reasoning": "high"}).status_code == 200
    payload = erin["calls"]["llm"][-1]
    assert payload["reasoning_effort"] == "high" and "chat_template_kwargs" not in payload

    assert client.post("/chat/api/complete", json={**HI, "reasoning": ""}).status_code == 200
    assert "reasoning_effort" not in erin["calls"]["llm"][-1]


def test_reasoning_the_model_does_not_offer_is_refused(app, client, erin):  # noqa: F811
    app.config.update(RECOMMENDED_LLM_REASONING_EFFORTS="low")
    _login(client)
    before = len(erin["calls"]["llm"])
    resp = client.post("/chat/api/complete", json={**HI, "reasoning": "off"})
    assert resp.status_code == 400 and "reasoning" in resp.get_json()["error"]
    assert client.post("/chat/api/compact", json={**HI, "reasoning": "ultra"}).status_code == 400
    assert len(erin["calls"]["llm"]) == before


def test_compact_uses_the_reasoning_choice(app, client, erin):  # noqa: F811
    app.config.update(RECOMMENDED_LLM_THINKING_TOGGLE="1")
    erin["calls"]["answer"] = {"choices": [{"message": {"role": "assistant", "content": "summary"}}]}
    _login(client)
    assert client.post("/chat/api/compact", json={**HI, "reasoning": "off"}).status_code == 200
    assert erin["calls"]["llm"][-1]["chat_template_kwargs"] == {"enable_thinking": False}


def test_another_model_name_without_gateway_is_refused(client, erin):  # noqa: F811
    _login(client)
    assert client.post("/chat/api/complete", json={**HI, "model": "qwen"}).status_code == 200
    resp = client.post("/chat/api/complete", json={**HI, "model": "gpt-9"})
    assert resp.status_code == 400 and resp.get_json()["error"] == "this model is not available to you"
    assert client.post("/chat/api/complete", json={**HI, "model": ["x"]}).status_code == 400


# --- with the gateway: the user's models ----------------------------------------------------


def test_page_offers_the_users_models_default_first(client, gateway_models):
    _login(client)
    html = client.get("/chat/").get_data(as_text=True)
    assert 'id="chat-model"' in html and 'id="chat-thinking"' in html
    models = _models(html)
    assert [m["id"] for m in models] == ["big", "small"]  # disabled one left out
    assert models[0]["name"] == "Big" and models[0]["reasoning"] == ["off", "low", "medium", "high"]
    assert models[1]["reasoning"] == [] and models[1]["price_output"] == 1.0


def test_url_can_pin_a_model_and_ask_for_a_new_chat(client, gateway_models):
    _login(client)
    html = client.get("/chat/?model=small&new=1").get_data(as_text=True)
    assert 'data-initial-model="small"' in html and 'data-initial-new="1"' in html
    assert 'data-model-unavailable=""' in html
    for name in ("hidden", "nonsense"):
        html = client.get(f"/chat/?model={name}").get_data(as_text=True)
        assert 'data-initial-model=""' in html and 'data-model-unavailable="1"' in html
    html = client.get("/chat/").get_data(as_text=True)
    assert 'data-initial-model=""' in html and 'data-initial-new=""' in html
    assert 'data-model-unavailable=""' in html


def test_complete_uses_the_picked_model(client, gateway_models):
    _login(client)
    resp = client.post("/chat/api/complete", json={**HI, "model": "small"})
    assert resp.status_code == 200 and resp.get_json()["model"] == "small"
    assert gateway_models["calls"]["llm"][-1]["model"] == "/models/small.gguf"

    client.post("/chat/api/complete", json={**HI, "model": "big", "reasoning": "medium"})
    payload = gateway_models["calls"]["llm"][-1]
    assert payload["model"] == "/models/big.gguf" and payload["reasoning_effort"] == "medium"

    # the small model offers no reasoning control
    assert client.post("/chat/api/complete", json={**HI, "model": "small", "reasoning": "low"}).status_code == 400

    client.post("/chat/api/complete", json=HI)
    assert gateway_models["calls"]["llm"][-1]["model"] == "/models/big.gguf"


def test_context_estimate_uses_the_picked_models_window(client, gateway_models):
    _login(client)
    big = client.post("/chat/api/context", json={"messages": [], "model": "big"}).get_json()["limit"]
    small = client.post("/chat/api/context", json={"messages": [], "model": "small"}).get_json()["limit"]
    assert big > small > 0


def test_disabled_or_ungranted_model_cannot_be_picked(app, client, gateway_models):
    _login(client)
    assert client.post("/chat/api/complete", json={**HI, "model": "hidden"}).status_code == 400
    with app.app_context():
        user = db.session.get(User, gateway_models["user"])
        db.session.add(UserLlmModel(user_id=user.id, model_id=LlmModel.query.filter_by(alias="big").one().id))
        db.session.commit()
    assert client.post("/chat/api/complete", json={**HI, "model": "small"}).status_code == 400
    assert [m["id"] for m in _models(client.get("/chat/").get_data(as_text=True))] == ["big"]


def test_models_endpoint_and_admin_api_carry_reasoning_controls(app, client, gateway_models):
    with app.app_context():
        user = db.session.get(User, gateway_models["user"])
        user.is_admin = True
        raw, token = ApiToken.generate("t", user.id, scopes=["admin:write", "llm:access"])
        db.session.add(token)
        db.session.commit()
    auth = {"Authorization": f"Bearer {raw}"}
    resp = client.put("/api/v1/admin/llm/models/small", headers=auth,
                      json={"reasoning_efforts": " Minimal,low,,low", "thinking_toggle": True})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    data = resp.get_json()["data"]
    assert data["reasoning_efforts"] == ["minimal", "low"] and data["thinking_toggle"] is True
    assert client.put("/api/v1/admin/llm/models/small", headers=auth,
                      json={"reasoning_efforts": 5}).status_code == 400
    resp = client.put("/api/v1/admin/llm/models/small", headers=auth, json={"reasoning_efforts": []})
    assert resp.get_json()["data"]["reasoning_efforts"] == []

    listed = {m["id"]: m for m in client.get("/llm/v1/models", headers=auth).get_json()["data"]}
    assert listed["big"]["reasoning_efforts"] == ["low", "medium", "high"] and listed["big"]["thinking_toggle"]
    with app.app_context():
        assert llm_gateway.find_model(None, "small").thinking_toggle is True


def test_chat_page_offers_server_groups_and_the_split_reasoning_controls(client, erin):  # noqa: F811
    _login(client)
    html = client.get("/chat/").get_data(as_text=True)
    for element in ('id="chat-preset"', 'id="chat-thinking"', 'id="chat-effort"', 'data-presets='):
        assert element in html
    assert 'id="chat-reasoning"' not in html


def test_usage_is_priced_at_the_model_that_answered(app):
    from mcprack import chat

    usage = {"prompt_tokens": 2_000_000, "completion_tokens": 500_000}
    with app.test_request_context():
        app.config.update(CHAT_PRICE_INPUT_PER_MTOK=1.0, CHAT_PRICE_OUTPUT_PER_MTOK=4.0, CHAT_CREDIT_UNIT="credits")
        priced = chat._usage_with_cost({"model": "qwen"}, usage)
        assert priced["cost"] == pytest.approx(4.0) and priced["currency"] == "credits"
        app.config.update(CHAT_PRICE_INPUT_PER_MTOK=0, CHAT_PRICE_OUTPUT_PER_MTOK=0)
        assert "cost" not in chat._usage_with_cost({"model": "qwen"}, usage)
