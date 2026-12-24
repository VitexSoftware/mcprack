"""Sessions of captured samples and what deleting them takes along."""

from mcprack import training
from mcprack.extensions import db
from mcprack.models import TrainingReplay, TrainingReplayStep, TrainingSample

from test_training_mode import _grant_and_consent, training_env  # noqa: F401 - fixture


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
