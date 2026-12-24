"""Replay of captured training samples against other local models.

Step by step: a model gets exactly what the recorded model got at that point of
a session and its answer is kept next to the recorded one. Nothing is executed -
a tool call in an answer is only compared and validated. Live traffic comes
first: a step waits for a machine that has nothing else to do."""

from __future__ import annotations

import http.client
import json
import logging
import subprocess
import sys
import time
import urllib.error
from datetime import datetime, timezone

from flask import current_app

from . import llm_backends, llm_gateway, training
from .extensions import db
from .models import LlmUsage, TrainingReplay, TrainingReplayStep, TrainingSample, User

logger = logging.getLogger(__name__)

ACTIVE = ("queued", "running")
CLIENT = "training-replay"
# how long one worker run waits for a free machine before it leaves the rest to the next one
MAX_WAIT_SECONDS = 600
POLL_SECONDS = 5


class ReplayError(Exception):
    """A request for a replay that cannot be met; `code` is stable for the API."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


# --- creating ------------------------------------------------------------------------------


def _models(user, aliases, scope):
    offered = llm_gateway.all_models() if scope == "all" else llm_gateway.allowed_models(user)
    local = {model.alias: model for model in offered if (model.provider or "local") == "local"}
    chosen = list(dict.fromkeys(aliases or []))
    if not chosen:
        raise ReplayError("no_model", "choose at least one model")
    unknown = [alias for alias in chosen if alias not in local]
    if unknown:
        raise ReplayError("model_not_allowed", f"not a local model available for replay: {', '.join(unknown)}")
    return chosen


def create(user, session_ids, models, scope="own"):
    """Queue the samples of the sessions for each model. With scope "own" only
    the user's sessions can be named; "all" is for administrators."""
    if scope == "all" and not user.is_admin:
        raise ReplayError("forbidden", "only an administrator can replay other users' sessions")
    if scope == "own" and TrainingReplay.query.filter(
        TrainingReplay.created_by_id == user.id, TrainingReplay.status.in_(ACTIVE)
    ).count():
        raise ReplayError("busy", "another replay of yours has not finished yet")
    chosen = _models(user, models, scope)
    training.link_sessions()
    wanted = set(session_ids or [])
    query = TrainingSample.query.filter(TrainingSample.session_id.in_(wanted))
    if scope != "all":
        query = query.filter(TrainingSample.user_id == user.id)
    samples = query.order_by(TrainingSample.id).all()
    if not wanted or {sample.session_id for sample in samples} != wanted:
        raise ReplayError("session_not_found", "no such session")
    limit = int(current_app.config.get("TRAINING_REPLAY_MAX_STEPS") or 0)
    if len(samples) * len(chosen) > limit:
        raise ReplayError("too_many_steps", f"{len(samples) * len(chosen)} steps, at most {limit} allowed")

    replay = TrainingReplay(created_by_id=user.id, scope=scope, models_json=json.dumps(chosen))
    for sample in samples:
        replay.steps.append(_recorded_step(sample))
        for alias in chosen:
            replay.steps.append(TrainingReplayStep(sample=sample, model_alias=alias))
    db.session.add(replay)
    db.session.commit()
    training._audit(
        "admin_change" if scope == "all" else "credential_access", user,
        f"training replay {replay.id} queued: {len(samples)} sample(s), models {', '.join(chosen)}",
    )
    return replay


def _recorded_step(sample):
    """The answer of the original model, so that it is rated like the others."""
    response = json.loads(sample.response_json)
    usage = db.session.get(LlmUsage, sample.usage_id) if sample.usage_id else None
    _message, finish = _answer(response)
    step = TrainingReplayStep(
        sample=sample, model_alias=sample.model_alias, kind="recorded", status="ok",
        response_json=sample.response_json, finish_reason=finish,
    )
    if usage is not None:
        step.prompt_tokens, step.completion_tokens = usage.prompt_tokens, usage.completion_tokens
        step.prompt_ms, step.predicted_ms, step.duration_ms = usage.prompt_ms, usage.predicted_ms, usage.duration_ms
    return step


def cancel(replay):
    if replay.status in ACTIVE:
        replay.status, replay.finished_at = "cancelled", datetime.now(timezone.utc)
        db.session.commit()


# --- automatic checks ----------------------------------------------------------------------


def _answer(response):
    """(message, finish_reason) of the first choice; /completions has only text."""
    choices = response.get("choices") or [] if isinstance(response, dict) else []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = choice.get("message")
    if not isinstance(message, dict):
        message = {"content": choice.get("text")}
    return message, choice.get("finish_reason")


def _schemas(request):
    """Name -> parameter schema of the tools the request offered."""
    tools, functions = request.get("tools"), request.get("functions")
    offered = [t.get("function") for t in tools if isinstance(t, dict)] if isinstance(tools, list) else []
    offered += functions if isinstance(functions, list) else []
    return {f["name"]: f.get("parameters") for f in offered if isinstance(f, dict) and isinstance(f.get("name"), str)}


# A tool schema is client input too, and there is no telling in advance what makes
# validating against it expensive. It runs in a process of its own, which the
# kernel kills once it has used up its processor time or asks for too much memory.
VALIDATOR_CPU_SECONDS = 2
VALIDATOR_MEMORY = 512 * 1024 * 1024
# and what is handed over is limited before the worker builds it in its own memory
MAX_VALIDATED_CALLS = 32
MAX_VALIDATED_CHARS = 256_000
VALIDATOR = """
import json, resource, sys
resource.setrlimit(resource.RLIMIT_CPU, (int(sys.argv[1]), int(sys.argv[1])))
resource.setrlimit(resource.RLIMIT_AS, (int(sys.argv[2]), int(sys.argv[2])))
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
from jsonschema import Draft202012Validator
from referencing import Registry
verdicts = []
schemas, calls = json.load(sys.stdin)
for name, value in calls:
    schema = schemas[name]
    try:
        # an empty registry means no reference is ever fetched
        verdicts.append(not any(Draft202012Validator(schema, registry=Registry()).iter_errors(value)))
    except Exception:  # a broken schema says nothing about the answer
        verdicts.append(None)
print(json.dumps(verdicts))
"""


def _validate(schemas, calls):
    """For each (tool name, value) True, False, or None when it could not be told."""
    try:
        done = subprocess.run(
            [sys.executable, "-I", "-c", VALIDATOR, str(VALIDATOR_CPU_SECONDS), str(VALIDATOR_MEMORY)],
            input=json.dumps([schemas, calls]), capture_output=True, text=True, check=True,
            timeout=VALIDATOR_CPU_SECONDS * 5,
        )
        return json.loads(done.stdout)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return [None] * len(calls)


def _arguments_valid(calls, schemas):
    """None when there is nothing to judge it by, also when some call was too
    large to be judged and none of the others is wrong."""
    used, sizes, chosen, size = {}, {}, [], 0
    # the limits come before the work: calls past the cap are not even read
    left_out = len(calls) > MAX_VALIDATED_CALLS
    for name, arguments in calls[:MAX_VALIDATED_CALLS]:
        try:
            value = json.loads(arguments or "{}")
            schema = schemas.get(name)
            if not isinstance(schema, dict):
                continue
            # a schema is measured and handed over once, however many calls name it
            if name not in sizes:
                sizes[name] = len(json.dumps(schema))
            added = len(arguments or "") + (0 if name in used else sizes[name])
        except (ValueError, RecursionError):
            return False
        if size + added > MAX_VALIDATED_CHARS:
            left_out = True
            continue
        used[name], size = schema, size + added
        chosen.append((name, value))
    verdicts = _validate(used, chosen) if chosen else []
    if False in verdicts:
        return False
    return True if True in verdicts and not left_out else None


def checks(request, message, finish_reason, recorded=None):
    """What can be said about an answer without a judge. The *_match values
    compare with the recorded answer, which is not the same as being right."""
    calls, schemas = training._calls(message), _schemas(request)
    result = {
        "empty": not calls and not training._text(message.get("content")),
        "cut": finish_reason == "length",
        "tool_call": bool(calls),
        "tools_exist": all(name in schemas for name, _args in calls) if calls else None,
        "arguments_valid": _arguments_valid(calls, schemas) if calls else None,
    }
    if recorded is not None:
        expected = training._calls(recorded)
        result["decision_match"] = bool(expected) == bool(calls)
        names_match = sorted(str(c[0]) for c in expected) == sorted(str(c[0]) for c in calls)
        result["tools_match"] = names_match if expected or calls else None
        result["arguments_match"] = sorted(map(str, expected)) == sorted(map(str, calls)) if expected or calls else None
    return result


# --- running -------------------------------------------------------------------------------


def _payload(request, model):
    payload = {**request, "model": model.upstream_model, "stream": False}
    payload.pop("n", None)
    if payload.get("reasoning_effort") not in model.efforts():
        payload.pop("reasoning_effort", None)
    if not model.thinking_toggle:
        payload.pop("chat_template_kwargs", None)
    return payload


def _consents(sample):
    """Whether the owner of the sample still agrees to its use."""
    owner = db.session.get(User, sample.user_id)
    return owner is not None and training.active(owner)


def _skip_reason(step, model):
    sample = step.sample
    # the right to replay is checked at every step, not only when it was queued
    creator = db.session.get(User, step.replay.created_by_id)
    if creator is None or not creator.is_active:
        return "the account that asked for the replay is not active"
    if step.replay.scope == "all":
        if not creator.is_admin:
            return "the account that asked for the replay is no longer an administrator"
    elif sample.user_id != creator.id or (
        model is not None and model.alias not in {m.alias for m in llm_gateway.allowed_models(creator)}
    ):
        return "you may not use this model any more"
    if not _consents(sample):
        return "the user no longer consents to their data being used"
    if model is None:
        return "the model is not available any more"
    if sample.status != "ok":
        return f"the recorded sample is {sample.status}"
    usage = db.session.get(LlmUsage, sample.usage_id) if sample.usage_id else None
    if usage is not None and model.context_window and usage.prompt_tokens > model.context_window:
        return "the request does not fit the context of the model"
    return None


def _wait_for_idle(model, deadline, sleep):
    """True once a machine offering the model has no call in flight."""
    while True:
        offering = llm_backends.candidates(model)
        counts = llm_backends.inflight_counts()
        if not offering or any(not counts.get(target.id) for target in offering):
            return True
        if time.monotonic() >= deadline:
            return False
        db.session.rollback()  # the next look has to see fresh rows
        sleep(POLL_SECONDS)


def _finish_step(step_id, **values):
    db.session.expire_all()
    step = db.session.get(TrainingReplayStep, step_id)
    if step is None:  # the sample was deleted while the model was answering
        return
    if values.get("status") == "ok" and not _consents(step.sample):
        values = {"status": "skipped", "error": "the user withdrew the consent"}
    for key, value in values.items():
        setattr(step, key, value)
    db.session.commit()


def _call(model, request):
    """Ask `model`; returns (answer, backend name, milliseconds)."""
    up = llm_gateway.upstream_for(model)
    if up is None:
        raise llm_backends.NoBackend("no upstream is configured")
    path = "chat/completions" if "messages" in request else "completions"
    payload = _payload(request, model)
    started = time.monotonic()
    response, slot = llm_backends.open_upstream(
        model, up, lambda chosen: llm_gateway._upstream_request(chosen, path, payload, False), client=CLIENT,
    )
    try:
        with response:
            answer = json.loads(response.read())
    finally:
        slot.release()
    return answer, slot.backend, (time.monotonic() - started) * 1000


def _run_step(step, model):
    step_id, request = step.id, json.loads(step.sample.request_json)
    recorded, _finish = _answer(json.loads(step.sample.response_json))
    try:
        answer, backend, duration = _call(model, request)
        if not isinstance(answer, dict) or not answer.get("choices"):
            raise ValueError("the upstream sent no answer")
    except urllib.error.HTTPError as exc:
        body = exc.read(1024).decode("utf-8", "replace")
        _finish_step(step_id, status="error", error=f"HTTP {exc.code}: {body}"[:500])
        return
    except (llm_backends.NoBackend, OSError, ValueError, http.client.HTTPException) as exc:
        _finish_step(step_id, status="error", error=f"{exc.__class__.__name__}: {exc}"[:500])
        return
    usage = llm_gateway.parse_usage(answer) or {}
    llm_gateway.record_usage(
        model=model, usage=usage or None, client=CLIENT, billing_mode="replay", backend=backend, duration_ms=duration,
    )
    message, finish = _answer(answer)
    _finish_step(
        step_id, status="ok", error=None, finish_reason=str(finish)[:30] if finish else None,
        response_json=training._dump({"choices": answer["choices"]}),
        checks_json=json.dumps(checks(request, message, finish, recorded)),
        prompt_tokens=usage.get("prompt_tokens"), completion_tokens=usage.get("completion_tokens"),
        prompt_ms=usage.get("prompt_ms"), predicted_ms=usage.get("predicted_ms"), duration_ms=duration,
    )


def _next_step():
    """Steps of one model follow each other, so the machines swap models less."""
    return (
        TrainingReplayStep.query.join(TrainingReplay)
        .filter(TrainingReplay.status.in_(ACTIVE), TrainingReplayStep.status == "queued")
        .order_by(TrainingReplayStep.model_alias, TrainingReplayStep.replay_id, TrainingReplayStep.sample_id)
        .first()
    )


def _check_recorded():
    """Fill in the checks of the recorded answers of waiting replays."""
    waiting = TrainingReplayStep.query.join(TrainingReplay).filter(
        TrainingReplay.status.in_(ACTIVE), TrainingReplayStep.kind == "recorded",
        TrainingReplayStep.checks_json.is_(None),
    )
    for step_id in [step.id for step in waiting]:
        try:
            # marked first: a worker killed here must not take the same step for ever
            _finish_step(step_id, checks_json="{}")
            step = db.session.get(TrainingReplayStep, step_id)
            message, finish = _answer(json.loads(step.sample.response_json))
            result = checks(json.loads(step.sample.request_json), message, finish)
            _finish_step(step_id, checks_json=json.dumps(result))
        except Exception as exc:  # no message: it can quote the conversation
            logger.error("training replay: step %s not checked: %s", step_id, exc.__class__.__name__)
            db.session.rollback()


def _close_finished():
    pending = TrainingReplay.steps.any(TrainingReplayStep.status == "queued")
    for replay in TrainingReplay.query.filter(TrainingReplay.status.in_(ACTIVE), ~pending):
        replay.status, replay.finished_at = "done", datetime.now(timezone.utc)
    db.session.commit()


def _handle(step, max_wait, sleep):
    """Run or skip one step; False when no machine became free."""
    model = next(
        (m for m in llm_gateway.all_models()
         if m.alias == step.model_alias and (m.provider or "local") == "local"),
        None,
    )
    reason = _skip_reason(step, model)
    if not reason:
        step_id = step.id
        if not _wait_for_idle(model, time.monotonic() + max_wait, sleep):
            return False
        # deleted, cancelled, or a right or consent withdrawn while waiting
        db.session.expire_all()
        step = db.session.get(TrainingReplayStep, step_id)
        if step is None or step.replay.status not in ACTIVE:
            return True
        reason = _skip_reason(step, model)
    if reason:
        _finish_step(step.id, status="skipped", error=reason)
    else:
        _run_step(step, model)
    return True


def run_pending(max_wait=MAX_WAIT_SECONDS, sleep=time.sleep):
    """Work off the queued steps. Returns how many were handled. A step stays
    queued until its result is written, so an interrupted run loses nothing."""
    _check_recorded()
    handled = 0
    while True:
        db.session.expire_all()
        step = _next_step()
        if step is None:
            break
        if step.replay.status == "queued":
            step.replay.status, step.replay.started_at = "running", datetime.now(timezone.utc)
            db.session.commit()
        step_id = step.id
        try:
            if not _handle(step, max_wait, sleep):
                break
        except Exception as exc:  # one step must never block the queue of everybody
            # no message and no traceback: they can quote the conversation
            logger.error("training replay: step %s failed: %s", step_id, exc.__class__.__name__)
            db.session.rollback()
            _finish_step(step_id, status="error", error=f"internal error: {exc.__class__.__name__}")
        handled += 1
    _close_finished()
    return handled
