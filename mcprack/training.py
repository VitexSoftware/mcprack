"""Training mode ("pay with data"): a user an administrator has allowed to may
consent to their prompts and the model's answers being kept for training, and is
then not billed for them.

Both keys are needed (User.training_mode_allowed and the user's consent to the
current TRAINING_CONSENT_VERSION), and only calls to local models count:
nothing sent to OpenRouter is collected, and it is billed as usual."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

from flask import current_app

from . import audit
from .extensions import db
from .models import TrainingReplay, TrainingReplayStep, TrainingSample, User

logger = logging.getLogger(__name__)

# What of a request is worth training on. Everything else (the `user` field,
# client metadata, vendor extensions) is not kept.
REQUEST_FIELDS = (
    "messages", "prompt", "suffix", "tools", "tool_choice", "functions", "function_call", "response_format",
    "temperature", "top_p", "top_k", "min_p", "max_tokens", "max_completion_tokens", "stop", "seed", "n",
    "presence_penalty", "frequency_penalty", "reasoning_effort", "chat_template_kwargs",
)
BILLING_TRAINING = "training"
BILLING_PAID = "paid"
# how long after an answer a request quoting it still belongs to the same session
SESSION_WINDOW = timedelta(hours=24)


def enabled():
    return bool(current_app.config.get("TRAINING_MODE_ENABLED"))


def consent_version():
    return str(current_app.config.get("TRAINING_CONSENT_VERSION") or "1")[:20]


def allowed(user):
    """Whether the option is offered to this user at all."""
    return enabled() and bool(getattr(user, "training_mode_allowed", False))


def active(user):
    """Allowed by an administrator and consented to the current terms."""
    return (
        allowed(user)
        and user.training_consent_at is not None
        and user.training_consent_version == consent_version()
    )


def eligible(user, model=None, provider=None):
    """Whether this call is paid with data: `model` is the gateway's LlmModel,
    or `provider` the upstream of a web chat without the gateway."""
    if model is not None and not isinstance(model, str):
        provider = model.provider
    return active(user) and (provider or "local") == "local"


def status(user):
    return {
        "enabled": enabled(),
        "allowed": allowed(user),
        "active": active(user),
        "consent_version": consent_version(),
        "consented_version": user.training_consent_version,
        "consented_at": user.training_consent_at.isoformat() if user.training_consent_at else None,
        "samples": sample_count(user),
    }


def sample_count(user):
    return TrainingSample.query.filter_by(user_id=user.id).count()


# --- permission and consent ----------------------------------------------------------------


def _audit(action, actor, message):
    audit.log_audit_event(action, "success", user=actor, error_message=message)


def set_allowed(user, value, actor):
    """An administrator grants or takes away the option. Taking it away also
    forgets the consent, so granting it again never resumes collection
    silently. Returns True when something changed; the caller commits."""
    value = bool(value)
    if bool(user.training_mode_allowed) == value:
        return False
    user.training_mode_allowed = value
    if not value:
        user.training_consent_at = None
        user.training_consent_version = None
    _audit("admin_change", actor, f"training mode {'granted to' if value else 'revoked from'} '{user.username}'")
    return True


def consent(user):
    """The user agrees to the current terms. False when the option is not
    offered to them."""
    if not allowed(user):
        return False
    user.training_consent_at = datetime.now(timezone.utc)
    user.training_consent_version = consent_version()
    db.session.commit()
    _audit("credential_access", user, f"training consent given (terms version {consent_version()})")
    return True


def withdraw(user, delete=False):
    """Stop collecting; with `delete`, also remove what was collected. Returns
    the number of samples removed."""
    had = user.training_consent_at is not None
    user.training_consent_at = None
    user.training_consent_version = None
    db.session.commit()
    if had:
        _audit("credential_access", user, "training consent withdrawn")
    return delete_samples(user, actor=user) if delete else 0


def _delete(query):
    """Delete the samples of `query` and what was replayed from them. A bulk
    delete skips the ORM cascade, hence by hand. The caller commits."""
    steps = TrainingReplayStep.query.filter(
        TrainingReplayStep.sample_id.in_(query.with_entities(TrainingSample.id))
    )
    replay_ids = [row[0] for row in steps.with_entities(TrainingReplayStep.replay_id).distinct()]
    steps.delete(synchronize_session=False)
    if replay_ids:
        TrainingReplay.query.filter(TrainingReplay.id.in_(replay_ids), ~TrainingReplay.steps.any()).delete(
            synchronize_session=False
        )
    return query.delete(synchronize_session=False)


def delete_samples(user, actor):
    removed = _delete(TrainingSample.query.filter_by(user_id=user.id))
    db.session.commit()
    _audit(
        "credential_access" if actor is not None and actor.id == user.id else "admin_change",
        actor,
        f"{removed} training sample(s) of '{user.username}' deleted",
    )
    return removed


def purge_expired(dry_run=False):
    """Samples older than TRAINING_SAMPLE_RETENTION_DAYS (0 keeps them)."""
    days = int(current_app.config.get("TRAINING_SAMPLE_RETENTION_DAYS") or 0)
    if days <= 0:
        return 0
    query = TrainingSample.query.filter(TrainingSample.created_at < datetime.now(timezone.utc) - timedelta(days=days))
    if dry_run:
        return query.count()
    removed = _delete(query)
    db.session.commit()
    return removed


# --- collection ----------------------------------------------------------------------------


class StreamCollector:
    """Puts the answer back together from the chunks of an SSE stream."""

    def __init__(self, max_bytes):
        self.max_bytes = max_bytes
        self.size = 0
        self.truncated = False
        self.choices = {}

    def _take(self, text):
        if not isinstance(text, str):
            return ""
        room = self.max_bytes - self.size
        if len(text) > room:
            self.truncated = True
            text = text[: max(0, room)]
        self.size += len(text)
        return text

    def add(self, chunk):
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            entry = self.choices.setdefault(choice.get("index") or 0, {"message": {}, "tool_calls": {}})
            message = entry["message"]
            if choice.get("finish_reason"):
                entry["finish_reason"] = choice["finish_reason"]
            if isinstance(choice.get("text"), str):  # /completions
                entry["text"] = entry.get("text", "") + self._take(choice["text"])
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            if delta.get("role"):
                message["role"] = delta["role"]
            for field in ("content", "reasoning_content", "reasoning"):
                if isinstance(delta.get(field), str):
                    message[field] = message.get(field, "") + self._take(delta[field])
            for call in delta.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                target = entry["tool_calls"].setdefault(
                    call.get("index") or 0, {"type": "function", "function": {"name": "", "arguments": ""}}
                )
                if call.get("id"):
                    target["id"] = call["id"]
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                for field in ("name", "arguments"):
                    target["function"][field] += self._take(function.get(field))

    def response(self):
        choices = []
        for index, entry in sorted(self.choices.items()):
            choice = {"index": index, "finish_reason": entry.get("finish_reason")}
            if "text" in entry:
                choice["text"] = entry["text"]
            else:
                message = {"role": "assistant", **entry["message"]}
                if entry["tool_calls"]:
                    message["tool_calls"] = [call for _, call in sorted(entry["tool_calls"].items())]
                choice["message"] = message
            choices.append(choice)
        return {"choices": choices}


def collector():
    return StreamCollector(int(current_app.config.get("TRAINING_SAMPLE_MAX_BYTES") or 0))


def _dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _size(value):
    return len(_dump(value).encode("utf-8", "replace"))


def _shorten(value, limit):
    """`value` with inline files replaced and long strings cut to `limit`."""
    if isinstance(value, str):
        if value.startswith("data:"):
            return value.split(",", 1)[0][:100] + ",[file omitted]"
        return value if len(value) <= limit else value[:limit] + "[cut]"
    if isinstance(value, list):
        return [_shorten(item, limit) for item in value]
    if isinstance(value, dict):
        return {key: _shorten(item, limit) for key, item in value.items()}
    return value


def _fit(request, response, max_bytes):
    """Request and answer within `max_bytes` together, as (request, response,
    was_cut) - None when nothing sensible fits."""
    if _size(request) + _size(response) <= max_bytes:
        return request, response, False
    for limit in (64 * 1024, 8 * 1024, 1024):
        cut_request, cut_response = _shorten(request, limit), _shorten(response, limit)
        if _size(cut_request) + _size(cut_response) <= max_bytes:
            return cut_request, cut_response, True
    # a very long conversation: drop the oldest messages
    messages = list(cut_request.get("messages") or [])
    while len(messages) > 1:
        messages = messages[len(messages) // 2:]
        cut_request["messages"] = messages
        if _size(cut_request) + _size(cut_response) <= max_bytes:
            return cut_request, cut_response, True
    return None


# --- sessions ------------------------------------------------------------------------------


def _without_thinking(text):
    """`text` without <think>…</think> blocks, in one pass: a regular expression
    goes quadratic on many opening tags that are never closed."""
    parts, position = [], 0
    while True:
        start = text.find("<think>", position)
        end = text.find("</think>", start + 7) if start >= 0 else -1
        if end < 0:
            return " ".join(parts + [text[position:]])
        parts.append(text[position:start])
        position = end + 8


def _text(content):
    """The text of a message's content, without inline reasoning."""
    if isinstance(content, list):
        content = " ".join(
            part["text"] for part in content if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    if not isinstance(content, str):
        return ""
    return " ".join(_without_thinking(content).split())


def _calls(message):
    calls, offered = [], message.get("tool_calls")
    for call in offered if isinstance(offered, list) else []:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            continue
        arguments = function.get("arguments")
        try:
            arguments = json.dumps(json.loads(arguments), sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError, RecursionError):
            arguments = str(arguments or "").strip()
        calls.append([str(function.get("name") or ""), arguments])
    return calls


def _turn_hash(question, answer):
    """A fingerprint of one question and its answer, None for an empty answer."""
    text, calls = _text(answer.get("content")), _calls(answer)
    if not text and not calls:
        return None
    return hashlib.sha256(_dump([question, text, calls]).encode("utf-8", "replace")).hexdigest()


def _messages(request):
    messages = request.get("messages")
    return [m for m in messages if isinstance(m, dict)] if isinstance(messages, list) else []


def _last_question(messages):
    return next((_text(m.get("content")) for m in reversed(messages) if m.get("role") == "user"), "")


def answer_hash(request, response):
    """What a later request of the same session will quote."""
    choices = response.get("choices") or []
    message = choices[0].get("message") if choices and isinstance(choices[0], dict) else None
    messages = _messages(request)
    if not messages or not isinstance(message, dict):
        return None
    return _turn_hash(_last_question(messages), message)


def _find_session(user_id, source, request, before):
    """The session the request continues, going by the last answer it quotes.
    Only the latest turn is compared: clients shorten long histories."""
    messages = _messages(request)
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].get("role") != "assistant":
            continue
        quoted = _turn_hash(_last_question(messages[:index]), messages[index])
        if quoted is None:
            return None
        row = (
            TrainingSample.query.filter(
                TrainingSample.user_id == user_id,
                TrainingSample.source == source,
                TrainingSample.answer_hash == quoted,
                TrainingSample.session_id.isnot(None),
                TrainingSample.created_at >= before - SESSION_WINDOW,
                TrainingSample.created_at <= before,
            )
            .order_by(TrainingSample.id.desc())
            .first()
        )
        return row.session_id if row else None
    return None


def _fingerprint(user_id, source, request, response, before):
    """(session_id, answer_hash). The messages come from a client: whatever they
    hold, the sample is still kept - the call was not billed because of it."""
    try:
        session = _find_session(user_id, source, request, before)
        return session or uuid.uuid4().hex, answer_hash(request, response)
    except Exception as exc:  # pragma: no cover - logged, never propagated
        # no message and no traceback: they can quote the conversation
        logger.error("training: no session for a sample of user %s: %s", user_id, exc.__class__.__name__)
        return uuid.uuid4().hex, None


def link_sessions():
    """Put samples collected without a session into one. Returns how many."""
    ids = [
        row[0]
        for row in db.session.query(TrainingSample.id)
        .filter(TrainingSample.session_id.is_(None))
        .order_by(TrainingSample.id)
    ]
    for sample_id in ids:
        row = db.session.get(TrainingSample, sample_id)
        request, response = json.loads(row.request_json), json.loads(row.response_json)
        row.session_id, row.answer_hash = _fingerprint(
            row.user_id, row.source, request, response, row.created_at
        )
        db.session.commit()
    return len(ids)


def record_sample(*, user_id, usage_id, source, model_alias, request, response, status="ok"):
    """Keep one exchange. Never raises - collecting must not break the answer."""
    try:
        if not user_id or not isinstance(request, dict) or not isinstance(response, dict):
            return None
        # consent may have been withdrawn while the model was answering
        user = db.session.get(User, user_id)
        if user is None or not active(user):
            return None
        request = {key: request[key] for key in REQUEST_FIELDS if key in request}
        response = {"choices": response.get("choices") or []}
        if not response["choices"]:
            return None
        session_id, fingerprint = _fingerprint(user_id, source, request, response, datetime.now(timezone.utc))
        fitted = _fit(request, response, int(current_app.config.get("TRAINING_SAMPLE_MAX_BYTES") or 0))
        if fitted is None:
            logger.info("training: sample of user %s is too large, not kept", user_id)
            return None
        request, response, cut = fitted
        row = TrainingSample(
            user_id=user_id,
            usage_id=usage_id,
            source=source,
            model_alias=str(model_alias or "unknown")[:150],
            consent_version=user.training_consent_version,
            request_json=_dump(request),
            response_json=_dump(response),
            status="truncated" if cut else status,
            session_id=session_id,
            answer_hash=fingerprint,
        )
        db.session.add(row)
        db.session.commit()
        return row
    except Exception:  # pragma: no cover - logged, never propagated
        db.session.rollback()
        logger.exception("training: could not keep a sample")
        return None


# --- export --------------------------------------------------------------------------------


def export_samples(since=None, actor=None):
    """JSON lines of the collected samples, oldest first. Pseudonymous: no user
    name or id."""
    query = TrainingSample.query.order_by(TrainingSample.id)
    if since is not None:
        query = query.filter(TrainingSample.created_at >= since)
    _audit("admin_change", actor, f"training samples exported ({query.count()})")

    def lines():
        for row in query.yield_per(200):
            yield _dump({
                "id": row.id,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "source": row.source,
                "model": row.model_alias,
                "consent_version": row.consent_version,
                "status": row.status,
                "request": json.loads(row.request_json),
                "response": json.loads(row.response_json),
            }) + "\n"

    return lines()
