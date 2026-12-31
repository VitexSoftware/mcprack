"""LLM gateway (/llm/v1): model choice, passthrough, usage ledger and prices."""

import io
import json
import urllib.error

import pytest

from mcprack import llm_gateway, llm_pricing, llm_usage
from mcprack.config_formats import recommended_llm
from mcprack.extensions import db
from mcprack.models import ApiToken, LlmModel, LlmUsage, User, UserLlmModel

UPSTREAM_ID = "/var/lib/llm/Qwen_Qwen3.5-27B-Q5_K_M.gguf"


class FakeResponse:
    def __init__(self, body=b"", lines=None, status=200):
        self.status = status
        self._body = body
        self._lines = lines or []
        self.closed = False

    def read(self, *_args):
        return self._body

    def __iter__(self):
        return iter(self._lines)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True


def _answer(model=UPSTREAM_ID, prompt=1000, cached=600, completion=200):
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
                  "prompt_tokens_details": {"cached_tokens": cached}},
        "timings": {"cache_n": cached, "prompt_n": prompt - cached, "prompt_ms": 1000.0,
                    "predicted_n": completion, "predicted_ms": 10000.0},
    }


@pytest.fixture
def gateway(app, monkeypatch):
    app.config["LLM_UPSTREAM_BASE_URL"] = "http://llm.test:8080/v1"
    app.config["LLM_UPSTREAM_API_KEY"] = "upstream-secret"
    app.config["PUBLIC_BASE_URL"] = "https://mcprack.test"
    user = User(username="alice", auth_type="local")
    user.set_password("pw")
    db.session.add(user)
    db.session.add(LlmModel(alias="qwen3.5-27b", upstream_model=UPSTREAM_ID, context_window=32768,
                            price_input=1.0, price_output=10.0, price_cache_read=0.1, is_default=True))
    db.session.add(LlmModel(alias="qwen3.5-9b", upstream_model="qwen3.5-9b", context_window=131072,
                            price_input=0.2, price_output=2.0, sort=1))
    db.session.commit()
    raw, token = ApiToken.generate("llm:cline", user.id, scopes=["llm:access"])
    db.session.add(token)
    db.session.commit()
    calls = []

    def fake_request(up, path, payload, stream):
        calls.append({"up": up, "path": path, "payload": payload, "stream": stream})
        return fake_request.response

    fake_request.response = FakeResponse(json.dumps(_answer()).encode())
    monkeypatch.setattr(llm_gateway, "_upstream_request", fake_request)
    return {"user_id": user.id, "key": raw, "token_id": token.id, "calls": calls, "fake": fake_request}


def _auth(key):
    return {"Authorization": f"Bearer {key}"}


def test_models_lists_allowed_models_with_pricing(client, gateway):
    resp = client.get("/llm/v1/models", headers=_auth(gateway["key"]))
    assert resp.status_code == 200
    data = resp.get_json()["data"]
    assert [m["id"] for m in data] == ["qwen3.5-27b", "qwen3.5-9b"]
    assert data[0]["pricing"] == {"input": 1.0, "output": 10.0, "cacheRead": 0.1, "cacheWrite": 0.0,
                                  "currency": "USD", "unit": "1M tokens"}
    assert data[0]["default"] is True


def test_models_need_a_key_with_llm_scope(app, client, gateway):
    assert client.get("/llm/v1/models").status_code == 401
    raw, token = ApiToken.generate("cfg", gateway["user_id"], scopes=["config:read"])
    db.session.add(token)
    db.session.commit()
    assert client.get("/llm/v1/models", headers=_auth(raw)).status_code == 403


def test_user_restricted_to_granted_models(client, gateway):
    model = LlmModel.query.filter_by(alias="qwen3.5-9b").one()
    db.session.add(UserLlmModel(user_id=gateway["user_id"], model_id=model.id))
    db.session.commit()
    data = client.get("/llm/v1/models", headers=_auth(gateway["key"])).get_json()["data"]
    assert [m["id"] for m in data] == ["qwen3.5-9b"]
    resp = client.post("/llm/v1/chat/completions", headers=_auth(gateway["key"]),
                       json={"model": "qwen3.5-27b", "messages": [{"role": "user", "content": "x"}]})
    assert resp.status_code == 404
    assert gateway["calls"] == []


def test_chat_completion_rewrites_model_and_records_cost(client, gateway):
    resp = client.post("/llm/v1/chat/completions", headers={**_auth(gateway["key"]), "X-MCPRack-Client": "cline/test"},
                       json={"model": "qwen3.5-27b", "messages": [{"role": "user", "content": "x"}]})
    assert resp.status_code == 200
    assert resp.get_json()["model"] == "qwen3.5-27b"
    call = gateway["calls"][0]
    assert call["payload"]["model"] == UPSTREAM_ID
    assert call["up"]["api_key"] == "upstream-secret"
    row = LlmUsage.query.one()
    assert (row.prompt_tokens, row.cached_tokens, row.completion_tokens) == (1000, 600, 200)
    assert row.client == "cline/test"
    assert row.api_token_id == gateway["token_id"]
    # 400 fresh x $1 + 600 cached x $0.1 + 200 out x $10, per million
    assert row.cost_usd == pytest.approx((400 * 1.0 + 600 * 0.1 + 200 * 10.0) / 1e6)
    assert row.prompt_ms == 1000.0 and row.predicted_ms == 10000.0


def test_model_defaults_and_upstream_id_accepted(client, gateway):
    client.post("/llm/v1/chat/completions", headers=_auth(gateway["key"]),
                json={"messages": [{"role": "user", "content": "x"}]})
    client.post("/llm/v1/chat/completions", headers=_auth(gateway["key"]),
                json={"model": UPSTREAM_ID, "messages": [{"role": "user", "content": "x"}]})
    assert [c["payload"]["model"] for c in gateway["calls"]] == [UPSTREAM_ID, UPSTREAM_ID]
    assert {row.model_alias for row in LlmUsage.query.all()} == {"qwen3.5-27b"}


def test_stream_passthrough_forces_usage_and_bills(client, gateway):
    chunk = {"choices": [{"delta": {"content": "hi"}}], "model": UPSTREAM_ID}
    last = {"choices": [], "model": UPSTREAM_ID, **{k: v for k, v in _answer().items() if k in ("usage", "timings")}}
    gateway["fake"].response = FakeResponse(lines=[
        f"data: {json.dumps(chunk)}\n".encode(), b"\n",
        f"data: {json.dumps(last)}\n".encode(), b"\n",
        b"data: [DONE]\n", b"\n",
    ])
    resp = client.post("/llm/v1/chat/completions", headers=_auth(gateway["key"]),
                       json={"model": "qwen3.5-27b", "stream": True, "messages": [{"role": "user", "content": "x"}]})
    body = resp.get_data()
    assert resp.status_code == 200
    assert b'"model":"qwen3.5-27b"' in body and UPSTREAM_ID.encode() not in body
    assert gateway["calls"][0]["payload"]["stream_options"] == {"include_usage": True}
    row = LlmUsage.query.one()
    assert row.status == "ok"
    assert row.completion_tokens == 200


def test_upstream_error_is_passed_through_and_logged(client, gateway, monkeypatch):
    def failing(up, path, payload, stream):
        raise urllib.error.HTTPError("http://llm.test", 400, "bad", {"Content-Type": "application/json"},
                                     io.BytesIO(b'{"error":{"message":"exceeds the available context size"}}'))

    monkeypatch.setattr(llm_gateway, "_upstream_request", failing)
    resp = client.post("/llm/v1/chat/completions", headers=_auth(gateway["key"]),
                       json={"model": "qwen3.5-27b", "messages": [{"role": "user", "content": "x"}]})
    assert resp.status_code == 400
    assert b"context size" in resp.get_data()
    row = LlmUsage.query.one()
    assert row.status == "error" and row.cost_usd == 0


def test_gateway_off_answers_503(app, client, gateway):
    app.config["LLM_UPSTREAM_BASE_URL"] = ""
    resp = client.post("/llm/v1/chat/completions", headers=_auth(gateway["key"]),
                       json={"messages": [{"role": "user", "content": "x"}]})
    assert resp.status_code == 503


def test_recommended_llm_points_at_gateway(app, gateway):
    user = db.session.get(User, gateway["user_id"])
    with app.test_request_context():
        llm = recommended_llm(app.config, user=user)
    assert llm["base_url"] == "https://mcprack.test/llm/v1"
    assert llm["model"] == "qwen3.5-27b"
    assert llm["api_key"] is None and llm["gateway"] is True
    assert [m["id"] for m in llm["models"]] == ["qwen3.5-27b", "qwen3.5-9b"]
    assert llm["models"][1]["max_input_tokens"] == 65536


def test_me_llm_key_mints_scoped_key_and_revokes_previous(app, client, gateway):
    raw, token = ApiToken.generate("sync", gateway["user_id"], scopes=["config:read", "llm:access"])
    db.session.add(token)
    db.session.commit()
    first = client.post("/api/v1/me/llm-key", headers=_auth(raw), json={"client": "cline", "host": "pc1"})
    assert first.status_code == 201
    body = first.get_json()["data"]
    assert body["name"] == "llm:cline@pc1"
    assert body["base_url"] == "https://mcprack.test/llm/v1"
    second = client.post("/api/v1/me/llm-key", headers=_auth(raw), json={"client": "cline", "host": "pc1"})
    assert second.status_code == 201
    assert client.get("/llm/v1/models", headers=_auth(body["token"])).status_code == 401
    assert client.get("/llm/v1/models", headers=_auth(second.get_json()["data"]["token"])).status_code == 200


def test_me_llm_key_refused_for_config_only_token(client, gateway):
    raw, token = ApiToken.generate("sync", gateway["user_id"], scopes=["config:read"])
    db.session.add(token)
    db.session.commit()
    assert client.post("/api/v1/me/llm-key", headers=_auth(raw), json={}).status_code == 403


def test_usage_summary_and_api(app, client, gateway):
    for _ in range(2):
        client.post("/llm/v1/chat/completions", headers=_auth(gateway["key"]),
                    json={"model": "qwen3.5-27b", "messages": [{"role": "user", "content": "x"}]})
    resp = client.get("/api/v1/me/llm/usage?group_by=model&usd_czk=20", headers=_auth(gateway["key"]))
    assert resp.status_code == 200
    data = resp.get_json()["data"]
    assert data["rows"][0]["key"] == "qwen3.5-27b"
    assert data["total"]["calls"] == 2
    assert data["total"]["cost_czk"] == round(data["total"]["cost_usd"] * 20, 2)
    # what the upstream charged is internal: not for the user
    assert "upstream_cost_usd" not in data["total"]
    assert all("upstream_cost_usd" not in row for row in data["rows"])
    start, end = llm_usage.month_range()
    by_user = llm_usage.summary(start, end, group_by="user")
    assert by_user[0]["key"] == "alice" and by_user[0]["completion_tokens"] == 400


def test_cost_model_prices():
    cost = llm_pricing.CostModel(power_w=500, kwh_czk=6, capex_czk=0, lifetime_years=3, utilization=1,
                                 margin=0, cache_read_share=0.1, usd_czk=20)
    # 3 CZK/h; 1000 tok/s = 3.6 M tok/h -> 0.8333 CZK/Mtok -> 0.0417 USD
    prices = cost.prices(1000, 10)
    assert prices["price_input"] == pytest.approx(0.0417, abs=1e-4)
    assert prices["price_output"] == pytest.approx(4.1667, abs=1e-4)
    assert prices["price_cache_read"] == pytest.approx(0.0042, abs=1e-4)


def test_calibrate_uses_ledger_throughput(app, gateway):
    model = LlmModel.query.filter_by(alias="qwen3.5-27b").one()
    llm_gateway.record_usage(model=model, user_id=gateway["user_id"],
                             usage={"prompt_tokens": 2000, "cached_tokens": 0, "completion_tokens": 500,
                                    "prompt_ms": 4000.0, "predicted_ms": 25000.0})
    prompt_tps, gen_tps, calls = llm_pricing.measured_throughput("qwen3.5-27b")
    assert prompt_tps == pytest.approx(500)
    assert gen_tps == pytest.approx(20)
    assert calls == {"prompt_calls": 1, "generation_calls": 1}


def test_seed_from_recommended(app):
    app.config.update(RECOMMENDED_LLM_MODEL="m1", RECOMMENDED_LLM_CONTEXT_WINDOW="8192")
    model = llm_gateway.seed_from_recommended(app.config)
    assert model.alias == "m1" and model.context_window == 8192 and model.is_default
    assert llm_gateway.seed_from_recommended(app.config) is None


def test_web_chat_call_is_recorded_with_gateway_model(app, gateway, monkeypatch):
    from mcprack import chat

    def fake_urlopen(req, timeout):
        assert req.full_url == "http://llm.test:8080/v1/chat/completions"
        assert req.headers["Authorization"] == "Bearer upstream-secret"
        return FakeResponse(json.dumps(_answer()).encode())

    monkeypatch.setattr(chat.endpoint_policy, "open_without_redirects", fake_urlopen)
    user = db.session.get(User, gateway["user_id"])
    with app.test_request_context():
        engine = llm_gateway.chat_engine(app.config, user)
        assert engine["model"] == UPSTREAM_ID and engine["alias"] == "qwen3.5-27b"
        chat._llm_request(engine, {"model": engine["model"], "messages": []}, 5)
    row = LlmUsage.query.one()
    assert row.client == "web-chat" and row.model_alias == "qwen3.5-27b" and row.cost_usd > 0


def _listing(*ids):
    return {"object": "list", "data": [{"id": i, "object": "model"} for i in ids]}


def test_sync_adds_new_models_disabled_and_hides_vanished_ones(app, gateway, monkeypatch):
    monkeypatch.setattr(llm_gateway, "_upstream_get", lambda up, path: _listing(UPSTREAM_ID, "brand-new"))
    result = llm_gateway.sync_upstream_models(app.config)
    assert result["created"] == ["brand-new"]
    assert result["missing"] == ["qwen3.5-9b"]
    new = LlmModel.query.filter_by(alias="brand-new").one()
    assert new.enabled is False and new.available is True
    kept = LlmModel.query.filter_by(alias="qwen3.5-27b").one()
    assert kept.price_input == 1.0 and kept.is_default and kept.upstream_seen_at is not None
    assert [m.alias for m in llm_gateway.all_models()] == ["qwen3.5-27b"]

    monkeypatch.setattr(llm_gateway, "_upstream_get", lambda up, path: _listing(UPSTREAM_ID, "qwen3.5-9b"))
    result = llm_gateway.sync_upstream_models(app.config)
    assert result["restored"] == ["qwen3.5-9b"] and result["created"] == []


def test_sync_keeps_state_when_upstream_fails_or_is_empty(app, gateway, monkeypatch):
    def boom(up, path):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(llm_gateway, "_upstream_get", boom)
    with pytest.raises(RuntimeError):
        llm_gateway.sync_upstream_models(app.config)
    monkeypatch.setattr(llm_gateway, "_upstream_get", lambda up, path: _listing())
    with pytest.raises(RuntimeError):
        llm_gateway.sync_upstream_models(app.config)
    assert LlmModel.query.filter_by(available=False).count() == 0


# --- OpenRouter as a second upstream ---------------------------------------------------------

OR_ENTRIES = [
    {"id": "anthropic/claude-sonnet", "name": "Claude Sonnet", "context_length": 200000,
     "pricing": {"prompt": "0.000003", "completion": "0.000015", "input_cache_read": "0.0000003"},
     "top_provider": {"max_completion_tokens": 64000},
     "architecture": {"input_modalities": ["text", "image"]},
     "supported_parameters": ["tools", "reasoning"]},
    {"id": "openrouter/auto", "pricing": {"prompt": "-1", "completion": "-1"}},
]


@pytest.fixture
def openrouter(gateway, app):
    app.config.update(LLM_OPENROUTER_API_KEY="or-secret", PUBLIC_BASE_URL="https://mcprack.test",
                      LLM_OPENROUTER_MARGIN=0.5)
    db.session.add(LlmModel(alias="sonnet", upstream_model="anthropic/claude-sonnet", provider="openrouter",
                            price_input=4.5, price_output=22.5))
    db.session.commit()
    return gateway


def test_openrouter_model_routed_with_headers_and_usage_cost(client, openrouter):
    answer = _answer(model="anthropic/claude-sonnet")
    del answer["timings"]
    answer["usage"]["cost"] = 0.0042
    openrouter["fake"].response = FakeResponse(json.dumps(answer).encode())
    resp = client.post("/llm/v1/chat/completions", headers=_auth(openrouter["key"]),
                       json={"model": "sonnet", "messages": [{"role": "user", "content": "x"}]})
    assert resp.status_code == 200
    assert resp.get_json()["model"] == "sonnet"
    call = openrouter["calls"][0]
    assert call["up"]["base_url"] == "https://openrouter.ai/api/v1"
    assert call["up"]["api_key"] == "or-secret"
    assert call["up"]["headers"] == {"HTTP-Referer": "https://mcprack.test", "X-Title": "mcprack"}
    assert call["payload"]["model"] == "anthropic/claude-sonnet"
    assert call["payload"]["usage"] == {"include": True}
    row = LlmUsage.query.one()
    assert row.provider == "openrouter"
    assert row.upstream_cost_usd == pytest.approx(0.0042)
    assert row.cost_usd == pytest.approx((400 * 4.5 + 600 * 0 + 200 * 22.5) / 1e6)  # above upstream cost x margin


def test_local_model_gets_no_openrouter_extras(client, openrouter):
    client.post("/llm/v1/chat/completions", headers=_auth(openrouter["key"]),
                json={"model": "qwen3.5-27b", "messages": [{"role": "user", "content": "x"}]})
    call = openrouter["calls"][0]
    assert call["up"]["api_key"] == "upstream-secret"
    assert "usage" not in call["payload"]
    assert LlmUsage.query.one().provider == "local"


def test_gateway_runs_with_openrouter_only(app, client, gateway):
    app.config.update(LLM_UPSTREAM_BASE_URL="", LLM_OPENROUTER_API_KEY="or-secret")
    LlmModel.query.update({"enabled": False})
    db.session.add(LlmModel(alias="sonnet", upstream_model="anthropic/claude-sonnet", provider="openrouter",
                            is_default=True))
    db.session.commit()
    assert llm_gateway.enabled(app.config)
    data = client.get("/llm/v1/models", headers=_auth(gateway["key"])).get_json()["data"]
    assert [m["id"] for m in data] == ["sonnet"]


def test_unconfigured_provider_models_are_not_offered(client, gateway):
    db.session.add(LlmModel(alias="sonnet", upstream_model="anthropic/claude-sonnet", provider="openrouter"))
    db.session.commit()
    data = client.get("/llm/v1/models", headers=_auth(gateway["key"])).get_json()["data"]
    assert "sonnet" not in [m["id"] for m in data]
    resp = client.post("/llm/v1/chat/completions", headers=_auth(gateway["key"]),
                       json={"model": "sonnet", "messages": [{"role": "user", "content": "x"}]})
    assert resp.status_code == 404


def test_openrouter_key_is_not_exposed(client, openrouter):
    resp = client.get("/llm/v1/models", headers=_auth(openrouter["key"]))
    assert "or-secret" not in resp.get_data(as_text=True)
    assert "or-secret" not in json.dumps(recommended_llm(client.application.config, None) or {})


def test_stream_usage_cost_recorded(client, openrouter):
    chunk = {"model": "anthropic/claude-sonnet", "choices": [],
             "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.001}}
    openrouter["fake"].response = FakeResponse(lines=[
        b": OPENROUTER PROCESSING\n", b"data: " + json.dumps(chunk).encode() + b"\n", b"data: [DONE]\n"])
    resp = client.post("/llm/v1/chat/completions", headers=_auth(openrouter["key"]),
                       json={"model": "sonnet", "stream": True, "messages": [{"role": "user", "content": "x"}]})
    resp.get_data()
    row = LlmUsage.query.one()
    assert row.status == "ok" and row.upstream_cost_usd == pytest.approx(0.001)


def _sync_with(monkeypatch, per_provider):
    def fake_get(up, path):
        value = per_provider[up["name"]]
        if isinstance(value, Exception):
            raise value
        return {"data": value}

    monkeypatch.setattr(llm_gateway, "_upstream_get", fake_get)


def test_sync_openrouter_prices_with_margin_and_creates_disabled(app, openrouter, monkeypatch):
    entries = [{**OR_ENTRIES[0], "id": "vendor/new-model"}, OR_ENTRIES[1]]
    _sync_with(monkeypatch, {"local": [{"id": UPSTREAM_ID}, {"id": "qwen3.5-9b"}], "openrouter": entries})
    result = llm_gateway.sync_upstream_models(app.config)
    assert sorted(result["created"]) == ["openrouter/auto", "vendor/new-model"]
    created = LlmModel.query.filter_by(alias="vendor/new-model").one()
    assert created.provider == "openrouter" and created.enabled is False and created.price_auto is True
    assert created.price_input == pytest.approx(3 * 1.5) and created.price_output == pytest.approx(15 * 1.5)
    assert created.price_cache_read == pytest.approx(0.3 * 1.5)
    assert created.context_window == 200000 and created.max_output_tokens == 64000
    assert created.supports_vision and created.thinking_toggle and created.efforts() == ["low", "medium", "high"]
    assert created.display_name == "Claude Sonnet"
    auto = LlmModel.query.filter_by(alias="openrouter/auto").one()  # negative prices: no auto pricing
    assert auto.price_auto is False and auto.price_input == 0


def test_sync_missing_is_per_provider_and_reprices_auto_only(app, openrouter, monkeypatch):
    LlmModel.query.filter_by(alias="sonnet").update({"price_auto": True})
    db.session.commit()
    _sync_with(monkeypatch, {"local": RuntimeError("down"), "openrouter": OR_ENTRIES})
    result = llm_gateway.sync_upstream_models(app.config)
    assert "local" in result["errors"] and result["providers"].keys() == {"openrouter"}
    assert LlmModel.query.filter_by(provider="local", available=False).count() == 0  # local models untouched
    assert result["repriced"] == ["sonnet"]
    assert LlmModel.query.filter_by(alias="sonnet").one().price_input == pytest.approx(4.5)
    # manual price: no longer auto, sync leaves it
    LlmModel.query.filter_by(alias="sonnet").update({"price_auto": False, "price_input": 99.0})
    db.session.commit()
    llm_gateway.sync_upstream_models(app.config, provider="openrouter")
    assert LlmModel.query.filter_by(alias="sonnet").one().price_input == 99.0


def test_sync_hides_only_that_providers_vanished_models(app, openrouter, monkeypatch):
    _sync_with(monkeypatch, {"local": [{"id": UPSTREAM_ID}, {"id": "qwen3.5-9b"}],
                             "openrouter": [{"id": "other/model"}]})
    llm_gateway.sync_upstream_models(app.config)
    assert LlmModel.query.filter_by(alias="sonnet").one().available is False
    assert LlmModel.query.filter_by(alias="qwen3.5-27b").one().available is True


def test_sync_rejects_unconfigured_or_unknown_provider(app, gateway):
    with pytest.raises(RuntimeError):
        llm_gateway.sync_upstream_models(app.config, provider="openrouter")
    with pytest.raises(RuntimeError):
        llm_gateway.sync_upstream_models(app.config, provider="nope")


def test_chat_reasoning_payload_for_openrouter(app):
    from mcprack import chat

    llm = {"upstream_provider": "openrouter", "thinking_toggle": True, "reasoning_efforts": ["low", "high"]}
    assert chat._reasoning_payload(llm, "high") == {"reasoning": {"effort": "high"}}
    assert chat._reasoning_payload(llm, "off") == {"reasoning": {"enabled": False}}
    local = {"upstream_provider": "local", "thinking_toggle": True, "reasoning_efforts": ["low"]}
    assert chat._reasoning_payload(local, "off") == {"chat_template_kwargs": {"enable_thinking": False}}


def test_admin_api_provider_and_manual_price_disables_auto(app, client, gateway):
    from mcprack import api  # noqa: F401  (routes registered)

    model = LlmModel(alias="m", upstream_model="m", provider="openrouter", price_auto=True)
    db.session.add(model)
    db.session.commit()
    with app.test_request_context():
        assert api._apply_llm_model(model, {"price_input": 2}) is None
        assert model.price_auto is False
        assert api._apply_llm_model(model, {"provider": "bogus"})[1] == 400
        assert api._apply_llm_model(model, {"provider": "local", "price_auto": True}) is None
        assert model.provider == "local" and model.price_auto is True


def test_openrouter_routing_fields_are_stripped(client, openrouter):
    client.post("/llm/v1/chat/completions", headers=_auth(openrouter["key"]),
                json={"model": "sonnet", "models": ["x/expensive"], "route": "fallback", "provider": {"order": ["a"]},
                      "plugins": [{"id": "web"}], "transforms": ["middle-out"], "preset": "p",
                      "messages": [{"role": "user", "content": "x"}]})
    payload = openrouter["calls"][0]["payload"]
    assert payload["model"] == "anthropic/claude-sonnet"
    assert not {"models", "route", "provider", "plugins", "transforms", "preset"} & payload.keys()


def test_openrouter_bills_at_least_upstream_cost_plus_margin(client, openrouter):
    answer = _answer(model="anthropic/claude-sonnet")
    answer["usage"]["cost"] = 1.0
    openrouter["fake"].response = FakeResponse(json.dumps(answer).encode())
    client.post("/llm/v1/chat/completions", headers=_auth(openrouter["key"]),
                json={"model": "sonnet", "messages": [{"role": "user", "content": "x"}]})
    assert LlmUsage.query.one().cost_usd == pytest.approx(1.5)


def test_sync_takes_context_of_local_models_from_llama_cpp(app, gateway, monkeypatch):
    def entry(model_id, size):
        return {"id": model_id, "owned_by": "llamacpp", "context_length": 262144,
                "status": {"args": ["llama-server", "--ctx-size", str(size), "--parallel", "2"]}}

    LlmModel.query.filter_by(upstream_model="qwen3.5-9b").one().context_window = None
    db.session.commit()
    _sync_with(monkeypatch, {"local": [entry(UPSTREAM_ID, 8192), entry("qwen3.5-9b", 65536),
                                       entry("gemma-new", 32768)]})
    llm_gateway.sync_upstream_models(app.config)
    windows = {m.upstream_model: m.context_window for m in LlmModel.query.all()}
    assert windows["gemma-new"] == 16384
    assert windows["qwen3.5-9b"] == 32768  # was empty
    assert windows[UPSTREAM_ID] == 32768  # set by hand: kept


def test_sync_follows_vision_of_llama_cpp(app, gateway, monkeypatch):
    def entry(*modalities):
        return {"id": UPSTREAM_ID, "architecture": {"input_modalities": list(modalities)}}

    def sync(*modalities):
        _sync_with(monkeypatch, {"local": [entry(*modalities)]})
        llm_gateway.sync_upstream_models(app.config)
        return LlmModel.query.filter_by(upstream_model=UPSTREAM_ID).one()

    model = sync("text", "image")
    assert model.supports_vision
    model.supports_vision = False  # an administrator's choice
    db.session.commit()
    assert not sync("text", "image").supports_vision  # nothing changed upstream
    sync("text")
    assert sync("text", "image").supports_vision


def test_auto_calibration_prices_only_auto_models_with_enough_calls(app, gateway, monkeypatch):
    model = LlmModel.query.filter_by(upstream_model=UPSTREAM_ID).one()
    cost = llm_pricing.CostModel.from_config(app.config)
    calls = {"prompt_calls": 10, "generation_calls": 10}
    monkeypatch.setattr(llm_pricing, "measured_throughput", lambda alias, since=None: (500.0, 50.0, calls))
    model.price_auto = False
    assert llm_pricing.auto_calibrate([model], cost) == []
    model.price_auto = True
    calls["generation_calls"] = 9
    assert llm_pricing.auto_calibrate([model], cost) == []
    calls["generation_calls"] = 10
    assert llm_pricing.auto_calibrate([model], cost) == [model.alias]
    assert model.price_output == cost.price_per_mtok_usd(50.0)
    assert llm_pricing.auto_calibrate([model], cost) == []
