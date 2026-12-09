"""LLM gateway: an OpenAI-compatible `/llm/v1` in front of the LLM server.

Every client (Cline, policy-agent, MultiFlexi, the web chat) talks to the LLM
through mcprack instead of directly to llama-server, so that

* a user picks a model from the ones mcprack offers him (`llm_models`,
  narrowed per user by `user_llm_models`) - the model id the client sends is
  an alias, rewritten to the id the upstream knows (llama-server router mode
  loads the model on demand);
* every call lands in the ledger `llm_usage` with its tokens, the time the
  server spent on it and its price - the basis for billing.

Authentication is a personal API token (Bearer) carrying the `llm:access`
scope (or an unrestricted one); `POST /api/v1/me/llm-key` mints one.
Prices are USD per million tokens, the unit Cline shows.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Blueprint, Response, current_app, g, jsonify, request, stream_with_context
from flask_login import current_user

from .extensions import db
from .models import ApiToken, LlmModel, LlmUsage, UserLlmModel

logger = logging.getLogger(__name__)

bp = Blueprint("llm_gateway", __name__, url_prefix="/llm/v1")

LLM_SCOPE = "llm:access"
CLIENT_HEADER = "X-MCPRack-Client"
# Upstream endpoints the gateway passes through (path under /v1).
PASSTHROUGH = ("chat/completions", "completions", "embeddings")


# --- configuration -----------------------------------------------------------------------


def upstream(cfg=None):
    """{base_url, api_key, timeout} of the LLM server, or None when the gateway
    is off (LLM_UPSTREAM_BASE_URL empty)."""
    cfg = cfg if cfg is not None else current_app.config
    base_url = (cfg.get("LLM_UPSTREAM_BASE_URL") or "").strip().rstrip("/")
    if not base_url:
        return None
    key = (cfg.get("LLM_UPSTREAM_API_KEY") or "").strip()
    key_file = (cfg.get("LLM_UPSTREAM_API_KEY_FILE") or "").strip()
    if not key and key_file:
        try:
            key = Path(key_file).read_text(encoding="utf-8").strip().splitlines()[0].strip()
        except (OSError, IndexError):
            logger.warning("llm gateway: cannot read LLM_UPSTREAM_API_KEY_FILE %s", key_file)
    return {"base_url": base_url, "api_key": key, "timeout": float(cfg.get("LLM_UPSTREAM_TIMEOUT") or 600)}


def enabled(cfg=None):
    return upstream(cfg) is not None


def llm_key_name(client, host=None):
    """Name of the personal gateway key of one client installation:
    `llm:<client>@<host>`. One name = one live key (a new one revokes the old)."""
    client = re.sub(r"[^A-Za-z0-9_.@-]", "_", str(client or "client"))[:40]
    host = re.sub(r"[^A-Za-z0-9_.-]", "_", str(host or ""))[:60]
    return f"llm:{client}@{host}" if host else f"llm:{client}"


def mint_llm_key(user, client, host=None, creator=None):
    """Mint a personal key for the gateway (scope `llm:access` only) for one
    client installation and revoke the previous key of the same name. The key
    never outlives `creator` (the API token that asked for it, if any).
    Returns (raw key, ApiToken); the raw key exists only here."""
    name = llm_key_name(client, host)
    now = datetime.now(timezone.utc)
    default_days = int(current_app.config.get("API_TOKEN_DEFAULT_EXPIRY_DAYS", 90))
    expires_at = now + timedelta(days=default_days) if default_days > 0 else None
    creator_expires_at = getattr(creator, "expires_at_utc", None)
    if creator_expires_at is not None and (expires_at is None or expires_at > creator_expires_at):
        expires_at = creator_expires_at
    for old in ApiToken.query.filter_by(user_id=user.id, name=name, revoked_at=None).all():
        old.revoked_at = now
    raw, token = ApiToken.generate(name, user.id, expires_at=expires_at, scopes=[LLM_SCOPE])
    db.session.add(token)
    db.session.commit()
    from . import audit

    audit.log_audit_event("credential_access", "success", user=user, error_message=f"LLM key '{name}' created")
    return raw, token


def public_base_url(cfg=None):
    """Where clients reach the gateway: PUBLIC_BASE_URL + /llm/v1, or the
    current request's root."""
    cfg = cfg if cfg is not None else current_app.config
    base = (cfg.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if not base:
        try:
            base = request.url_root.rstrip("/")
        except RuntimeError:
            base = ""
    return f"{base}/llm/v1"


# --- models --------------------------------------------------------------------------------


def all_models(include_disabled=False):
    query = LlmModel.query
    if not include_disabled:
        query = query.filter_by(enabled=True, available=True)
    return query.order_by(LlmModel.sort, LlmModel.alias).all()


def allowed_models(user):
    """Enabled models `user` may use: those granted in user_llm_models, or
    every enabled model when the user has no row there."""
    models = all_models()
    if user is None:
        return models
    granted = {row.model_id for row in UserLlmModel.query.filter_by(user_id=user.id).all()}
    if not granted:
        return models
    return [model for model in models if model.id in granted]


def default_model(user):
    models = allowed_models(user)
    for model in models:
        if model.is_default:
            return model
    return models[0] if models else None


def find_model(user, model_id):
    """The allowed model a client asked for: by alias, or by the upstream id
    (clients configured before the gateway existed send that)."""
    model_id = (model_id or "").strip()
    models = allowed_models(user)
    for model in models:
        if model.alias == model_id:
            return model
    for model in models:
        if model.upstream_model == model_id:
            return model
    return None


def model_view(model, owned_by="mcprack"):
    """OpenAI `/models` entry plus what clients need to show cost and to
    budget the context (Cline's models.json)."""
    return {
        "id": model.alias,
        "object": "model",
        "created": 0,
        "owned_by": owned_by,
        "name": model.display_name or model.alias,
        "context_window": model.context_window,
        "max_input_tokens": model.max_input_tokens,
        "max_output_tokens": model.max_output_tokens,
        "supports_vision": bool(model.supports_vision),
        "reasoning_efforts": model.efforts(),
        "thinking_toggle": bool(model.thinking_toggle),
        "default": bool(model.is_default),
        "pricing": model.pricing(),
    }


def seed_from_recommended(cfg):
    """Create the RECOMMENDED_LLM_* model when no model exists yet, so an
    upgraded installation offers what it advertised before. Returns the new
    LlmModel or None."""
    if LlmModel.query.count():
        return None
    model = (cfg.get("RECOMMENDED_LLM_MODEL") or "").strip()
    if not model:
        return None

    def number(key):
        value = str(cfg.get(key) or "").strip()
        return int(value) if value.isdigit() and int(value) > 0 else None

    row = LlmModel(
        alias=model,
        upstream_model=model,
        display_name=model,
        context_window=number("RECOMMENDED_LLM_CONTEXT_WINDOW"),
        max_input_tokens=number("RECOMMENDED_LLM_MAX_INPUT_TOKENS"),
        max_output_tokens=number("RECOMMENDED_LLM_MAX_OUTPUT_TOKENS"),
        price_input=float(cfg.get("CHAT_PRICE_INPUT_PER_MTOK") or 0),
        price_output=float(cfg.get("CHAT_PRICE_OUTPUT_PER_MTOK") or 0),
        is_default=True,
    )
    db.session.add(row)
    db.session.commit()
    return row


def _upstream_get(up, path):
    headers = {"Accept": "application/json"}
    if up["api_key"]:
        headers["Authorization"] = f"Bearer {up['api_key']}"
    req = urllib.request.Request(f"{up['base_url']}/{path}", headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=min(up["timeout"], 30)) as response:
        return json.loads(response.read().decode("utf-8"))


def sync_upstream_models(cfg=None):
    """Reconcile the models table with what the upstream lists on `GET /models`.

    * ids the upstream offers that we do not know are created **disabled**
      (alias = upstream id) so nothing is exposed before an admin prices them;
    * known models keep everything an admin set; they only get
      `upstream_seen_at` refreshed and `available` set again;
    * models the upstream no longer lists get `available = False` (hidden, not
      deleted: the usage ledger refers to them).

    Returns {"created": [...], "missing": [...], "restored": [...], "total": n}.
    Raises RuntimeError when the upstream is off or unreachable; the database
    is left untouched then."""
    up = upstream(cfg)
    if up is None:
        raise RuntimeError("the LLM gateway has no upstream configured")
    try:
        payload = _upstream_get(up, "models")
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"cannot read {up['base_url']}/models: {exc}") from exc
    entries = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        raise RuntimeError("the upstream /models answer has no 'data' list")
    ids = []
    for entry in entries:
        value = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(value, str) and value.strip() and value.strip() not in ids:
            ids.append(value.strip())
    if not ids:
        # An empty list is far more likely a restarting router than "all models
        # removed"; do not hide everything because of it.
        raise RuntimeError("the upstream lists no models; keeping the current state")

    now = datetime.now(timezone.utc)
    by_upstream = {}
    for row in LlmModel.query.all():
        by_upstream.setdefault(row.upstream_model, []).append(row)
    taken = {row.alias for rows in by_upstream.values() for row in rows}
    result = {"created": [], "missing": [], "restored": [], "total": len(ids)}
    for model_id in ids:
        rows = by_upstream.get(model_id)
        if rows:
            for row in rows:
                if not row.available:
                    result["restored"].append(row.alias)
                row.available = True
                row.upstream_seen_at = now
            continue
        alias = model_id
        if alias in taken:  # an alias already points elsewhere
            alias = f"{model_id}-upstream"
        taken.add(alias)
        db.session.add(LlmModel(alias=alias, upstream_model=model_id, display_name=model_id,
                                enabled=False, available=True, upstream_seen_at=now))
        result["created"].append(alias)
    seen = set(ids)
    for upstream_id, rows in by_upstream.items():
        if upstream_id in seen:
            continue
        for row in rows:
            if row.available:
                row.available = False
                result["missing"].append(row.alias)
    db.session.commit()
    return result


def chat_engine(cfg, user, alias=None):
    """The web chat's LLM when the gateway is on: the upstream address and key
    (the chat runs server-side, it does not need a client key), the model the
    user picked (`alias`, see find_model) or his default model, by its upstream
    id, and the LlmModel for the ledger. None when the gateway is off or does
    not offer this user that model."""
    up = upstream(cfg)
    if up is None:
        return None
    model = find_model(user, alias) if (alias or "").strip() else default_model(user)
    if model is None:
        return None
    return engine_for(up, model)


def engine_for(up, model):
    """chat_engine() for one LlmModel."""
    from .config_formats import llm_token_budget

    max_input, max_output = llm_token_budget(model.context_window, model.max_input_tokens, model.max_output_tokens)
    return {
        "provider": "openai-compatible",
        "base_url": up["base_url"],
        "model": model.upstream_model,
        "alias": model.alias,
        "name": model.display_name or model.alias,
        "context_window": model.context_window,
        "max_input_tokens": max_input,
        "max_output_tokens": max_output,
        "api_key": up["api_key"] or "none",
        "reasoning_efforts": model.efforts(),
        "thinking_toggle": bool(model.thinking_toggle),
        "ledger_model": model,
    }


# --- usage and cost ------------------------------------------------------------------------


def _int(value):
    return value if isinstance(value, int) and value >= 0 else 0


def _float(value):
    return float(value) if isinstance(value, (int, float)) and value >= 0 else None


def parse_usage(answer):
    """Token counts and server timings from an OpenAI-style answer (or the
    last stream chunk). `prompt_tokens` includes the cached ones, as in
    OpenAI's API and llama-server's."""
    if not isinstance(answer, dict):
        return None
    usage = answer.get("usage") if isinstance(answer.get("usage"), dict) else {}
    timings = answer.get("timings") if isinstance(answer.get("timings"), dict) else {}
    if not usage and not timings:
        return None
    details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
    prompt = _int(usage.get("prompt_tokens"))
    completion = _int(usage.get("completion_tokens"))
    cached = _int(details.get("cached_tokens")) or _int(timings.get("cache_n"))
    if not prompt and timings:
        prompt = _int(timings.get("prompt_n")) + _int(timings.get("cache_n"))
    if not completion and timings:
        completion = _int(timings.get("predicted_n"))
    return {
        "prompt_tokens": prompt,
        "cached_tokens": min(cached, prompt),
        "completion_tokens": completion,
        "prompt_ms": _float(timings.get("prompt_ms")),
        "predicted_ms": _float(timings.get("predicted_ms")),
    }


def compute_cost(prices, usage):
    """USD for `usage` at `prices` (an LlmModel or a dict with price_input /
    price_output / price_cache_read, USD per million tokens). Cached prompt
    tokens are charged at the cache-read price."""
    def price(name):
        value = prices.get(name) if isinstance(prices, dict) else getattr(prices, name, 0)
        return float(value or 0)

    cached = usage.get("cached_tokens", 0)
    fresh = max(0, usage.get("prompt_tokens", 0) - cached)
    cost = (
        fresh * price("price_input")
        + cached * price("price_cache_read")
        + usage.get("completion_tokens", 0) * price("price_output")
    ) / 1_000_000
    return round(cost, 8)


def record_usage(*, model, usage, user_id=None, api_token_id=None, client=None,
                 status="ok", endpoint="chat/completions", duration_ms=None):
    """Write one ledger row. `model` is an LlmModel or an alias string (the web
    chat without the gateway has no LlmModel: priced from CHAT_PRICE_*).
    Never raises - billing must not break the answer."""
    usage = usage or {"prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0}
    try:
        if isinstance(model, LlmModel):
            alias = model.alias
            prices = {
                "price_input": model.price_input or 0.0,
                "price_output": model.price_output or 0.0,
                "price_cache_read": model.price_cache_read or 0.0,
            }
        else:
            alias = str(model or "unknown")
            cfg = current_app.config
            prices = {
                "price_input": float(cfg.get("CHAT_PRICE_INPUT_PER_MTOK") or 0),
                "price_output": float(cfg.get("CHAT_PRICE_OUTPUT_PER_MTOK") or 0),
                "price_cache_read": 0.0,
            }
        row = LlmUsage(
            user_id=user_id,
            api_token_id=api_token_id,
            client=(client or None) and str(client)[:150],
            model_alias=alias[:150],
            endpoint=endpoint,
            status=status,
            prompt_tokens=usage.get("prompt_tokens", 0),
            cached_tokens=usage.get("cached_tokens", 0),
            completion_tokens=usage.get("completion_tokens", 0),
            prompt_ms=usage.get("prompt_ms"),
            predicted_ms=usage.get("predicted_ms"),
            duration_ms=duration_ms,
            cost_usd=compute_cost(prices, usage),
            **prices,
        )
        db.session.add(row)
        db.session.commit()
        return row
    except Exception:  # pragma: no cover - logged, never propagated
        db.session.rollback()
        logger.exception("llm gateway: could not record usage")
        return None


# --- HTTP ----------------------------------------------------------------------------------


def _error(status, message, kind="invalid_request_error", code=None):
    return jsonify(error={"message": message, "type": kind, "code": code}), status


def _authorized():
    """(user, api token) of a bearer request allowed to use the gateway, or an
    error response. Browser sessions are not accepted: the gateway is for
    programs, and a cookie would need CSRF protection."""
    authenticated = current_user.is_authenticated  # runs the bearer loader, which sets g.api_token
    token = getattr(g, "api_token", None)
    if token is None or not authenticated:
        return None, _error(401, "invalid or missing API key (Authorization: Bearer)", "authentication_error")
    if not token.allows_any((LLM_SCOPE,)):
        return None, _error(403, f"this API key lacks the '{LLM_SCOPE}' scope", "permission_error")
    return token, None


def _client_label(token):
    header = (request.headers.get(CLIENT_HEADER) or "").strip()
    if header:
        return header[:150]
    return getattr(token, "name", None)


def _upstream_request(up, path, payload, stream):
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream" if stream else "application/json"}
    if up["api_key"]:
        headers["Authorization"] = f"Bearer {up['api_key']}"
    req = urllib.request.Request(
        f"{up['base_url']}/{path}", data=json.dumps(payload).encode(), headers=headers, method="POST"
    )
    return urllib.request.urlopen(req, timeout=up["timeout"])


@bp.route("/models", methods=["GET"])
def models():
    token, error = _authorized()
    if error:
        return error
    return jsonify(object="list", data=[model_view(model) for model in allowed_models(current_user)])


@bp.route("/models/<path:model_id>", methods=["GET"])
def model_detail(model_id):
    token, error = _authorized()
    if error:
        return error
    model = find_model(current_user, model_id)
    if model is None:
        return _error(404, f"model '{model_id}' not available for this user", code="model_not_found")
    return jsonify(model_view(model))


def _make_passthrough(path):
    def view():
        return _passthrough(path)

    view.__name__ = "passthrough_" + path.replace("/", "_")
    return view


for _path in PASSTHROUGH:
    bp.add_url_rule(f"/{_path}", view_func=_make_passthrough(_path), methods=["POST"])


def _passthrough(path):
    token, error = _authorized()
    if error:
        return error
    up = upstream()
    if up is None:
        return _error(503, "the LLM gateway has no upstream configured", "server_error")
    if (request.content_length or 0) > int(current_app.config.get("LLM_GATEWAY_MAX_REQUEST_BYTES") or 0):
        return _error(413, "request too large")
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _error(400, "body is not a JSON object")
    model = find_model(current_user, payload.get("model")) if payload.get("model") else default_model(current_user)
    if model is None:
        return _error(404, f"model '{payload.get('model')}' not available for this user", code="model_not_found")
    payload["model"] = model.upstream_model
    stream = bool(payload.get("stream"))
    if stream and path != "embeddings":
        options = payload.get("stream_options") if isinstance(payload.get("stream_options"), dict) else {}
        payload["stream_options"] = {**options, "include_usage": True}

    ledger = {
        "model": model,
        "user_id": current_user.id,
        "api_token_id": token.id if isinstance(token, ApiToken) else None,
        "client": _client_label(token),
        "endpoint": path,
    }
    started = time.monotonic()
    try:
        response = _upstream_request(up, path, payload, stream)
    except urllib.error.HTTPError as exc:
        body = exc.read(64 * 1024)
        record_usage(**ledger, usage=None, status="error", duration_ms=(time.monotonic() - started) * 1000)
        return Response(body, status=exc.code, content_type=exc.headers.get("Content-Type", "application/json"))
    except (OSError, ValueError) as exc:
        logger.warning("llm gateway: upstream unreachable: %s", exc)
        record_usage(**ledger, usage=None, status="error", duration_ms=(time.monotonic() - started) * 1000)
        return _error(502, "the LLM server is not reachable or did not answer in time", "server_error")

    if not stream:
        with response:
            raw = response.read()
        try:
            answer = json.loads(raw)
        except ValueError:
            answer = None
        record_usage(**ledger, usage=parse_usage(answer), duration_ms=(time.monotonic() - started) * 1000)
        if isinstance(answer, dict) and answer.get("model") == model.upstream_model:
            answer["model"] = model.alias
            raw = json.dumps(answer).encode()
        return Response(raw, status=response.status, content_type="application/json")

    return Response(
        stream_with_context(_relay_stream(response, model, ledger, started)),
        status=response.status,
        content_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _relay_stream(response, model, ledger, started):
    """Pass the SSE stream through line by line, remembering the usage the
    last chunk carries. A client that goes away mid-answer still gets billed
    for what the server reported so far (status `aborted`)."""
    usage = None
    status = "aborted"
    try:
        with response:
            for line in response:
                if line.startswith(b"data: {"):
                    try:
                        chunk = json.loads(line[6:])
                    except ValueError:
                        chunk = None
                    if isinstance(chunk, dict):
                        if "usage" in chunk or "timings" in chunk:
                            usage = parse_usage(chunk) or usage
                        if chunk.get("model") == model.upstream_model:
                            chunk["model"] = model.alias
                            line = b"data: " + json.dumps(chunk, separators=(",", ":")).encode() + b"\n"
                elif line.strip() == b"data: [DONE]":
                    status = "ok"
                yield line
        status = "ok" if usage is not None else status
    except (OSError, ValueError) as exc:
        logger.warning("llm gateway: stream broken: %s", exc)
        status = "error"
    finally:
        record_usage(**ledger, usage=usage, status=status, duration_ms=(time.monotonic() - started) * 1000)
