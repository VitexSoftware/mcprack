"""Training mode ("pay with data"): consent, billing, collection, export."""

import json

import pytest

from mcprack import llm_gateway, training
from mcprack.extensions import db
from mcprack.models import ApiToken, LlmModel, LlmUsage, TrainingSample, User

UPSTREAM_ID = "/var/lib/llm/Qwen_Qwen3.5-27B-Q5_K_M.gguf"


class FakeResponse:
    def __init__(self, body=b"", lines=None, status=200):
        self.status = status
        self._body = body
        self._lines = lines or []

    def read(self, *_args):
        return self._body

    def __iter__(self):
        return iter(self._lines)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass


def _answer(model=UPSTREAM_ID, prompt=1000, cached=0, completion=200):
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
                  "prompt_tokens_details": {"cached_tokens": cached}},
    }


def _auth(key):
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
def training_env(app, monkeypatch):
    app.config["TRAINING_MODE_ENABLED"] = True
    app.config["TRAINING_CONSENT_VERSION"] = "1"
    app.config["LLM_UPSTREAM_BASE_URL"] = "http://llm.test:8080/v1"
    app.config["PUBLIC_BASE_URL"] = "https://mcprack.test"
    user = User(username="alice", auth_type="local")
    user.set_password("pw-long-enough-1")
    db.session.add(user)
    user2 = User(username="bob", auth_type="local")
    user2.set_password("pw-long-enough-2")
    db.session.add(user2)
    db.session.add(LlmModel(alias="qwen3.5-27b", upstream_model=UPSTREAM_ID, context_window=32768,
                            price_input=1.0, price_output=10.0, price_cache_read=0.1, is_default=True))
    db.session.add(LlmModel(alias="cloud", upstream_model="openai/gpt-oss", provider="openrouter",
                            context_window=32768, price_input=1.0, price_output=10.0, enabled=True))
    db.session.commit()
    raw, token = ApiToken.generate("llm:cline", user.id, scopes=["llm:access"])
    db.session.add(token)
    db.session.commit()
    raw2, token2 = ApiToken.generate("llm:cline2", user2.id, scopes=["llm:access"])
    db.session.add(token2)
    db.session.commit()
    calls = []

    def fake_request(up, path, payload, stream):
        calls.append({"up": up, "path": path, "payload": payload, "stream": stream})
        return fake_request.response

    fake_request.response = FakeResponse(json.dumps(_answer()).encode())
    monkeypatch.setattr(llm_gateway, "_upstream_request", fake_request)
    # openrouter configured for the cloud model
    app.config["LLM_OPENROUTER_BASE_URL"] = "https://openrouter.ai/api/v1"
    app.config["LLM_OPENROUTER_API_KEY"] = "or-secret"
    return {"user": user, "user2": user2, "key": raw, "key2": raw2, "calls": calls, "fake": fake_request}


def _grant_and_consent(app, user):
    user.training_mode_allowed = True
    user.training_consent_at = __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
    user.training_consent_version = "1"
    db.session.commit()


def test_paid_without_grant_or_consent(client, training_env):
    # no grant -> billed normally, no sample
    resp = client.post("/llm/v1/chat/completions", headers=_auth(training_env["key"]),
                       json={"model": "qwen3.5-27b", "messages": [{"role": "user", "content": "hi"}]})
    assert resp.status_code == 200
    row = LlmUsage.query.one()
    assert row.billing_mode == "paid"
    assert row.cost_usd > 0
    assert row.list_cost_usd is None
    assert TrainingSample.query.count() == 0

    # granted but not consented -> still paid
    training_env["user"].training_mode_allowed = True
    db.session.commit()
    client.post("/llm/v1/chat/completions", headers=_auth(training_env["key"]),
                json={"model": "qwen3.5-27b", "messages": [{"role": "user", "content": "hi"}]})
    rows = LlmUsage.query.order_by(LlmUsage.id).all()
    assert rows[-1].billing_mode == "paid"
    assert TrainingSample.query.count() == 0


def test_training_non_stream_collects_and_costs_zero(client, training_env):
    _grant_and_consent(None, training_env["user"])
    resp = client.post("/llm/v1/chat/completions", headers=_auth(training_env["key"]),
                       json={"model": "qwen3.5-27b", "messages": [{"role": "user", "content": "hello"}]})
    assert resp.status_code == 200
    row = LlmUsage.query.one()
    assert row.billing_mode == "training"
    assert row.cost_usd == 0.0
    assert row.list_cost_usd and row.list_cost_usd > 0
    sample = TrainingSample.query.one()
    assert sample.user_id == training_env["user"].id
    assert sample.source == "gateway"
    assert sample.status == "ok"
    req = json.loads(sample.request_json)
    assert req["messages"][0]["content"] == "hello"
    ans = json.loads(sample.response_json)
    assert ans["choices"][0]["message"]["content"] == "hi"


def test_training_stream_collects(client, training_env):
    _grant_and_consent(None, training_env["user"])
    chunks = [
        b'data: {"id":"1","object":"chat.completion.chunk","model":"' + UPSTREAM_ID.encode() + b'","choices":[{"index":0,"delta":{"role":"assistant","content":"he"},"finish_reason":null}]}\n\n',
        b'data: {"id":"1","object":"chat.completion.chunk","model":"' + UPSTREAM_ID.encode() + b'","choices":[{"index":0,"delta":{"content":"llo"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":2,"total_tokens":12}}\n\n',
        b"data: [DONE]\n\n",
    ]
    training_env["fake"].response = FakeResponse(lines=chunks)
    resp = client.post("/llm/v1/chat/completions", headers=_auth(training_env["key"]),
                       json={"model": "qwen3.5-27b", "messages": [{"role": "user", "content": "hi"}], "stream": True})
    assert resp.status_code == 200
    b"".join(resp.response)  # consume
    row = LlmUsage.query.one()
    assert row.billing_mode == "training"
    assert row.cost_usd == 0.0
    sample = TrainingSample.query.one()
    ans = json.loads(sample.response_json)
    assert ans["choices"][0]["message"]["content"] == "hello"


def test_openrouter_paid_and_not_collected(client, training_env):
    _grant_and_consent(None, training_env["user"])
    # route cloud model to the openrouter fake
    training_env["fake"].response = FakeResponse(json.dumps(_answer(model="openai/gpt-oss")).encode())
    resp = client.post("/llm/v1/chat/completions", headers=_auth(training_env["key"]),
                       json={"model": "cloud", "messages": [{"role": "user", "content": "hi"}]})
    assert resp.status_code == 200
    row = LlmUsage.query.one()
    assert row.billing_mode == "paid"
    assert row.cost_usd > 0
    assert TrainingSample.query.count() == 0


def test_consent_version_change_deactivates(app, training_env):
    _grant_and_consent(app, training_env["user"])
    assert training.active(training_env["user"])
    app.config["TRAINING_CONSENT_VERSION"] = "2"
    assert not training.active(training_env["user"])
    # no collection when inactive
    # (call through gateway would need context; status check is enough)


def test_withdraw_and_delete_own_samples(client, app, training_env):
    _grant_and_consent(app, training_env["user"])
    # create a sample
    client.post("/llm/v1/chat/completions", headers=_auth(training_env["key"]),
                json={"model": "qwen3.5-27b", "messages": [{"role": "user", "content": "hi"}]})
    assert TrainingSample.query.count() == 1
    # withdraw without delete
    training.withdraw(training_env["user"], delete=False)
    assert not training.active(training_env["user"])
    assert TrainingSample.query.count() == 1
    # delete own
    removed = training.delete_samples(training_env["user"], actor=training_env["user"])
    assert removed == 1
    assert TrainingSample.query.count() == 0


def test_delete_only_own(app, training_env):
    _grant_and_consent(app, training_env["user"])
    _grant_and_consent(app, training_env["user2"])
    db.session.add(TrainingSample(user_id=training_env["user"].id, source="gateway", model_alias="m",
                                  consent_version="1", request_json="{}", response_json="{}", status="ok"))
    db.session.add(TrainingSample(user_id=training_env["user2"].id, source="gateway", model_alias="m",
                                  consent_version="1", request_json="{}", response_json="{}", status="ok"))
    db.session.commit()
    removed = training.delete_samples(training_env["user"], actor=training_env["user"])
    assert removed == 1
    assert TrainingSample.query.count() == 1
    assert TrainingSample.query.one().user_id == training_env["user2"].id


def test_embeddings_not_collected(client, training_env):
    _grant_and_consent(None, training_env["user"])
    training_env["fake"].response = FakeResponse(json.dumps({
        "object": "list", "model": UPSTREAM_ID,
        "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
        "usage": {"prompt_tokens": 5, "total_tokens": 5},
    }).encode())
    resp = client.post("/llm/v1/embeddings", headers=_auth(training_env["key"]),
                       json={"model": "qwen3.5-27b", "input": "hello"})
    assert resp.status_code == 200
    row = LlmUsage.query.one()
    assert row.billing_mode == "paid"
    assert TrainingSample.query.count() == 0
