"""Sessions of captured samples, their replay and what deleting them takes along."""

import http.server
import json
import threading
import time

import pytest

from mcprack import llm_backends, training, training_replay
from mcprack.extensions import db
from mcprack.models import LlmModel, LlmUsage, TrainingReplay, TrainingReplayStep, TrainingSample

from test_training_mode import FakeResponse, _grant_and_consent, training_env  # noqa: F401 - fixture


def _user(content):
    return {"role": "user", "content": content}


def _response(message):
    return {"choices": [{"index": 0, "message": {"role": "assistant", **message}, "finish_reason": "stop"}]}


def _record(user, messages, answer, source="gateway"):
    return training.record_sample(user_id=user.id, usage_id=None, source=source, model_alias="qwen3.5-27b",
                                  request={"messages": messages}, response=_response(answer))


def _tool_call(arguments):
    return {"content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "fs__read", "arguments": arguments}}]}


def test_tool_loop_and_next_turn_share_a_session(app, training_env):
    user = training_env["user"]
    _grant_and_consent(app, user)
    first = _record(user, [_user("read it")], _tool_call('{"path": "a", "n": 1}'))
    # the client quotes the call with other key order and spacing
    history = [_user("read it"), {"role": "assistant", **_tool_call('{"n":1,"path":"a"}')},
               {"role": "tool", "tool_call_id": "c1", "content": "text"}]
    second = _record(user, history, {"content": "<think>hm</think>It says  text."})
    # a shortened history keeps only the latest turn
    third = _record(user, [_user("read it"), {"role": "assistant", "content": "It says text."}, _user("thanks")],
                    {"content": "Welcome."})
    assert first.session_id == second.session_id == third.session_id


def test_unrelated_conversations_stay_apart(app, training_env):
    user, other = training_env["user"], training_env["user2"]
    _grant_and_consent(app, user)
    _grant_and_consent(app, other)
    first = _record(user, [_user("hi")], {"content": "Hello."})
    quoting = [_user("hi"), {"role": "assistant", "content": "Hello."}, _user("more")]
    assert _record(user, [_user("hi")], {"content": "Hello."}).session_id != first.session_id
    assert _record(other, quoting, {"content": "ok"}).session_id != first.session_id
    assert _record(user, quoting, {"content": "ok"}, source="web-chat").session_id != first.session_id


def test_link_sessions_fills_in_old_samples(app, training_env):
    user = training_env["user"]
    _grant_and_consent(app, user)
    _record(user, [_user("hi")], {"content": "Hello."})
    _record(user, [_user("hi"), {"role": "assistant", "content": "Hello."}, _user("more")], {"content": "ok"})
    TrainingSample.query.update({"session_id": None, "answer_hash": None})
    db.session.commit()
    assert training.link_sessions() == 2
    assert len({row.session_id for row in TrainingSample.query}) == 1
    assert training.link_sessions() == 0


def _replay(creator, samples):
    replay = TrainingReplay(created_by_id=creator.id, models_json="[]")
    for sample in samples:
        replay.steps.append(TrainingReplayStep(sample_id=sample.id, model_alias="m"))
    db.session.add(replay)
    db.session.commit()
    return replay


def _two_users(app, env):
    user, other = env["user"], env["user2"]
    _grant_and_consent(app, user)
    _grant_and_consent(app, other)
    mine = _record(user, [_user("a")], {"content": "A"})
    theirs = _record(other, [_user("b")], {"content": "B"})
    return user, other, mine, theirs


def test_deleting_samples_deletes_their_results(app, training_env):
    user, other, mine, theirs = _two_users(app, training_env)
    _replay(user, [mine])
    mixed = _replay(other, [mine, theirs])
    assert training.delete_samples(user, actor=user) == 1
    assert [step.sample_id for step in TrainingReplayStep.query] == [theirs.id]
    # a run with nothing left goes as well
    assert [replay.id for replay in TrainingReplay.query] == [mixed.id]


def test_purge_and_user_deletion_delete_results(app, training_env):
    from datetime import datetime, timedelta, timezone

    user, other, mine, theirs = _two_users(app, training_env)
    _replay(other, [mine, theirs])
    mine.created_at = datetime.now(timezone.utc) - timedelta(days=30)
    db.session.commit()
    app.config["TRAINING_SAMPLE_RETENTION_DAYS"] = 7
    assert training.purge_expired() == 1
    assert TrainingReplayStep.query.count() == 1

    db.session.delete(other)
    db.session.commit()
    assert TrainingReplayStep.query.count() == 0
    assert TrainingReplay.query.count() == 0


SCHEMA = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
TOOLS = [{"type": "function", "function": {"name": "fs__read", "parameters": SCHEMA}}]


def _replayable(app, env):
    """A user with one recorded tool call and a second local model."""
    user = env["user"]
    _grant_and_consent(app, user)
    db.session.add(LlmModel(alias="other", upstream_model="other-upstream", context_window=32768,
                            price_input=1.0, price_output=10.0))
    db.session.commit()
    sample = training.record_sample(
        user_id=user.id, usage_id=None, source="gateway", model_alias="qwen3.5-27b",
        request={"messages": [_user("read a")], "tools": TOOLS, "reasoning_effort": "high"},
        response=_response(_tool_call('{"path": "a"}')))
    return user, sample


def _answers(env, message, **extra):
    env["fake"].response = FakeResponse(json.dumps(
        {**_response(message), "usage": {"prompt_tokens": 100, "completion_tokens": 20}, **extra}).encode())


def _replayed():
    return TrainingReplayStep.query.filter_by(kind="replayed").one()


def test_replay_compares_and_costs_nothing(app, training_env):
    user, sample = _replayable(app, training_env)
    replay = training_replay.create(user, [sample.session_id], ["other"])
    _answers(training_env, _tool_call('{"path": "b"}'))
    assert training_replay.run_pending() == 1
    step = _replayed()
    checks = json.loads(step.checks_json)
    assert step.status == "ok" and step.completion_tokens == 20
    assert checks["tools_match"] and checks["arguments_valid"] and checks["tools_exist"]
    assert checks["arguments_match"] is False
    sent = training_env["calls"][-1]["payload"]
    assert sent["model"] == "other-upstream" and sent["stream"] is False
    assert "reasoning_effort" not in sent  # the model offers none
    usage = LlmUsage.query.one()
    assert (usage.billing_mode, usage.cost_usd, usage.user_id) == ("replay", 0, None)
    assert usage.list_cost_usd > 0
    recorded = TrainingReplayStep.query.filter_by(kind="recorded").one()
    assert json.loads(recorded.checks_json)["arguments_valid"] is True
    assert TrainingSample.query.count() == 1  # a replay is never collected
    db.session.refresh(replay)
    assert replay.status == "done"


@pytest.mark.parametrize("arguments,valid", [('{"path": 1}', False), ("not json", False)])
def test_invalid_arguments_are_found(app, training_env, arguments, valid):
    user, sample = _replayable(app, training_env)
    training_replay.create(user, [sample.session_id], ["other"])
    _answers(training_env, _tool_call(arguments))
    training_replay.run_pending()
    assert json.loads(_replayed().checks_json)["arguments_valid"] is valid


@pytest.fixture()
def http_server():
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/", hits
    server.shutdown()


def test_a_client_schema_cannot_make_the_server_fetch(http_server):
    url, hits = http_server
    for schema in [
        {"$ref": url + "schema"},
        {"x": {"$id": url, "s": {"$ref": "schema"}}, "$ref": "#/x/s"},
        {"$id": url, "properties": {"a": {"$ref": "schema"}}},
    ]:
        assert training_replay._arguments_valid([["t", '{"a": 1}']], {"t": schema}) is None
    assert hits == []


def test_local_references_still_validate():
    schema = {"$defs": {"p": {"type": "string"}}, "properties": {"a": {"$ref": "#/$defs/p"}}}
    assert training_replay._arguments_valid([["t", '{"a": 1}']], {"t": schema}) is False


def test_create_refuses_what_is_not_allowed(app, training_env):
    user, sample = _replayable(app, training_env)
    other = training_env["user2"]
    for who, session, models, code in [
        (other, sample.session_id, ["other"], "session_not_found"),
        (user, sample.session_id, ["cloud"], "model_not_allowed"),
        (user, sample.session_id, [], "no_model"),
    ]:
        with pytest.raises(training_replay.ReplayError) as error:
            training_replay.create(who, [session], models)
        assert error.value.code == code
    with pytest.raises(training_replay.ReplayError) as error:
        training_replay.create(other, [sample.session_id], ["other"], scope="all")
    assert error.value.code == "forbidden"
    app.config["TRAINING_REPLAY_MAX_STEPS"] = 0
    with pytest.raises(training_replay.ReplayError) as error:
        training_replay.create(user, [sample.session_id], ["other"])
    assert error.value.code == "too_many_steps"


def test_withdrawn_consent_stops_the_replay(app, training_env):
    user, sample = _replayable(app, training_env)
    training_replay.create(user, [sample.session_id], ["other"])
    training.withdraw(user)
    training_replay.run_pending()
    assert _replayed().status == "skipped"
    assert training_env["calls"] == []


def test_live_traffic_comes_first(app, training_env, monkeypatch):
    user, sample = _replayable(app, training_env)
    training_replay.create(user, [sample.session_id], ["other"])

    class Target:
        id = 1

    monkeypatch.setattr(llm_backends, "candidates", lambda *a, **k: [Target()])
    monkeypatch.setattr(llm_backends, "inflight_counts", lambda: {1: 1})
    assert training_replay.run_pending(max_wait=0) == 0
    assert _replayed().status == "queued"
    assert TrainingReplay.query.one().status == "running"


def test_upstream_error_is_kept_with_the_step(app, training_env):
    user, sample = _replayable(app, training_env)
    training_replay.create(user, [sample.session_id], ["other"])
    training_env["fake"].response = FakeResponse(b"not json")
    training_replay.run_pending()
    assert _replayed().status == "error"
    assert TrainingReplay.query.one().status == "done"


@pytest.mark.parametrize("tool_calls", [5, "x", [{"function": {"name": {"a": 1}, "arguments": "[" * 100000}}]])
def test_odd_client_messages_still_leave_a_sample(app, training_env, tool_calls):
    user = training_env["user"]
    _grant_and_consent(app, user)
    history = [_user("q"), {"role": "assistant", "content": "a", "tool_calls": tool_calls}, _user("r")]
    assert _record(user, history, {"content": "ok"}).session_id


def test_unclosed_thinking_tags_are_handled_in_one_pass():
    assert training._text("<think>a</think>b <think>c") == "b <think>c"
    assert len(training._text("<think>" * 200000)) == 7 * 200000


def _doubling(levels):
    """References that double the work at every level."""
    defs = {f"d{i}": {"allOf": [{"$ref": f"#/$defs/d{i + 1}"}] * 2} for i in range(levels)}
    defs[f"d{levels}"] = {"type": "object"}
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", "$defs": defs, "$ref": "#/$defs/d0"}


@pytest.mark.parametrize("schema,arguments", [
    ({"properties": {"a": {"pattern": "^(a+)+$"}}}, {"a": "a" * 40 + "!"}),
    (_doubling(40), {}),
    # references into a bundled metaschema and very wide work within one keyword
    ({"$ref": "https://json-schema.org/draft/2020-12/schema", "allOf": [_doubling(40)]}, {}),
    ({"allOf": [{"items": {}}] * 3000}, list(range(30000))),
])
def test_an_expensive_validation_is_given_up(schema, arguments):
    started = time.monotonic()
    assert training_replay._arguments_valid([["t", json.dumps(arguments)]], {"t": schema}) is None
    assert time.monotonic() - started < 15


def test_deeply_nested_arguments_are_invalid():
    assert training_replay._arguments_valid([["t", "[" * 100000]], {}) is False


def test_a_failing_step_does_not_block_the_queue(app, training_env, monkeypatch, caplog):
    user, sample = _replayable(app, training_env)
    training_replay.create(user, [sample.session_id], ["other"])
    _answers(training_env, {"content": "ok"})

    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(training_replay, "checks", broken)
    assert training_replay.run_pending() == 1
    assert _replayed().status == "error"
    assert TrainingReplay.query.one().status == "done"
    assert "boom" not in caplog.text


@pytest.mark.parametrize("change", ["inactive", "model_taken_away"])
def test_rights_are_checked_again_when_a_step_runs(app, training_env, monkeypatch, change):
    user, sample = _replayable(app, training_env)
    training_replay.create(user, [sample.session_id], ["other"])
    if change == "inactive":
        user.is_active_flag = False
        db.session.commit()
    else:
        monkeypatch.setattr(training_replay.llm_gateway, "allowed_models", lambda who: [])
    training_replay.run_pending()
    assert _replayed().status == "skipped"
    assert training_env["calls"] == []


def test_an_administrator_who_lost_the_role_reads_no_more(app, training_env):
    user, sample = _replayable(app, training_env)
    admin = training_env["user2"]
    admin.is_admin = True
    db.session.commit()
    training_replay.create(admin, [sample.session_id], ["other"], scope="all")
    admin.is_admin = False
    db.session.commit()
    training_replay.run_pending()
    assert _replayed().status == "skipped"
    assert training_env["calls"] == []


def test_what_goes_to_the_validator_is_limited(monkeypatch):
    handed = []
    monkeypatch.setattr(training_replay, "_validate",
                        lambda schemas, calls: handed.append((schemas, calls)) or [True] * len(calls))
    schema = {"type": "object", "description": "x" * 100_000}
    assert training_replay._arguments_valid([["t", "{}"]] * 500, {"t": schema}) is None
    schemas, calls = handed[0]
    assert list(schemas) == ["t"] and len(calls) == training_replay.MAX_VALIDATED_CALLS
    huge = {"type": "object", "description": "x" * 300_000}
    assert training_replay._arguments_valid([["t", "{}"]], {"t": huge}) is None
    assert len(handed) == 1


def test_a_rejected_schema_is_measured_only_once(monkeypatch):
    measured, dumps = [], json.dumps
    monkeypatch.setattr(training_replay.json, "dumps", lambda value: measured.append(1) or dumps(value))
    huge = {"type": "object", "description": "x" * 300_000}
    assert training_replay._arguments_valid([["t", "{}"]] * 10_000, {"t": huge}) is None
    assert len(measured) == 1
