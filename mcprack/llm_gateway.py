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

import http.client
import json
import logging
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Blueprint, Response, current_app, g, has_app_context, jsonify, request, stream_with_context
from flask_login import current_user

from . import llm_backends, training
from .endpoint_policy import destination_errors, open_without_redirects
from .extensions import db
from .models import ApiToken, LlmBackend, LlmModel, LlmUsage, UserLlmModel

logger = logging.getLogger(__name__)

bp = Blueprint("llm_gateway", __name__, url_prefix="/llm/v1")

LLM_SCOPE = "llm:access"
CLIENT_HEADER = "X-MCPRack-Client"
PROVIDERS = ("local", "openrouter")
# Body fields forwarded to OpenRouter (allowlist: its own extras choose other
# models/providers or paid plugins and would bypass grants and prices).
OPENROUTER_ALLOWED_FIELDS = frozenset((
    "model", "messages", "prompt", "input", "temperature", "top_p", "top_k", "max_tokens",
    "max_completion_tokens", "stop", "tools", "tool_choice", "parallel_tool_calls",
    "response_format", "stream", "stream_options", "seed", "frequency_penalty",
    "presence_penalty", "repetition_penalty", "logit_bias", "logprobs", "top_logprobs",
    "n", "min_p", "top_a", "reasoning", "reasoning_effort", "user", "usage", "encoding_format",
    "dimensions", "suffix", "echo",
))
# Upstream endpoints the gateway passes through (path under /v1).
PASSTHROUGH = ("chat/completions", "completions", "embeddings")


# --- configuration -----------------------------------------------------------------------


def _read_key(key, key_file, label):
    key = (key or "").strip()
    key_file = (key_file or "").strip()
    if not key and key_file:
        try:
            key = Path(key_file).read_text(encoding="utf-8").strip().splitlines()[0].strip()
        except (OSError, IndexError):
            logger.warning("llm gateway: cannot read %s %s", label, key_file)
    return key


def upstreams(cfg=None):
    """{provider: {name, base_url, api_key, timeout, headers}} of every
    configured upstream: "local" (LLM_UPSTREAM_BASE_URL and/or the backends in
    the database) and "openrouter" (LLM_OPENROUTER_API_KEY[_FILE]). Which
    local machine serves a call is decided by llm_backends.open_upstream."""
    cfg = cfg if cfg is not None else current_app.config
    result = {}
    base_url = (cfg.get("LLM_UPSTREAM_BASE_URL") or "").strip().rstrip("/")
    if base_url:
        result["local"] = {
            "name": "local",
            "base_url": base_url,
            "api_key": _read_key(cfg.get("LLM_UPSTREAM_API_KEY"), cfg.get("LLM_UPSTREAM_API_KEY_FILE"),
                                 "LLM_UPSTREAM_API_KEY_FILE"),
            "timeout": float(cfg.get("LLM_UPSTREAM_TIMEOUT") or 600),
            "headers": {},
        }
    elif has_app_context():
        targets = llm_backends.targets(cfg)
        if targets:
            result["local"] = targets[0].up()
    key = _read_key(cfg.get("LLM_OPENROUTER_API_KEY"), cfg.get("LLM_OPENROUTER_API_KEY_FILE"),
                    "LLM_OPENROUTER_API_KEY_FILE")
    if key:
        headers = {}
        app_url = (cfg.get("LLM_OPENROUTER_APP_URL") or cfg.get("PUBLIC_BASE_URL") or "").strip()
        if app_url:
            headers["HTTP-Referer"] = app_url
        title = (cfg.get("LLM_OPENROUTER_APP_TITLE") or "").strip()
        if title:
            headers["X-Title"] = title
        result["openrouter"] = {
            "name": "openrouter",
            "base_url": (cfg.get("LLM_OPENROUTER_BASE_URL") or "https://openrouter.ai/api/v1").strip().rstrip("/"),
            "api_key": key,
            "timeout": float(cfg.get("LLM_OPENROUTER_TIMEOUT") or 120),
            "headers": headers,
        }
    return result


def upstream(cfg=None):
    """A local LLM server's {base_url, api_key, timeout, ...}, or None when
    none is configured."""
    return upstreams(cfg).get("local")


def upstream_for(model, cfg=None):
    """The upstream serving `model`, or None when its provider is not configured."""
    return upstreams(cfg).get(getattr(model, "provider", None) or "local")


def enabled(cfg=None):
    """Is the gateway on: at least one upstream is configured."""
    return bool(upstreams(cfg))


def diagnose(cfg=None, timeout=10.0):
    """Read-only connectivity check of every local backend and of OpenRouter,
    for the admin Source LLM diagnostic page: `GET <base_url>/models` with a
    short timeout, reporting reachability, latency and the listed models.

    Never raises and never returns the API key - only whether one is set."""
    cfg = cfg if cfg is not None else current_app.config
    checks = []
    targets = llm_backends.targets(cfg) if has_app_context() else []
    counts = llm_backends.inflight_counts() if targets else {}
    for target in targets:
        check = _check_upstream(target.name, target.up(), timeout)
        check["inflight"] = counts.get(target.id, 0)
        checks.append(check)
    other = upstreams(cfg).get("openrouter")
    if other:
        checks.append(_check_upstream("openrouter", other, timeout))
    return checks


def _check_upstream(name, up, timeout=10.0):
    """One upstream's diagnose() entry."""
    check = {
        "name": name,
        "base_url": up["base_url"],
        "api_key_configured": bool(up["api_key"]),
        "timeout": up["timeout"],
        "headers": sorted(up.get("headers") or {}),
        "ok": False,
        "latency_ms": None,
        "models": [],
        "loaded": [],
        "error": None,
    }
    started = time.monotonic()
    refused = destination_errors(up["base_url"])
    if refused:
        check["error"] = refused[0]
        return check
    try:
        payload = _upstream_get({**up, "timeout": min(float(up["timeout"]), max(1.0, float(timeout)))}, "models")
    except urllib.error.HTTPError as exc:
        check["error"] = f"HTTP {exc.code} {exc.reason or exc.msg}"
    except json.JSONDecodeError as exc:
        check["error"] = str(exc)
    except (ValueError, http.client.InvalidURL):
        # The text of these quotes the rejected URL or header, secrets included.
        check["error"] = "invalid URL or API key format"
    except (OSError, http.client.HTTPException) as exc:
        check["error"] = str(exc) or exc.__class__.__name__
    else:
        entries = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            check["error"] = "the /models answer has no 'data' list"
        else:
            check["models"] = [
                entry["id"]
                for entry in entries
                if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"].strip()
            ]
            check["loaded"] = sorted(llm_backends.loaded_ids(entries))
            check["ok"] = True
    check["latency_ms"] = round((time.monotonic() - started) * 1000)
    return check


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
    models = query.order_by(LlmModel.sort, LlmModel.alias).all()
    if include_disabled:
        return models
    # a provider that is not configured offers nothing (its key was removed)
    configured = upstreams()
    return [model for model in models if (model.provider or "local") in configured]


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
    headers = {"Accept": "application/json", **up.get("headers", {})}
    if up["api_key"]:
        headers["Authorization"] = f"Bearer {up['api_key']}"
    req = urllib.request.Request(f"{up['base_url']}/{path}", headers=headers, method="GET")
    with open_without_redirects(req, min(up["timeout"], 30)) as response:
        return json.loads(response.read().decode("utf-8"))


def _openrouter_meta(entry, margin):
    """LlmModel column values from one OpenRouter `/models` entry: prices in USD
    per million tokens with `margin` added (0.3 = +30 %), context, vision,
    reasoning. Only what the entry states is returned (OpenRouter's routers
    list negative prices: skipped)."""
    meta = {}
    pricing = entry.get("pricing") if isinstance(entry.get("pricing"), dict) else {}
    for column, key in (("price_input", "prompt"), ("price_output", "completion"),
                        ("price_cache_read", "input_cache_read")):
        try:
            value = float(pricing.get(key))
        except (TypeError, ValueError):
            continue
        if value >= 0:
            meta[column] = round(value * 1_000_000 * (1 + margin), 6)
    context = entry.get("context_length")
    if isinstance(context, int) and context > 0:
        meta["context_window"] = context
    top = entry.get("top_provider") if isinstance(entry.get("top_provider"), dict) else {}
    out = top.get("max_completion_tokens")
    if isinstance(out, int) and out > 0:
        meta["max_output_tokens"] = out
    arch = entry.get("architecture") if isinstance(entry.get("architecture"), dict) else {}
    meta["supports_vision"] = "image" in (arch.get("input_modalities") or [])
    if "reasoning" in (entry.get("supported_parameters") or []):
        meta["reasoning_efforts"] = "low,medium,high"
        meta["thinking_toggle"] = True
    name = entry.get("name")
    if isinstance(name, str) and name.strip():
        meta["display_name"] = name.strip()[:255]
    return meta


def _listed_models(label, up):
    """{id: /models entry} of one upstream, in its order. Raises RuntimeError."""
    refused = destination_errors(up["base_url"])
    if refused:
        raise RuntimeError(f"cannot read {up['base_url']}/models: {refused[0]}")
    try:
        payload = _upstream_get(up, "models")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise RuntimeError(f"cannot read {up['base_url']}/models: {exc}") from exc
    entries = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        raise RuntimeError(f"the {label} upstream /models answer has no 'data' list")
    listed = {}
    for entry in entries:
        value = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(value, str) and value.strip():
            listed.setdefault(value.strip(), entry)
    if not listed:
        # An empty list is far more likely a restarting router than "all models
        # removed"; do not hide everything because of it.
        raise RuntimeError(f"the {label} upstream lists no models; keeping the current state")
    return listed


def _list_local(cfg, only, now):
    """Ask every enabled local backend (or `only` the named one) for its models,
    store what each offers and return ({id: entry} offered by any of them, errors
    by backend, whether nothing can be called gone). A backend that fails keeps
    the inventory it had. Raises RuntimeError when none answered."""
    llm_backends.ensure_env_row(cfg)
    listed, errors, answered = {}, {}, 0
    targets = llm_backends.targets(cfg)
    if only is not None and only not in {t.name for t in targets}:
        raise RuntimeError(f"no enabled LLM backend '{only}'")
    for target in targets:
        if only is not None and target.name != only:
            continue
        row = db.session.get(LlmBackend, target.id)
        try:
            part = _listed_models(target.name, target.up())
        except RuntimeError as exc:
            errors[target.name] = str(exc)
            row.last_error = str(exc)[:500]
            continue
        answered += 1
        for model_id, entry in part.items():
            # a request must work on any backend: one without vision wins
            if model_id not in listed or llm_backends.served_vision(entry) is False:
                listed[model_id] = entry
        llm_backends.store_inventory(row, part.values(), now)
        row.last_sync_at, row.last_error = now, None
    if not answered:
        db.session.commit()  # keep last_error; no model was touched
        raise RuntimeError("; ".join(errors.values()) or "no enabled LLM backend")
    db.session.flush()
    unknown = False
    for target in llm_backends.targets(cfg):
        for model_id in target.models:
            listed.setdefault(model_id, {"id": model_id})
        unknown = unknown or (target.from_env and not target.models)
    return listed, errors, unknown


def _follow_vision(model, served):
    """Tick or untick vision when what llama.cpp serves changes, not on every
    sync: an administrator's choice stays until then."""
    if served is None or served == model.vision_detected:
        return
    model.supports_vision = model.vision_detected = served


def _reconcile(provider, listed, cfg, now, keep_missing=False):
    """Reconcile the models of one provider with what it lists (see
    sync_upstream_models). Does not commit."""
    margin = float(cfg.get("LLM_OPENROUTER_MARGIN") or 0) if provider == "openrouter" else 0.0

    by_upstream = {}
    for row in LlmModel.query.filter_by(provider=provider).all():
        by_upstream.setdefault(row.upstream_model, []).append(row)
    taken = {row.alias for row in LlmModel.query.all()}
    result = {"created": [], "missing": [], "restored": [], "repriced": [], "total": len(listed)}
    # the smallest of what the local backends serve: a request must fit any of them
    served = {}
    if provider == "local":
        for target in llm_backends.targets(cfg):
            for model_id, context in target.models.items():
                if context:
                    served[model_id] = min(context, served.get(model_id, context))
    for model_id, entry in listed.items():
        meta = _openrouter_meta(entry, margin) if provider == "openrouter" else {}
        rows = by_upstream.get(model_id)
        if rows:
            for row in rows:
                if not row.available:
                    result["restored"].append(row.alias)
                row.available = True
                row.upstream_seen_at = now
                if not row.context_window and model_id in served:
                    row.context_window = served[model_id]
                if provider == "local":
                    _follow_vision(row, llm_backends.served_vision(entry))
                if row.price_auto and any(
                    getattr(row, key) != meta[key] for key in ("price_input", "price_output", "price_cache_read")
                    if key in meta
                ):
                    for key in ("price_input", "price_output", "price_cache_read"):
                        if key in meta:
                            setattr(row, key, meta[key])
                    result["repriced"].append(row.alias)
            continue
        alias = model_id
        if alias in taken:  # an alias already points elsewhere
            alias = f"{model_id}-{provider}" if provider != "local" else f"{model_id}-upstream"
        taken.add(alias)
        columns = {"display_name": model_id, **meta}
        if model_id in served:
            columns["context_window"] = served[model_id]
        if provider == "local" and llm_backends.served_vision(entry):
            columns["supports_vision"] = columns["vision_detected"] = True
        if provider == "openrouter":
            columns["price_auto"] = "price_input" in meta and "price_output" in meta
        db.session.add(LlmModel(alias=alias, upstream_model=model_id, provider=provider, enabled=False,
                                available=True, upstream_seen_at=now, **columns))
        result["created"].append(alias)
    for upstream_id, rows in by_upstream.items():
        if upstream_id in listed or keep_missing:
            continue
        for row in rows:
            if row.available:
                row.available = False
                result["missing"].append(row.alias)
    return result


def sync_upstream_models(cfg=None, provider=None, backend=None):
    """Reconcile the models table with what the upstream(s) list on `GET /models`
    (`provider` = one of PROVIDERS, default every configured one; `backend` =
    ask only this local backend).

    * ids an upstream offers that we do not know are created **disabled**
      (alias = upstream id) so nothing is exposed before an admin prices them;
      OpenRouter models arrive with its prices + LLM_OPENROUTER_MARGIN, context,
      vision and reasoning, and `price_auto` set;
    * a local model without a context window gets the one the backends serve
      (see llm_backends.served_context); one already set is never changed;
    * a local model gets vision ticked or unticked when the backends start or
      stop accepting images for it;
    * known models keep everything an admin set; they only get
      `upstream_seen_at` refreshed and `available` set again - except
      `price_auto` models, whose prices follow the provider's list;
    * models no upstream of their provider lists any more get `available =
      False` (hidden, not deleted: the usage ledger refers to them) - per
      provider, so an OpenRouter outage never hides the local models, and a
      local backend that does not answer keeps what it offered last time.

    Returns {"created", "missing", "restored", "repriced", "total"} (lists of
    aliases, summed over providers) plus "providers" ({name: the same}) and
    "errors" ({backend or provider: message}) of what failed. Raises
    RuntimeError when the gateway is off or everything asked failed; no model
    is changed for a failed upstream."""
    cfg = cfg if cfg is not None else current_app.config
    if backend is not None:
        provider = "local"
    configured = upstreams(cfg)
    if not configured:
        raise RuntimeError("the LLM gateway has no upstream configured")
    if provider is not None:
        if provider not in PROVIDERS:
            raise RuntimeError(f"unknown provider '{provider}' (one of: {', '.join(PROVIDERS)})")
        if provider not in configured:
            raise RuntimeError(f"the '{provider}' upstream is not configured")
    now = datetime.now(timezone.utc)
    result = {"created": [], "missing": [], "restored": [], "repriced": [], "total": 0, "providers": {}, "errors": {}}
    for name, up in configured.items():
        if provider is not None and name != provider:
            continue
        keep_missing = False
        try:
            if name == "local":
                listed, errors, keep_missing = _list_local(cfg, backend, now)
                result["errors"].update(errors)
            else:
                listed = _listed_models(name, up)
        except RuntimeError as exc:
            result["errors"][name] = str(exc)
            continue
        part = _reconcile(name, listed, cfg, now, keep_missing)
        result["providers"][name] = part
        for key in ("created", "missing", "restored", "repriced"):
            result[key].extend(part[key])
        result["total"] += part["total"]
    if not result["providers"]:
        raise RuntimeError("; ".join(result["errors"].values()))
    db.session.commit()
    return result


def chat_engine(cfg, user, alias=None):
    """The web chat's LLM when the gateway is on: the upstream address and key
    (the chat runs server-side, it does not need a client key), the model the
    user picked (`alias`, see find_model) or his default model, by its upstream
    id, and the LlmModel for the ledger. None when the gateway is off or does
    not offer this user that model."""
    if not enabled(cfg):
        return None
    model = find_model(user, alias) if (alias or "").strip() else default_model(user)
    if model is None:
        return None
    return engine_for(upstream_for(model, cfg), model)


def engine_for(up, model):
    """chat_engine() for one LlmModel; `up` is its upstream (upstream_for)."""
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
        "headers": dict(up.get("headers") or {}),
        "upstream_provider": model.provider or "local",
        "supports_vision": bool(model.supports_vision),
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
        # what OpenRouter charged (request field usage.include), USD
        "upstream_cost_usd": _float(usage.get("cost")),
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
                 status="ok", endpoint="chat/completions", duration_ms=None, billing_mode="paid", backend=None):
    """Write one ledger row. With billing_mode "training" (the user pays with
    their data, training.py) the price goes to list_cost_usd and nothing is
    billed. `model` is an LlmModel or an alias string (the web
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
        cost = compute_cost(prices, usage)
        upstream_cost = usage.get("upstream_cost_usd")
        if isinstance(model, LlmModel) and (model.provider or "local") == "openrouter" and upstream_cost:
            # never bill below what OpenRouter charged us plus the margin (fees the
            # per-token prices cannot express: images, web search, cache writes)
            margin = float(current_app.config.get("LLM_OPENROUTER_MARGIN") or 0)
            cost = max(cost, upstream_cost * (1 + margin))
        list_cost = None
        if billing_mode in ("training", "replay"):  # nobody pays for these
            list_cost, cost = cost, 0.0
        row = LlmUsage(
            billing_mode=billing_mode,
            list_cost_usd=list_cost,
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
            upstream_cost_usd=usage.get("upstream_cost_usd"),
            backend=backend,
            provider=(model.provider or "local") if isinstance(model, LlmModel) else None,
            duration_ms=duration_ms,
            cost_usd=cost,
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
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream" if stream else "application/json",
               **up.get("headers", {})}
    if up["api_key"]:
        headers["Authorization"] = f"Bearer {up['api_key']}"
    req = urllib.request.Request(
        f"{up['base_url']}/{path}", data=json.dumps(payload).encode(), headers=headers, method="POST"
    )
    return open_without_redirects(req, up["timeout"])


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
    if not enabled():
        return _error(503, "the LLM gateway has no upstream configured", "server_error")
    if (request.content_length or 0) > int(current_app.config.get("LLM_GATEWAY_MAX_REQUEST_BYTES") or 0):
        return _error(413, "request too large")
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _error(400, "body is not a JSON object")
    model = find_model(current_user, payload.get("model")) if payload.get("model") else default_model(current_user)
    if model is None:
        return _error(404, f"model '{payload.get('model')}' not available for this user", code="model_not_found")
    up = upstream_for(model)
    if up is None:
        return _error(503, f"the '{model.provider}' upstream is not configured", "server_error")
    # "pay with data": keep what the user sent, before it is rewritten for the
    # upstream. Embeddings have no answer to learn from and are billed.
    sent = dict(payload) if path != "embeddings" and training.eligible(current_user, model) else None
    payload["model"] = model.upstream_model
    if up["name"] == "openrouter":
        # OpenRouter-only body fields that choose other models, providers or paid
        # plugins would bypass the user's model grants and our prices
        for field in [k for k in payload if k not in OPENROUTER_ALLOWED_FIELDS]:
            del payload[field]
    if up["name"] == "openrouter" and path != "embeddings":
        # ask OpenRouter to report the cost of the call in `usage.cost`
        options = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        payload["usage"] = {**options, "include": True}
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
        "billing_mode": "training" if sent is not None else "paid",
    }
    started = time.monotonic()
    try:
        response, slot = llm_backends.open_upstream(
            model, up, lambda chosen: _upstream_request(chosen, path, payload, stream),
            user_id=ledger["user_id"], client=ledger["client"],
        )
    except urllib.error.HTTPError as exc:
        body = exc.read(64 * 1024)
        record_usage(**ledger, usage=None, status="error", duration_ms=(time.monotonic() - started) * 1000,
                     backend=getattr(exc, "llm_backend", None))
        return Response(body, status=exc.code, content_type=exc.headers.get("Content-Type", "application/json"))
    except llm_backends.NoBackend as exc:
        logger.warning("llm gateway: %s", exc)
        return _error(503, str(exc), "server_error")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        logger.warning("llm gateway: upstream unreachable: %s", exc)
        record_usage(**ledger, usage=None, status="error", duration_ms=(time.monotonic() - started) * 1000,
                     backend=getattr(exc, "llm_backend", None))
        return _error(502, "the LLM server is not reachable or did not answer in time", "server_error")
    ledger["backend"] = slot.backend

    if not stream:
        try:
            with response:
                raw = response.read()
        except (OSError, http.client.HTTPException) as exc:
            logger.warning("llm gateway: answer broken: %s", exc)
            record_usage(**ledger, usage=None, status="error", duration_ms=(time.monotonic() - started) * 1000)
            return _error(502, "the LLM server is not reachable or did not answer in time", "server_error")
        finally:
            slot.release()
        try:
            answer = json.loads(raw)
        except ValueError:
            answer = None
        row = record_usage(**ledger, usage=parse_usage(answer), duration_ms=(time.monotonic() - started) * 1000)
        if sent is not None:
            training.record_sample(user_id=ledger["user_id"], usage_id=row.id if row else None, source="gateway",
                                   model_alias=model.alias, request=sent, response=answer)
        if isinstance(answer, dict) and answer.get("model") == model.upstream_model:
            answer["model"] = model.alias
            raw = json.dumps(answer).encode()
        return Response(raw, status=response.status, content_type="application/json")

    relay = Response(
        stream_with_context(_relay_stream(response, model, ledger, started, sent, slot)),
        status=response.status,
        content_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
    relay.call_on_close(slot.release)  # a stream closed before its first line
    return relay


def _relay_stream(response, model, ledger, started, sent=None, slot=None):
    """Pass the SSE stream through line by line, remembering the usage the
    last chunk carries. A client that goes away mid-answer still gets billed
    for what the server reported so far (status `aborted`). `sent` is the
    request to keep with its answer in training mode."""
    collected = training.collector() if sent is not None else None
    usage = None
    status = "aborted"
    try:
        with response:
            for line in response:
                if slot is not None:
                    slot.touch()
                if line.startswith(b"data: {"):
                    try:
                        chunk = json.loads(line[6:])
                    except ValueError:
                        chunk = None
                    if isinstance(chunk, dict):
                        if collected is not None:
                            collected.add(chunk)
                        if "usage" in chunk or "timings" in chunk:
                            usage = parse_usage(chunk) or usage
                        if chunk.get("model") == model.upstream_model:
                            chunk["model"] = model.alias
                            line = b"data: " + json.dumps(chunk, separators=(",", ":")).encode() + b"\n"
                elif line.strip() == b"data: [DONE]":
                    status = "ok"
                yield line
        status = "ok" if usage is not None else status
    except (OSError, ValueError, http.client.HTTPException) as exc:
        logger.warning("llm gateway: stream broken: %s", exc)
        status = "error"
    finally:
        if slot is not None:
            slot.release()
        row = record_usage(**ledger, usage=usage, status=status, duration_ms=(time.monotonic() - started) * 1000)
        if collected is not None:
            sample_status = "truncated" if collected.truncated else "ok" if status == "ok" else "aborted"
            training.record_sample(user_id=ledger["user_id"], usage_id=row.id if row else None, source="gateway",
                                   model_alias=model.alias, request=sent, response=collected.response(),
                                   status=sample_status)
