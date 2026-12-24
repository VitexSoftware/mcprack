"""Several llama.cpp machines behind the LLM gateway's "local" provider.

A model is offered once; `open_upstream()` picks the machine for each call:
one that has a free slot, served this conversation before (prompt cache) or has
the model loaded, and the least busy one otherwise. When a machine cannot be
reached the call goes to the next one. LLM_UPSTREAM_* stays the backend named
"local"; further ones live in `llm_backends`, managed by an administrator.
"""

from __future__ import annotations

import http.client
import logging
import re
import socket
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from flask import current_app
from sqlalchemy import delete, func, insert, select, update

from . import secret_store
from .endpoint_policy import destination_errors, url_errors
from .extensions import db
from .models import LlmBackend, LlmBackendModel, LlmInflight, LlmModel, LlmUsage

logger = logging.getLogger(__name__)

ENV_NAME = "local"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,59}$")

UNHEALTHY_SECONDS = 30
AFFINITY_SECONDS = 600
LOADED_CACHE_SECONDS = 15
PROBE_TIMEOUT = 2.0
CONNECT_TIMEOUT = 3.0
# how long an in-flight row outlives the call's timeout before it is ignored
EXPIRY_MARGIN = 60
TOUCH_SECONDS = 60
RETRY_STATUSES = (502, 503, 504)

# per process: {base_url: monotonic time until which it is avoided}
_unhealthy: dict[str, float] = {}
# per process: {base_url: (monotonic time of the probe, ids loaded there)}
_loaded: dict[str, tuple[float, frozenset]] = {}


class NoBackend(OSError):
    """No enabled backend offers the model."""


def reset_state():
    """Forget what this process remembers about the backends (tests)."""
    _unhealthy.clear()
    _loaded.clear()


@dataclass
class Target:
    """One backend ready to be called."""

    name: str
    base_url: str
    api_key: str
    timeout: float
    id: int | None = None
    max_parallel: int = 2
    priority: int = 0
    from_env: bool = False
    # {upstream model id: context length or None}
    models: dict = field(default_factory=dict)

    def up(self, timeout=None):
        """The upstream dict llm_gateway works with."""
        return {"name": ENV_NAME, "backend": self.name, "base_url": self.base_url, "api_key": self.api_key,
                "timeout": self.timeout if timeout is None else timeout, "headers": {}}


# --- the backends --------------------------------------------------------------------------


def _env_settings(cfg):
    from .llm_gateway import _read_key

    base_url = (cfg.get("LLM_UPSTREAM_BASE_URL") or "").strip().rstrip("/")
    if not base_url:
        return None
    return {
        "base_url": base_url,
        "api_key": _read_key(cfg.get("LLM_UPSTREAM_API_KEY"), cfg.get("LLM_UPSTREAM_API_KEY_FILE"),
                             "LLM_UPSTREAM_API_KEY_FILE"),
        "timeout": float(cfg.get("LLM_UPSTREAM_TIMEOUT") or 600),
    }


def api_key(row, cfg=None):
    """The key mcprack sends to the backend (never to be shown or logged)."""
    cfg = cfg if cfg is not None else current_app.config
    if row.from_env:
        env = _env_settings(cfg)
        return env["api_key"] if env else ""
    return secret_store._decrypt(row.api_key_encrypted).get("api_key", "")


def all_rows():
    return LlmBackend.query.order_by(LlmBackend.priority, LlmBackend.name).all()


def targets(cfg=None, include_disabled=False):
    """Every usable backend, by priority. LLM_UPSTREAM_* is one of them even
    before `llm sync` created its row."""
    cfg = cfg if cfg is not None else current_app.config
    env = _env_settings(cfg)
    result, seen_env = [], False
    for row in all_rows():
        if row.from_env:
            seen_env = True
            if env is None:
                continue
        if not row.enabled and not include_disabled:
            continue
        if row.from_env:
            base_url, key, timeout = env["base_url"], env["api_key"], row.timeout or env["timeout"]
        else:
            base_url = row.base_url
            try:
                key = api_key(row, cfg)
            except secret_store.SecretStoreError as exc:
                logger.error("llm gateway: backend '%s' left out: %s", row.name, exc)
                continue
            timeout = row.timeout or float(cfg.get("LLM_UPSTREAM_TIMEOUT") or 600)
        result.append(Target(
            name=row.name, base_url=base_url, api_key=key, timeout=float(timeout), id=row.id,
            max_parallel=max(1, row.max_parallel or 1), priority=row.priority or 0, from_env=row.from_env,
            models={m.upstream_model: m.context_length for m in row.models},
        ))
    if env is not None and not seen_env:
        result.append(Target(name=ENV_NAME, from_env=True, **env))
    return result


def ensure_env_row(cfg=None):
    """The row standing for LLM_UPSTREAM_*, created when missing; None when
    LLM_UPSTREAM_BASE_URL is empty. Does not commit."""
    cfg = cfg if cfg is not None else current_app.config
    env = _env_settings(cfg)
    if env is None:
        return None
    row = LlmBackend.query.filter_by(from_env=True).first()
    if row is None:
        row = LlmBackend(name=ENV_NAME, from_env=True, base_url="")
        db.session.add(row)
        db.session.flush()
    return row


# --- routing -------------------------------------------------------------------------------


def _offers(target, model):
    # LLM_UPSTREAM_* before its first sync serves everything, as it did alone
    return model.upstream_model in target.models or (target.from_env and not target.models)


def inflight_counts():
    now = datetime.now(timezone.utc)
    rows = (db.session.query(LlmInflight.backend_id, func.count(LlmInflight.id))
            .filter(LlmInflight.expires_at > now).group_by(LlmInflight.backend_id).all())
    return dict(rows)


def _last_backend(model, user_id, client):
    if user_id is None:
        return None
    since = datetime.now(timezone.utc) - timedelta(seconds=AFFINITY_SECONDS)
    query = LlmUsage.query.filter(
        LlmUsage.user_id == user_id, LlmUsage.model_alias == model.alias, LlmUsage.created_at >= since,
        LlmUsage.backend.isnot(None), LlmUsage.status == "ok",
    )
    query = query.filter(LlmUsage.client == (str(client)[:150] if client else None))
    row = query.order_by(LlmUsage.created_at.desc(), LlmUsage.id.desc()).first()
    return row.backend if row else None


def loaded_ids(entries):
    """Ids a llama-server router reports as loaded in its `/models` entries."""
    return frozenset(
        entry["id"] for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
        and isinstance(entry.get("status"), dict) and entry["status"].get("value") == "loaded"
    )


def _probe(target):
    from .llm_gateway import _upstream_get

    try:
        payload = _upstream_get(target.up(PROBE_TIMEOUT), "models")
        return loaded_ids(payload.get("data") or [])
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        return frozenset()


def _loaded_by_url(candidates_):
    now = time.monotonic()
    stale = [t for t in candidates_
             if now - _loaded.get(t.base_url, (-LOADED_CACHE_SECONDS, None))[0] >= LOADED_CACHE_SECONDS
             and not destination_errors(t.base_url)]
    if stale:
        with ThreadPoolExecutor(max_workers=len(stale)) as pool:
            for target, ids in zip(stale, pool.map(_probe, stale)):
                _loaded[target.base_url] = (now, ids)
    return {t.base_url: _loaded.get(t.base_url, (0, frozenset()))[1] for t in candidates_}


def candidates(model, user_id=None, client=None, cfg=None):
    """The backends to try for a call of `model`, the best first."""
    cfg = cfg if cfg is not None else current_app.config
    enabled = targets(cfg)
    offering = [t for t in enabled if _offers(t, model)]
    if not offering:
        # a model no sync ever listed (added by hand): LLM_UPSTREAM_* gets it
        offering = [t for t in enabled if t.from_env]
    if len(offering) < 2:
        return offering
    now = time.monotonic()
    counts = inflight_counts()
    loaded = _loaded_by_url(offering)
    previous = _last_backend(model, user_id, client)

    def load(target):
        return counts.get(target.id, 0) / target.max_parallel

    def fit(target):
        context = target.models.get(model.upstream_model)
        too_small = bool(context and model.context_window and context < model.context_window)
        return _unhealthy.get(target.base_url, 0) <= now and not too_small

    good = [t for t in offering if fit(t)]
    if all(load(t) >= 1 for t in good):
        good.sort(key=lambda t: (load(t), t.priority, t.name))
    else:
        good.sort(key=lambda t: (load(t) >= 1, t.name != previous,
                                 model.upstream_model not in loaded[t.base_url], load(t), t.priority, t.name))
    rest = sorted((t for t in offering if not fit(t)), key=lambda t: (load(t), t.priority, t.name))
    return good + rest


# --- calls ---------------------------------------------------------------------------------


class Slot:
    """One call in flight on a backend; `release()` when the answer is over."""

    def __init__(self, backend=None, backend_id=None, lifetime=0.0):
        self.backend = backend
        self._lifetime = lifetime + EXPIRY_MARGIN
        self._row = None
        self._touched = time.monotonic()
        if backend_id is not None:
            now = datetime.now(timezone.utc)
            # its own connection: the request's session must not be committed here
            with db.engine.begin() as connection:
                connection.execute(delete(LlmInflight).where(LlmInflight.expires_at <= now))
                self._row = connection.execute(insert(LlmInflight).values(
                    backend_id=backend_id, started_at=now, expires_at=now + timedelta(seconds=self._lifetime),
                )).inserted_primary_key[0]

    def touch(self):
        """Keep a long stream counted."""
        if self._row is None or time.monotonic() - self._touched < TOUCH_SECONDS:
            return
        self._touched = time.monotonic()
        expires = datetime.now(timezone.utc) + timedelta(seconds=self._lifetime)
        try:
            with db.engine.begin() as connection:
                connection.execute(update(LlmInflight).where(LlmInflight.id == self._row).values(expires_at=expires))
        except Exception:  # pragma: no cover - counting must not break the answer
            logger.exception("llm gateway: cannot extend an in-flight call")

    def release(self):
        row, self._row = self._row, None
        if row is None:
            return
        try:
            with db.engine.begin() as connection:
                connection.execute(delete(LlmInflight).where(LlmInflight.id == row))
        except Exception:  # pragma: no cover - the row expires by itself
            logger.exception("llm gateway: cannot release an in-flight call")


def _check_reachable(base_url):
    """Fail fast (URLError) on a machine that does not accept connections, so
    another one can take the call without waiting for the whole timeout."""
    parts = urlsplit(base_url)
    if urllib.request.getproxies().get(parts.scheme) and not urllib.request.proxy_bypass(parts.hostname or ""):
        return
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
        socket.create_connection((parts.hostname, port), CONNECT_TIMEOUT).close()
    except OSError as exc:
        raise urllib.error.URLError(exc) from exc


def _retryable(exc):
    """May another machine get the same call? Not after a read timeout: this
    one may still be computing the answer."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in RETRY_STATUSES
    return isinstance(exc, (urllib.error.URLError, ConnectionError))


def open_upstream(model, up, send, *, user_id=None, client=None, timeout=None):
    """`send(up)` to the upstream of `model`; returns (response, Slot). `up` is
    llm_gateway.upstream_for(model); for the local provider the machine is
    chosen here and another one is tried when it cannot take the call. All
    attempts share one `timeout` (default: the backend's). Raises what `send`
    raised, with the backend's name in `llm_backend`."""
    if (getattr(model, "provider", None) or ENV_NAME) != ENV_NAME:
        return send(up if timeout is None else {**up, "timeout": timeout}), Slot()
    order = candidates(model, user_id, client)
    if not order:
        raise NoBackend(f"no enabled LLM backend offers the model '{model.alias}'")
    started = time.monotonic()
    budget = timeout if timeout is not None else order[0].timeout
    for position, target in enumerate(order):
        remaining = budget - (time.monotonic() - started) if position else budget
        last = position == len(order) - 1
        slot = None
        try:
            errors = destination_errors(target.base_url)
            if errors:
                raise urllib.error.URLError(errors[0])
            slot = Slot(target.name, target.id, max(remaining, 0))
            if len(order) > 1:
                _check_reachable(target.base_url)
            response = send(target.up(max(remaining, 1.0) if position or timeout is not None else target.timeout))
        except BaseException as exc:
            if slot is not None:
                slot.release()
            retry = _retryable(exc)
            if retry:
                _unhealthy[target.base_url] = time.monotonic() + UNHEALTHY_SECONDS
            if retry and not last and budget - (time.monotonic() - started) > 0:
                logger.warning("llm gateway: backend '%s' failed (%s), trying the next one", target.name,
                               getattr(exc, "code", None) or getattr(exc, "reason", None) or exc.__class__.__name__)
                continue
            exc.llm_backend = target.name
            raise
        _unhealthy.pop(target.base_url, None)
        return response, slot


# --- inventory -----------------------------------------------------------------------------


def _positive_int(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def served_context(entry):
    """Tokens one request can use according to a `/models` entry, or None.

    llama.cpp: `meta.n_ctx` of a loaded model, otherwise `--ctx-size` of its
    `status.args` shared by the `--parallel` slots (unless the KV cache is
    unified). Its `context_length` is not the configured size and is ignored;
    other servers are taken at their `context_length`."""
    meta = entry.get("meta")
    if isinstance(meta, dict) and _positive_int(meta.get("n_ctx")):
        return _positive_int(meta.get("n_ctx"))
    status = entry.get("status")
    args = status.get("args") if isinstance(status, dict) else None
    if isinstance(args, list):
        values = dict(zip(args, args[1:]))
        size = _positive_int(values.get("--ctx-size"))
        slots = 1 if "--kv-unified" in args else _positive_int(values.get("--parallel")) or 1
        return size // slots or None if size else None
    if entry.get("owned_by") == "llamacpp":
        return None
    return _positive_int(entry.get("context_length"))


def served_vision(entry):
    """Whether a `/models` entry accepts images; None when it does not say."""
    arch = entry.get("architecture")
    modalities = arch.get("input_modalities") if isinstance(arch, dict) else None
    return "image" in modalities if isinstance(modalities, list) else None


def store_inventory(row, entries, now):
    """Replace what `row` offers with its `/models` entries. Does not commit."""
    offered = {}
    for entry in entries:
        value = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(value, str) and value.strip():
            offered[value.strip()[:255]] = served_context(entry)
    known = {m.upstream_model: m for m in row.models}
    for upstream_id, item in known.items():
        if upstream_id not in offered:
            row.models.remove(item)
    for upstream_id, context in offered.items():
        item = known.get(upstream_id)
        if item is None:
            row.models.append(LlmBackendModel(upstream_model=upstream_id, context_length=context, seen_at=now))
        else:
            item.context_length, item.seen_at = context, now


def _inventory_unknown(cfg):
    """Whether LLM_UPSTREAM_* is in use without an inventory: it may serve any
    model, so none can be called gone."""
    return any(t.from_env and not t.models for t in targets(cfg))


def refresh_availability(upstream_ids, cfg=None):
    """Recompute `available` of the local models behind `upstream_ids` after a
    backend was enabled, disabled or deleted. Does not commit."""
    if not upstream_ids:
        return
    cfg = cfg if cfg is not None else current_app.config
    db.session.flush()
    offered = set()
    for target in targets(cfg):
        offered.update(target.models)
    unknown = _inventory_unknown(cfg)
    for model in LlmModel.query.filter(LlmModel.provider == ENV_NAME, LlmModel.upstream_model.in_(upstream_ids)):
        model.available = unknown or model.upstream_model in offered


def backends_offering(cfg=None):
    """{upstream id: [(backend name, context length)]} of the enabled backends."""
    result: dict[str, list] = {}
    for target in targets(cfg):
        for upstream_id, context in target.models.items():
            result.setdefault(upstream_id, []).append((target.name, context))
    return result


# --- administration ------------------------------------------------------------------------


def _bool(value):
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _origin(url):
    parts = urlsplit(url or "")
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def save_backend(row, data, cfg=None):
    """Create (row None) or change a backend from `data` (name, base_url,
    api_key, timeout, max_parallel, priority, enabled; a missing key keeps the
    value, api_key "" removes it). Commits. Raises ValueError with a message for
    the administrator."""
    cfg = cfg if cfg is not None else current_app.config
    new = row is None
    if new:
        name = str(data.get("name") or "").strip()
        if not NAME_RE.match(name):
            raise ValueError("name: letters, digits, '.', '_' and '-', at most 60 characters")
        if name.lower() == ENV_NAME:
            raise ValueError(f"the name '{ENV_NAME}' stands for LLM_UPSTREAM_BASE_URL")
        if LlmBackend.query.filter(func.lower(LlmBackend.name) == name.lower()).first():
            raise ValueError(f"backend '{name}' exists")
        if not str(data.get("base_url") or "").strip():
            raise ValueError("base_url is required")

    changes = {}
    if "base_url" in data:
        base_url = str(data["base_url"] or "").strip().rstrip("/")
        if not new and row.from_env:
            if base_url:
                raise ValueError("the address of this backend comes from LLM_UPSTREAM_BASE_URL")
        else:
            errors = url_errors(base_url) if base_url else ["base_url is required"]
            if len(base_url) > 500:
                errors.append("base_url is too long")
            if errors:
                raise ValueError(errors[0])
            if (not new and row.api_key_encrypted and data.get("api_key") is None
                    and _origin(base_url) != _origin(row.base_url)):
                # Otherwise the stored key would be sent to the new server.
                raise ValueError("the server address changes: enter the API key again, or remove it")
            changes["base_url"] = base_url
    if data.get("api_key") is not None:
        if not new and row.from_env:
            raise ValueError("the key of this backend comes from LLM_UPSTREAM_API_KEY")
        key = str(data["api_key"]).strip()
        # A line break would end up in an HTTP header error, key included.
        if key and not re.fullmatch(r"[\x21-\x7e]+", key):
            raise ValueError("api_key must be one line of printable ASCII characters without spaces")
        try:
            changes["api_key_encrypted"] = secret_store._encrypt({"api_key": key}) if key else None
        except secret_store.SecretStoreError as exc:
            raise ValueError(str(exc)) from exc
    for column, kind, minimum, maximum in (("max_parallel", int, 1, 1000), ("priority", int, -1000, 1000),
                                           ("timeout", float, 1, 86400)):
        if column not in data:
            continue
        value = data[column]
        if column == "timeout" and value in (None, ""):
            changes[column] = None
            continue
        try:
            value = kind(value)
        except (TypeError, ValueError):
            raise ValueError(f"{column} must be a number") from None
        if not minimum <= value <= maximum:
            raise ValueError(f"{column} must be between {minimum} and {maximum}")
        changes[column] = value
    if "enabled" in data:
        changes["enabled"] = _bool(data["enabled"])

    ensure_env_row(cfg)
    if new:
        row = LlmBackend(name=name)
    was_enabled = row.enabled
    for column, value in changes.items():
        setattr(row, column, value)
    if new:
        db.session.add(row)
    elif row.enabled != was_enabled:
        refresh_availability([m.upstream_model for m in row.models], cfg)
    db.session.commit()
    return row


def delete_backend(row, cfg=None):
    """Remove a backend and what it offered. Commits."""
    if row.from_env:
        raise ValueError("this backend comes from LLM_UPSTREAM_BASE_URL: disable it instead")
    offered = [m.upstream_model for m in row.models]
    db.session.execute(delete(LlmInflight).where(LlmInflight.backend_id == row.id))
    db.session.delete(row)
    refresh_availability(offered, cfg)
    db.session.commit()


def check_backend(row, cfg=None, timeout=10.0):
    """Read-only test of one backend: {ok, latency_ms, models, loaded, error}."""
    from .llm_gateway import _check_upstream

    for target in targets(cfg, include_disabled=True):
        if target.id == row.id:
            return _check_upstream(row.name, target.up(), timeout)
    return {"name": row.name, "ok": False, "latency_ms": None, "models": [], "loaded": [],
            "error": "not configured (LLM_UPSTREAM_BASE_URL is empty or the key cannot be read)"}


def backend_view(row, cfg=None, counts=None):
    """What the API, the CLI and the web show about a backend - never the key."""
    cfg = cfg if cfg is not None else current_app.config
    env = _env_settings(cfg) if row.from_env else None
    counts = inflight_counts() if counts is None else counts
    return {
        "id": row.id,
        "name": row.name,
        "base_url": (env or {}).get("base_url", "") if row.from_env else row.base_url,
        "api_key_configured": bool(env and env["api_key"]) if row.from_env else bool(row.api_key_encrypted),
        "timeout": row.timeout,
        "max_parallel": row.max_parallel,
        "priority": row.priority,
        "enabled": row.enabled,
        "from_env": row.from_env,
        "models": sorted(m.upstream_model for m in row.models),
        "inflight": counts.get(row.id, 0),
        "last_sync_at": row.last_sync_at.isoformat() if row.last_sync_at else None,
        "last_error": row.last_error,
    }


def list_views(cfg=None):
    """backend_view() of every backend; creates the LLM_UPSTREAM_* row."""
    if ensure_env_row(cfg) is not None:
        db.session.commit()
    counts = inflight_counts()
    return [backend_view(row, cfg, counts) for row in all_rows()]
