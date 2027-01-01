"""Web chat: the recommended LLM with the caller's MCP servers as tools, or
SpojeNetIT policy-agent as a second engine.

The browser keeps the conversation; the server is stateless per request.

LLM engine (RECOMMENDED_LLM_*, OpenAI-compatible ``/chat/completions``):

- ``POST /chat/api/complete`` - the conversation goes to the LLM together with
  the tools of the servers the chat is scoped to. The system prompt is added
  here, never taken from the browser, and the LLM key never leaves the server.
- ``POST /chat/api/tool`` - after the user approved a call in the page it runs
  through that server's relay (``catalog.user_proxy_mcp_chat``, a short-lived
  chat-only token minted here) - i.e. ``_serve_user_proxy_mcp`` with the
  enabled/ACL/credential checks. Nothing runs on the mcprack host itself.

Scope: by default the user's selected servers. The page may send ``servers``
(ids) instead - picked by hand or from a ChatPreset - and every id is checked
against the servers the user is permitted to use. A preset never changes the
selection, so the user's Claude/Cline configs stay as they are.

policy-agent engine (POLICY_AGENT_*): ``POST /chat/api/agent`` forwards the
user/assistant text only. policy-agent runs its own loop over its tenant's MCP
servers, so mcprack's scope and tool approval do not apply there.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from flask import Blueprint, current_app, g, jsonify, render_template, request, send_file, session, url_for
from flask_babel import gettext as _
from flask_login import current_user, login_required
from markdown_it import MarkdownIt
from sqlalchemy import or_

from . import audit, catalog, chat_artifacts, chat_context, chat_skills, config_macros, endpoint_policy, probe, secret_store, vaultwarden
from . import skills_catalog, user_icons
from .config_formats import recommended_llm
from .extensions import db, limiter
from .models import ChatHistory, ChatPreset, ChatPresetServer, ChatPresetShare, ChatToolApproval, User

bp = Blueprint("chat", __name__, url_prefix="/chat")
logger = logging.getLogger(__name__)

DEFAULT_SYSTEM_PROMPT = (
    "You are an assistant inside mcprack, a catalog of MCP servers. The tools you can call come from the "
    "MCP servers this chat is scoped to; each tool name starts with its server's name. Use them when they "
    "help to answer; the user approves each call. Say plainly when a tool failed or you do not know. "
    "After a tool result, use it to answer and do not repeat an identical call. Images and files a tool "
    "returns are shown to the user in the chat automatically; do not repeat their data or links. "
    "Answer in the user's language."
)
MAX_MESSAGES = 200
MAX_MESSAGE_CHARS = 100_000
MAX_TOTAL_CHARS = 600_000
MAX_TOOLS = 128
MAX_TOOL_RESULT_CHARS = 30_000
MAX_INLINE_ARTIFACTS = 12  # files attached to one user message
MAX_LLM_RESPONSE_BYTES = 4 * 1024 * 1024
TOOLS_TTL_SECONDS = 120
MAX_PRESET_SERVERS = 50
MAX_EXCLUDED_SERVERS = 500  # servers left out of one chat (the strip)
MAX_PRESET_SHARES = 50
MAX_PRESETS_PER_USER = 100
AGENT_MAX_MESSAGES = 40  # policy-agent keeps only the last 40
AGENT_MAX_CHARS = 60_000
_ALIAS_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")

# (user id, token version, server id, limit) -> (expires, tools, incomplete)
_tools_cache: dict = {}
# same key -> (expires, error message): a server that failed to list is not
# asked again on every chat round while it is down
_tools_errors: dict = {}
TOOLS_ERROR_TTL_SECONDS = 60
_tools_lock = threading.Lock()
_agent_model_cache: dict = {}


# CommonMark + tables for assistant replies. html=False escapes any HTML the
# model writes and only http(s)/mailto/#fragment links are kept, so the
# result is safe to insert as HTML. Images stay off:
# a reply steered by a tool result could otherwise leak data through an image
# URL the browser loads without a click (it renders as a plain link instead).
_MD = MarkdownIt("commonmark", {"html": False}).enable("table").disable("image")
_MD.validateLink = lambda url: url.strip().lower().startswith(("http://", "https://", "mailto:", "#"))
MAX_RENDER_ITEMS = MAX_MESSAGES


def _markdown_html(text):
    """Assistant Markdown -> HTML for the chat page (never sent back to the LLM)."""
    if not isinstance(text, str) or not text.strip():
        return ""
    return _MD.render(text)


class ChatError(RuntimeError):
    """Shown to the user as is - keep the message free of secrets."""


class ContextOverflow(ChatError):
    """The LLM refused the request as larger than its context window.
    `used` / `limit` are the token counts it reported, when it did."""

    def __init__(self, used=None, limit=None):
        super().__init__("the conversation does not fit into the model's context - "
                         "type /compact to summarize it or /clear to start a new chat")
        self.used, self.limit = used, limit


# --- context budget ----------------------------------------------------------------------
# The browser sends the whole conversation every time; the server cuts it to
# what the model can take. Tokens are estimated from characters: the Qwen
# tokenizer measured 2.1 (JSON) to 3.9 (Python) characters per token, so 2.5
# errs on the safe side for the JSON-heavy tool results MCP servers return.
CHARS_PER_TOKEN = 2.5
CONTEXT_SAFETY = 0.9  # share of (context - answer) the estimate may fill
MIN_TOOL_RESULT_CHARS = 500
_OVERFLOW_COUNTS = re.compile(r"\((\d+) tokens\) exceeds the available context size \((\d+) tokens\)")
_OVERFLOW_HINTS = ("exceeds the available context", "context size has been exceeded", "context length",
                   "maximum context", "context_length_exceeded", "too many tokens")


def _estimate_tokens(obj):
    return int(len(json.dumps(obj, ensure_ascii=False)) / CHARS_PER_TOKEN) + 1


def _input_budget(llm):
    """Tokens the request (system prompt, tools, conversation) may take, or None
    when the context window is not advertised."""
    if not llm.get("context_window"):
        return None
    answer = llm.get("max_output_tokens") or 0
    return max(1, int((llm["context_window"] - answer) * CONTEXT_SAFETY))


def _fit_messages(messages, fixed_tokens, budget):
    """Cut `messages` to `budget` tokens (with `fixed_tokens` already taken by
    the system prompt and tool definitions). Drops whole turns from the start -
    a turn begins with a user message, so a tool call never loses its result -
    then shortens the oldest tool results of the last turn. Returns
    (messages, dropped message count, shortened tool result count); raises
    ContextOverflow when even that does not fit."""
    turns = []
    for message in messages:
        if message["role"] == "user" or not turns:
            turns.append([])
        turns[-1].append(message)
    sizes = [sum(_estimate_tokens(m) for m in turn) for turn in turns]
    dropped = 0
    while len(turns) > 1 and fixed_tokens + sum(sizes) > budget:
        dropped += len(turns.pop(0))
        sizes.pop(0)
    kept = [dict(m) for turn in turns for m in turn]
    excess = fixed_tokens + sum(sizes) - budget
    shortened = 0
    for message in kept:
        if excess <= 0:
            break
        if message["role"] != "tool" or len(message["content"]) <= MIN_TOOL_RESULT_CHARS:
            continue
        cut = min(len(message["content"]) - MIN_TOOL_RESULT_CHARS, int(excess * CHARS_PER_TOKEN) + 200)
        keep = len(message["content"]) - cut
        message["content"] = message["content"][:keep] + f"\n[... {cut} characters left out to fit the model's context]"
        excess -= int(cut / CHARS_PER_TOKEN)
        shortened += 1
    if excess > 0:
        raise ContextOverflow()
    return kept, dropped, shortened


# --- engines ----------------------------------------------------------------------------


def _llm(alias=None):
    """The chat's LLM: the model the user picked (`alias`) or the default one.
    None when the chat has no LLM or does not offer the user that model."""
    if not current_app.config.get("CHAT_ENABLED", True):
        return None
    from . import llm_gateway

    if llm_gateway.enabled(current_app.config):
        return llm_gateway.chat_engine(current_app.config, current_user, alias)
    llm = recommended_llm(current_app.config)
    if llm and (alias or "").strip() and alias.strip() != llm["model"]:
        return None
    return llm


def _chat_models():
    """Models the user may pick in the chat, the default first, each with the
    reasoning controls it offers and its prices (for the usage line)."""
    from . import llm_gateway

    cfg = current_app.config
    if not cfg.get("CHAT_ENABLED", True):
        return []
    if llm_gateway.enabled(cfg):
        models = llm_gateway.allowed_models(current_user)
        default = llm_gateway.default_model(current_user)
        models = sorted(models, key=lambda m: m is not default)
        engines = [llm_gateway.engine_for(llm_gateway.upstream_for(model, cfg), model) for model in models]
    else:
        llm = recommended_llm(cfg)
        engines = [llm] if llm else []
    views = []
    for llm in engines:
        price_input, price_output, _unit = _chat_prices(llm)
        views.append({
            "id": llm.get("alias") or llm["model"],
            "name": llm.get("name") or llm.get("alias") or llm["model"],
            "reasoning": _reasoning_choices(llm),
            # the two controls of the page: a switch (thinking can be turned
            # off) and an effort list; "reasoning" above stays the union
            "thinking_toggle": bool(llm.get("thinking_toggle")),
            "efforts": [e for e in llm.get("reasoning_efforts") or [] if e != REASONING_OFF],
            "context_window": llm.get("context_window"),
            "price_input": price_input,
            "price_output": price_output,
            # runs on this installation's own hardware (not OpenRouter)
            "local": llm.get("upstream_provider") != "openrouter",
        })
    return views


def local_models():
    """The local LLMs the current user may chat with, the default first."""
    if not current_user.chat_allowed:
        return []
    return [view for view in _chat_models() if view["local"]]


def groups_with(user, server_id):
    """The server groups `user` can see that contain the server."""
    return [preset for preset in _visible_presets(user) if server_id in preset.server_ids]


def create_group(user, name, server_ids):
    """A new private group of `user`'s own; ChatError when it is refused."""
    if ChatPreset.query.filter_by(owner_id=user.id).count() >= MAX_PRESETS_PER_USER:
        raise ChatError(f"you can keep at most {MAX_PRESETS_PER_USER} presets")
    data = _preset_from_body({"name": name, "server_ids": server_ids, "scope": "private"}, user)
    if ChatPreset.query.filter_by(owner_id=user.id, name=data["name"]).first():
        raise ChatError("you already have a preset with this name")
    preset = ChatPreset(owner_id=user.id)
    _apply(preset, data)
    db.session.add(preset)
    db.session.commit()
    _audit_preset("created", preset)
    return preset


def diagnostic_prompt(server):
    """The first message of a test chat: it can only be answered well by a
    model that really calls a tool of `server`."""
    return _(
        "Check that you can operate the tools of the MCP server \"%(server)s\". "
        "Call one of its tools that only reads data and changes nothing, and wait for the result. "
        "Then tell me which tool you called and what it returned, and end with the line "
        "TOOLS OK, or TOOLS FAILED with the reason. Never answer from memory.",
        server=server.label or server.name,
    )


REASONING_OFF = "off"
DIAGNOSIS_SESSION_KEY = "chat_diagnostic"


def _reasoning_choices(llm):
    """The reasoning values the chat offers for `llm` besides the model's own
    default (""): "off" when thinking can be switched off, then the efforts."""
    choices = [REASONING_OFF] if llm.get("thinking_toggle") else []
    return choices + [e for e in llm.get("reasoning_efforts") or [] if e not in choices]


def _reasoning_payload(llm, choice):
    """Request fields for the user's reasoning choice: {} for the model's
    default, chat_template_kwargs.enable_thinking=false for "off" (llama.cpp,
    vLLM), reasoning_effort for an effort. ChatError for a value the model
    does not offer."""
    choice = str(choice or "").strip().lower()
    if not choice:
        return {}
    if choice not in _reasoning_choices(llm):
        raise ChatError(f"the model does not offer reasoning '{choice[:40]}'")
    if llm.get("upstream_provider") == "openrouter":
        # OpenRouter's unified reasoning parameter
        if choice == REASONING_OFF:
            return {"reasoning": {"enabled": False}}
        return {"reasoning": {"effort": choice}}
    if choice == REASONING_OFF and llm.get("thinking_toggle"):
        return {"chat_template_kwargs": {"enable_thinking": False}}
    return {"reasoning_effort": choice}


def _requested_llm(body):
    """(llm, None) for the model the request names (`model`, or the default),
    or (None, error response)."""
    alias = body.get("model")
    if alias is not None and not isinstance(alias, str):
        return None, _error("model must be a string")
    llm = _llm(alias)
    if llm:
        return llm, None
    if alias and _llm():
        return None, _error("this model is not available to you", 400)
    return None, _error("no LLM is configured for the chat", 404)


def _policy_agent():
    """policy-agent connection settings, or None. POLICY_AGENT_URL wins;
    POLICY_AGENT_PORT alone means a local agent on that port. policy-agent
    always wants a Bearer key, so no key means no engine."""
    cfg = current_app.config
    if not cfg.get("CHAT_ENABLED", True):
        return None
    url = (cfg.get("POLICY_AGENT_URL") or "").strip().rstrip("/")
    port = str(cfg.get("POLICY_AGENT_PORT") or "").strip()
    if not url and port.isdigit():
        url = f"http://127.0.0.1:{port}/v1"
    key = (cfg.get("POLICY_AGENT_API_KEY") or "").strip()
    if not url or not key:
        return None
    return {
        "base_url": url,
        "api_key": key,
        "model": (cfg.get("POLICY_AGENT_MODEL") or "").strip(),
        "title": (cfg.get("POLICY_AGENT_TITLE") or "policy-agent").strip(),
    }


def chat_available():
    """Is any chat engine configured (the nav link and the drawer use it)?"""
    return bool(_llm() or _policy_agent())


def _session_only():
    """None for a signed-in browser session, else the error response (403).
    The guard of the server-group API, which the /servers page uses as well
    and which therefore does not depend on `chat_allowed`."""
    if getattr(g, "api_token", None) is not None:
        return _error("server groups are managed from a signed-in browser session only", 403)
    return None


def _forbidden(allow_api=False):
    """None when the caller may chat, else the error response (403).

    The browser chat is for an interactive session only. api_auth's
    request_loader also logs in a Bearer credential (API token, OAuth token,
    internal grant) on every route; the /api/v1 chat routes opt in with
    `allow_api=True` and enforce the `chat:access` scope before reaching here,
    so an ordinary proxy:access token cannot bypass its scope."""
    if getattr(g, "api_token", None) is not None and not allow_api:
        return _error("the chat is available to signed-in browser sessions only", 403)
    if getattr(current_user, "chat_allowed", True):
        return None
    return _error("the chat is not enabled for your account - ask an administrator", 403)


# --- scope: which servers the chat uses ------------------------------------------------------


def _requested_server_ids(raw):
    """None (= the user's selection) or a list of ints from the page."""
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = [part for part in raw.split(",") if part.strip()]
    if not isinstance(raw, list) or len(raw) > MAX_PRESET_SERVERS:
        raise ChatError("malformed server list")
    try:
        return [int(item) for item in raw]
    except (TypeError, ValueError) as exc:
        raise ChatError("malformed server list") from exc


def _scope_servers(user, requested):
    """The McpServer rows a chat request may use: the user's selection by
    default, else the requested ids the user is permitted to use (others are
    dropped silently - the page may hold a preset made by somebody else) and
    subscribed to."""
    if requested is None:
        servers = catalog._selected_enabled_allowed_servers(user)
    else:
        wanted = set(requested)
        # unsubscribed members of a group are inactive: not used in chat either
        servers = [server for server in catalog._selected_enabled_allowed_servers(user) if server.id in wanted]
    servers = sorted(servers, key=lambda server: server.name)
    return servers[: int(current_app.config.get("CHAT_MAX_SERVERS", 12))]


def _alias(name, taken):
    """An OpenAI function name (^[A-Za-z0-9_-]{1,64}$) for an MCP tool name."""
    base = _ALIAS_UNSAFE.sub("_", name)[:64] or "tool"
    alias, n = base, 1
    while alias in taken:
        n += 1
        alias = f"{base[: 64 - len(str(n)) - 1]}_{n}"
    return alias


def _list_tools(url, timeout, limit):
    tools, cursor = [], None
    for _page in range(10):
        result = probe.rpc(url, "tools/list", {"cursor": cursor} if cursor else {}, timeout=timeout, allow_insecure=True)
        tools.extend(t for t in result.get("tools") or [] if isinstance(t, dict) and isinstance(t.get("name"), str))
        cursor = result.get("nextCursor")
        if not cursor or len(tools) > limit:
            break
    return tools[:limit + 1], bool(cursor or len(tools) > limit)


def approval_fingerprint(server, tool):
    """What an "Always run" approval was given for: the tool's name, schema,
    annotations and description and how its server is reached. Any change
    (an admin pointing the server elsewhere, a tool changing its arguments or
    claiming to be read-only) makes the approval stop counting (vitex#265).
    Credentials are left out on purpose - they are never hashed into the db."""
    data = {
        "tool": {
            "name": tool.get("name"),
            "inputSchema": tool.get("inputSchema"),
            "annotations": tool.get("annotations"),
            "description": tool.get("description"),
        },
        "server": {
            "transport": server.transport,
            "command": server.command,
            "args": server.args_json,
            "url": server.url,
            "tool_prefix": server.tool_prefix,
        },
    }
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def _approval_expiry():
    """Oldest still valid approval time, or None when approvals never expire."""
    days = int(current_app.config.get("CHAT_TOOL_APPROVAL_DAYS", 90) or 0)
    return datetime.now(timezone.utc) - timedelta(days=days) if days > 0 else None


def _aware(value):
    if value is not None and value.tzinfo is None:  # SQLite drops the zone
        value = value.replace(tzinfo=timezone.utc)
    return value


def _approval_valid(row, fingerprint, oldest):
    if not row.fingerprint or row.fingerprint != fingerprint:
        return False
    created = _aware(row.created_at)
    return oldest is None or (created is not None and created >= oldest)


def _user_tools(user, servers, refresh=False, cap=True):
    """Return tool entries, server errors and whether any tools were omitted.
    Each server is
    listed through its own chat relay, in parallel, and cached briefly per
    (user, token version, server) so a chat turn does not cold-list them."""
    from . import group_prepare  # imports this module

    now = time.monotonic()
    version = user.token_version or 0
    limit = int(current_app.config.get("CHAT_MAX_TOOLS", MAX_TOOLS))
    if limit < 1:
        raise ValueError("CHAT_MAX_TOOLS must be a positive integer")
    found, missing, errors = {}, [], {}
    with _tools_lock:
        for server in servers:
            key = (user.id, version, server.id, limit)
            hit = _tools_cache.get(key)
            failed = _tools_errors.get(key)
            if hit and not refresh and hit[0] > now:
                found[server.id] = (hit[1], hit[2])
            elif (failed and not refresh and failed[0] > now
                  and not group_prepare.ready_since(user.id, server.id, failed[2])):
                errors[server.name] = failed[1]
            else:
                missing.append(server)
    if missing:
        # URLs need the app/request context, so they are built here; the
        # threads only do HTTP. A cold stdio proxy needs 10-15 s to start, so
        # listing waits at least CHAT_TOOLS_LIST_TIMEOUT.
        list_timeout = float(current_app.config.get("CHAT_TOOLS_LIST_TIMEOUT", 30))
        jobs = {
            server.id: (
                catalog._chat_relay_url(user, server.id),
                min(60.0, max(list_timeout, catalog._proxy_request_timeout(server, user))),
            )
            for server in missing
        }
        # Few at a time: a dozen cold stdio proxies started at once (4 gunicorn
        # workers, each with its own start slots) starve each other of CPU and
        # miss their 15 s startup handshake.
        parallel = max(1, int(current_app.config.get("CHAT_TOOLS_LIST_CONCURRENCY", 3)))
        with ThreadPoolExecutor(max_workers=min(parallel, len(jobs))) as pool:
            futures = {
                sid: pool.submit(_list_tools, url, timeout, limit)
                for sid, (url, timeout) in jobs.items()
            }
        for server in missing:
            try:
                tools, incomplete = futures[server.id].result()
            except probe.McpCallError as exc:
                errors[server.name] = str(exc)
                with _tools_lock:
                    _tools_errors[(user.id, version, server.id, limit)] = (
                        now + TOOLS_ERROR_TTL_SECONDS, str(exc), time.time())
                continue
            found[server.id] = (tools, incomplete)
            with _tools_lock:
                _tools_cache[(user.id, version, server.id, limit)] = (now + TOOLS_TTL_SECONDS, tools, incomplete)
                _tools_errors.pop((user.id, version, server.id, limit), None)

    approvals = {
        (row.server_id, row.tool_name): row
        for row in ChatToolApproval.query.filter_by(user_id=user.id).all()
    }
    oldest = _approval_expiry()
    entries, taken = {}, set()
    incomplete = any(more for _tools, more in found.values()) or sum(
        len(tools) for tools, _more in found.values()
    ) > limit
    for server in servers:
        for tool in found.get(server.id, ([], False))[0]:
            if cap and len(entries) >= limit:
                break
            alias = _alias(f"{server.name}_{tool['name']}", taken)
            taken.add(alias)
            annotations = tool.get("annotations") if isinstance(tool.get("annotations"), dict) else {}
            schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {}
            fingerprint = approval_fingerprint(server, tool)
            approval = approvals.get((server.id, tool["name"]))
            entries[alias] = {
                "server_id": server.id,
                "server": server.label or server.name,
                "name": tool["name"],
                "title": str(tool.get("title") or annotations.get("title") or tool["name"])[:200],
                "description": str(tool.get("description") or "")[:1024],
                "schema": schema or {"type": "object", "properties": {}},
                "read_only": annotations.get("readOnlyHint") is True,
                # MCP defaults destructiveHint to true; only an explicit claim
                # counts here, otherwise every unannotated tool would qualify.
                "destructive": annotations.get("readOnlyHint") is not True
                and annotations.get("destructiveHint") is True,
                "fingerprint": fingerprint,
                "always_approved": approval is not None and _approval_valid(approval, fingerprint, oldest),
            }
    return entries, errors, incomplete


def _tools_note(errors, incomplete):
    notes = []
    if errors:
        notes.append("Some MCP servers are unavailable right now: " + "; ".join(
            f"{name}: {message}" for name, message in sorted(errors.items())
        )[:1000])
    if incomplete:
        notes.append(_("Some MCP tools were omitted because the tool or pagination limit was reached. "
                       "Ask an administrator to adjust the chat tool limit or select fewer servers."))
    return " ".join(notes) or None


def _server_view(server, selected, state):
    labels = {
        "inactive": _("Not subscribed"),
        "limited": _("Subscribed, outside the chat server limit"),
        "unconfigured": _("Subscribed, needs configuration"),
        "error": _("Subscribed, unavailable"),
        "ready": _("Subscribed, ready"),
    }
    return {
        "id": server.id,
        "name": server.name,
        "label": server.label or server.name,
        "description": (server.description or "")[:200],
        "selected": selected,
        "state": state,
        "status_label": labels[state],
        "icon_url": user_icons.url(server),
        "page_url": url_for("catalog.server_page", server_uuid=server.uuid),
    }


def _chat_servers(user, only=None):
    """Server metadata plus configuration/health state for the chat strip.
    `only` (server ids of the active group) limits which servers are listed,
    so the note is not about servers the group does not use."""
    available = catalog._available_servers(user)
    selected_ids = {
        server.id for server in catalog._selected_enabled_allowed_servers(user)
    }
    selected = sorted((server for server in available if server.id in selected_ids), key=lambda server: server.name)
    states = {server.id: "inactive" for server in available}
    for server in selected[int(current_app.config.get("CHAT_MAX_SERVERS", 12)):]:
        states[server.id] = "limited"
    selected = selected[: int(current_app.config.get("CHAT_MAX_SERVERS", 12))]
    configured = []
    for server in selected:
        if not (server.command or server.url):
            states[server.id] = "unconfigured"
            continue
        try:
            env = secret_store.resolve_server_env(server, user=user)
        except (vaultwarden.VaultwardenError, secret_store.SecretStoreError):
            states[server.id] = "error"
            continue
        if any(not env.get(key) for key in server.required_env_keys):
            states[server.id] = "unconfigured"
            continue
        configured.append(server)

    if only is not None:
        configured = [server for server in configured if server.id in only]
    entries, errors, incomplete = _user_tools(user, configured) if configured else ({}, {}, False)
    for server in configured:
        states[server.id] = "error" if server.name in errors else "ready"

    tools = []
    views_by_id = {
        server.id: _server_view(server, server.id in selected_ids, states[server.id])
        for server in available
    }
    # what each server's tool definitions cost in the context window, so the
    # user can see what leaving one out of the chat frees
    for alias, item in entries.items():
        view = views_by_id[item["server_id"]]
        view["tool_tokens"] = view.get("tool_tokens", 0) + chat_context.estimate_tokens(
            {"type": "function", "function": {"name": alias, "description": item["description"],
                                              "parameters": item["schema"]}}
        )
        tools.append({
            "name": alias,
            "title": item["title"],
            "server": item["server"],
            "server_id": item["server_id"],
            "server_icon_url": view["icon_url"],
            "server_page_url": view["page_url"],
            "description": item["description"],
            "read_only": item["read_only"],
            "destructive": item["destructive"],
            "always_approved": item["always_approved"],
        })
    return list(views_by_id.values()), tools, errors, incomplete


def _clean_messages(raw):
    """Rebuild the browser's conversation from known fields only. There is no
    way to send a `system` message (or anything else) through it."""
    if not isinstance(raw, list) or not raw or len(raw) > MAX_MESSAGES:
        raise ChatError(f"the conversation must have 1 to {MAX_MESSAGES} messages")
    cleaned, total = [], 0
    for item in raw:
        if not isinstance(item, dict):
            raise ChatError("malformed message")
        role = item.get("role")
        content = item.get("content")
        if content is None and role == "assistant":
            content = ""
        if not isinstance(content, str) or len(content) > MAX_MESSAGE_CHARS:
            raise ChatError("a message is missing or too long")
        total += len(content)
        if role == "user":
            message = {"role": "user", "content": content}
            attached = item.get("artifact_ids")
            if attached is not None:
                if (
                    not isinstance(attached, list)
                    or len(attached) > MAX_INLINE_ARTIFACTS
                    or not all(isinstance(artifact_id, str) for artifact_id in attached)
                ):
                    raise ChatError("malformed message attachments")
                for artifact_id in attached:
                    try:
                        chat_artifacts.validate_artifact_id(artifact_id)
                    except chat_artifacts.ChatArtifactError as exc:
                        raise ChatError("malformed message attachments") from exc
                message["artifact_ids"] = list(dict.fromkeys(attached))
            cleaned.append(message)
        elif role == "tool":
            call_id = item.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id or len(call_id) > 128:
                raise ChatError("malformed tool result")
            cleaned.append({"role": "tool", "tool_call_id": call_id, "content": content})
        elif role == "assistant":
            message = {"role": "assistant", "content": content}
            calls = item.get("tool_calls")
            if calls:
                message["tool_calls"] = _clean_tool_calls(calls)
                total += sum(len(c["function"]["arguments"]) for c in message["tool_calls"])
            cleaned.append(message)
        else:
            raise ChatError("unknown message role")
    if total > MAX_TOTAL_CHARS:
        raise ChatError("the conversation is too long - start a new chat")
    return cleaned


def _clean_tool_calls(calls):
    if not isinstance(calls, list) or len(calls) > 32:
        raise ChatError("malformed tool calls")
    cleaned = []
    for call in calls:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            raise ChatError("malformed tool call")
        call_id, name, arguments = call.get("id"), function.get("name"), function.get("arguments")
        if isinstance(arguments, dict):
            arguments = json.dumps(arguments)
        if arguments is None:
            arguments = "{}"
        if not (isinstance(call_id, str) and 0 < len(call_id) <= 128 and isinstance(name, str) and 0 < len(name) <= 64
                and isinstance(arguments, str) and len(arguments) <= MAX_MESSAGE_CHARS):
            raise ChatError("malformed tool call")
        cleaned.append({"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}})
    return cleaned


def _llm_tools(entries):
    return [
        {"type": "function", "function": {"name": alias, "description": item["description"],
                                           "parameters": item["schema"]}}
        for alias, item in entries.items()
    ]


def _fixed_context_tokens(system, tools):
    return _estimate_tokens(tools) + _estimate_tokens({"role": "system", "content": system})


def _server_label(scope, server_id):
    for server in scope:
        if server.id == server_id:
            return server.label or server.name
    return str(server_id)


def _scope_server(scope, name):
    """The server in scope a tool argument names (name or label)."""
    wanted = str(name or "").strip().lower()
    for server in scope:
        if wanted and wanted in (server.name.lower(), (server.label or "").lower()):
            return server
    raise ChatError(f"unknown MCP server: {wanted[:100] or '(empty)'}")


def _tool_meta(entry, servers_by_id):
    """One tool entry as the chat page shows it (icon and page of its server)."""
    server = servers_by_id.get(entry["server_id"])
    return {
        "title": entry["title"],
        "server": entry["server"],
        "server_id": entry["server_id"],
        "server_icon_url": user_icons.url(server) if server else None,
        "server_page_url": url_for("catalog.server_page", server_uuid=server.uuid) if server else None,
        "read_only": entry["read_only"],
        "always_approved": entry["always_approved"],
        "destructive": entry["destructive"],
        "tool_name": entry["name"],
    }



def _tools_budget(budget, system, messages):
    """Tokens the tool definitions may take: their configured share of the
    input budget, or more when the conversation leaves room for it."""
    share = float(current_app.config.get("CHAT_TOOLS_CONTEXT_SHARE", 0.5))
    share = min(0.9, max(0.1, share))
    room = budget - _estimate_tokens({"role": "system", "content": system}) - sum(
        _estimate_tokens(m) for m in messages
    )
    return max(int(budget * share), room)


def _route_servers(llm, entries, scope, messages, timeout, usage):
    """Ask the model which servers the latest message needs. Returns server
    ids, or None when it could not tell (the caller then takes servers in
    order). The first try asks a thinking model not to think (llama.cpp's
    chat_template_kwargs); a provider that refuses that gets a plain request."""
    router, numbers = chat_context.router_messages(entries, {s.id: s for s in scope}, messages)
    attempts = (
        {"max_tokens": 256, "chat_template_kwargs": {"enable_thinking": False}},
        {"max_tokens": llm.get("max_output_tokens") or 2048},
    )
    started = time.monotonic()
    for extra in attempts:
        payload = {"model": llm["model"], "stream": False, "temperature": 0, "messages": router, **extra}
        remaining = timeout - (time.monotonic() - started)
        if remaining < 5:
            break
        try:
            answer = _llm_request(llm, payload, remaining)
        except ChatError as exc:
            logger.info("chat: server routing request failed: %s", exc)
            continue
        chat_context.add_usage(usage, answer)
        picked = chat_context.parse_router_answer(answer, numbers)
        if picked is not None:
            return picked
    return None


def _plan_request_tools(llm, entries, scope, messages, system, budget, routed, usage, timeout, extra_tools=()):
    """(tools for the LLM, routed server ids or None, left-out server ids).

    All tools when they fit their budget; else the servers the model picked
    for this turn (`routed`, from the page, or a routing request), always
    with the servers whose tools it already called in this turn. `extra_tools`
    (the chat's own file tools) are always sent and their size is reserved
    from the MCP tools' budget."""
    extra_tools = list(extra_tools)
    if not entries:
        return extra_tools, None, []
    if budget is None:
        return [*_llm_tools(entries), *extra_tools], None, []
    tools_budget = max(0, _tools_budget(budget, system, messages) - _estimate_tokens(extra_tools))
    tools, _sent, left_out, _compacted = chat_context.plan_tools(entries, tools_budget)
    if not left_out:
        return [*tools, *extra_tools], None, []
    scope_ids = {server.id for server in scope}
    if routed is not None:
        chosen = [sid for sid in routed if sid in scope_ids]
    else:
        # leave the answer itself at least half of the LLM wait
        chosen = _route_servers(llm, entries, scope, messages, timeout / 2, usage)
        if chosen is None:
            chosen = chat_context.server_order(entries)
    must = chat_context.current_turn_servers(entries, messages)
    wanted = must + [sid for sid in chosen if sid not in must]
    tools, sent, _left, _compacted = chat_context.plan_tools(entries, tools_budget, wanted)
    every = chat_context.server_order(entries)
    return [*tools, *extra_tools], sent, [sid for sid in every if sid not in sent]


def _tool_call_signature(call):
    function = call["function"]
    arguments = function["arguments"]
    try:
        arguments = json.dumps(json.loads(arguments), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        pass
    return function["name"], arguments


def _completed_tool_signatures(messages):
    """Tool calls with a result since the latest user message."""
    start = max(
        (index for index, message in enumerate(messages) if message["role"] == "user"),
        default=-1,
    )
    calls = {}
    completed = set()
    for message in messages[start + 1:]:
        for call in message.get("tool_calls") or []:
            calls[call["id"]] = _tool_call_signature(call)
        if message["role"] == "tool" and message["tool_call_id"] in calls:
            completed.add(calls[message["tool_call_id"]])
    return completed


def _llm_request(llm, payload, timeout):
    """POST /chat/completions on the LLM. Returns the decoded JSON."""
    from flask import has_request_context

    from . import llm_backends
    from .models import LlmModel

    if llm.get("upstream_provider") == "openrouter":
        payload = {**payload, "usage": {"include": True}}  # OpenRouter reports its cost in usage.cost
    data = json.dumps(payload).encode()
    target = {"base_url": llm["base_url"], "api_key": llm.get("api_key"), "headers": llm.get("headers"),
              "timeout": timeout}

    def send(up):
        headers = {"Content-Type": "application/json", "Accept": "application/json", **(up.get("headers") or {})}
        if up.get("api_key") and up["api_key"] != "none":
            headers["Authorization"] = f"Bearer {up['api_key']}"
        url = up["base_url"].rstrip("/") + "/chat/completions"
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        return endpoint_policy.open_without_redirects(req, up["timeout"])

    model = llm.get("ledger_model")
    started = time.monotonic()
    try:
        if isinstance(model, LlmModel):  # through the gateway: it picks the machine
            signed_in = has_request_context() and current_user and current_user.is_authenticated
            response, slot = llm_backends.open_upstream(
                model, target, send, user_id=current_user.id if signed_in else None, client="web-chat",
                timeout=timeout,
            )
        else:
            response, slot = send(target), llm_backends.Slot()
        llm = {**llm, "backend": slot.backend}
        try:
            with response:
                raw = response.read(MAX_LLM_RESPONSE_BYTES + 1)
        finally:
            slot.release()
    except urllib.error.HTTPError as exc:
        llm = {**llm, "backend": getattr(exc, "llm_backend", llm.get("backend"))}
        _record_llm_usage(llm, None, "error", started)
        detail = exc.read(500).decode("utf-8", "replace")
        logger.warning("chat: LLM answered HTTP %s: %s", exc.code, detail)
        if exc.code in (400, 413) and any(hint in detail.lower() for hint in _OVERFLOW_HINTS):
            counts = _OVERFLOW_COUNTS.search(detail)
            raise ContextOverflow(*(int(n) for n in counts.groups()) if counts else ()) from exc
        raise ChatError(f"the LLM answered HTTP {exc.code}") from exc
    except (OSError, ValueError, http.client.HTTPException) as exc:
        logger.warning("chat: LLM unreachable: %s", exc)
        raise ChatError("the LLM is not reachable or did not answer in time") from exc
    if len(raw) > MAX_LLM_RESPONSE_BYTES:
        _record_llm_usage(llm, None, "error", started)
        raise ChatError("the LLM answer is too large")
    try:
        answer = json.loads(raw)
    except ValueError as exc:
        _record_llm_usage(llm, None, "error", started)
        raise ChatError("the LLM did not answer with JSON") from exc
    _record_llm_usage(llm, answer, "ok", started, sent=payload)
    return answer


def _training_call(llm):
    """Whether this user's call to this LLM is paid with data (training.py)."""
    from flask import has_request_context

    from . import training

    if not has_request_context() or not (current_user and current_user.is_authenticated):
        return False
    return training.eligible(current_user, provider=(llm or {}).get("upstream_provider"))


def _record_llm_usage(llm, answer, status, started, sent=None):
    """One web chat LLM call into the usage ledger (llm_gateway.record_usage),
    billed to the signed-in user."""
    from flask import has_request_context

    from . import llm_gateway, training

    if not has_request_context():
        return
    user_id = current_user.id if current_user and current_user.is_authenticated else None
    in_training = _training_call(llm)
    model = llm.get("ledger_model") or llm.get("alias") or llm.get("model")
    # read before record_usage commits, which expires the ORM object
    alias = getattr(model, "alias", None) or str(model or "unknown")
    row = llm_gateway.record_usage(
        model=model,
        usage=llm_gateway.parse_usage(answer),
        user_id=user_id,
        client="web-chat",
        status=status,
        duration_ms=(time.monotonic() - started) * 1000,
        billing_mode="training" if in_training else "paid",
        backend=llm.get("backend"),
    )
    if in_training and sent is not None:
        training.record_sample(user_id=user_id, usage_id=row.id if row else None, source="web-chat",
                               model_alias=alias, request=sent, response=answer)


def _usage_with_cost(llm, usage):
    """`usage` plus the price of those tokens at the model that was actually
    used (cost, currency) - only when that price is known. The page adds it
    up, so a model switched in the middle of a chat is priced correctly."""
    usage = dict(usage or {})
    price_input, price_output, unit = _chat_prices(llm)
    if price_input or price_output:
        usage["cost"] = (
            (usage.get("prompt_tokens") or 0) * price_input + (usage.get("completion_tokens") or 0) * price_output
        ) / 1e6
        usage["currency"] = unit
    if _training_call(llm):
        usage["training"] = True
        if "cost" in usage:
            usage["cost"] = 0.0
    return usage


def _err(message, status=400):
    """Plain (data, status) error for helpers shared by the web and /api/v1 routes."""
    return {"error": message}, status


def _error(message, status=400):
    return jsonify(error=message), status


@bp.app_context_processor
def _chat_drawer_context():
    """`chat_drawer` for base.html: the offcanvas chat on every page, for a
    signed-in browser session that may chat (not on /chat itself). Also the
    user's kept chats, listed under Chat in the workspace menu."""
    try:
        show = (
            current_user.is_authenticated
            and getattr(g, "api_token", None) is None
            and current_user.chat_allowed
            and request.endpoint != "chat.index"
            and chat_available()
        )
    except RuntimeError:  # outside a request
        show = False
    kept = []
    try:
        if current_user.is_authenticated and current_user.chat_allowed and chat_available():
            kept = ChatHistory.query.filter(
                ChatHistory.user_id == current_user.id,
                ChatHistory.name.isnot(None),
            ).order_by(ChatHistory.name).all()
    except RuntimeError:  # outside a request
        pass
    return {"chat_drawer": bool(show), "chat_available": chat_available, "kept_chats": kept}


def _page_context():
    llm, agent = _llm(), _policy_agent()
    from . import training
    return {
        "llm": llm,
        "agent": {"title": agent["title"]} if agent else None,
        "is_admin": bool(getattr(current_user, "is_admin", False)),
        "training_active": training.active(current_user),
    }


@bp.route("/")
@login_required
def index():
    if getattr(g, "api_token", None) is not None or not current_user.chat_allowed:
        return render_template("chat.html", llm=None, agent=None, chat_denied=True, has_servers=False), 403
    subscribed = sorted(catalog._selected_enabled_allowed_servers(current_user), key=lambda server: server.name)
    # Shown at once, grey until /api/servers reports whether each one works.
    strip = [
        {
            "id": server.id,
            "label": server.label or server.name,
            "icon_url": user_icons.url(server),
            "page_url": url_for("catalog.server_page", server_uuid=server.uuid),
        }
        for server in subscribed
    ]
    context = _page_context()
    price_input, price_output, credit_unit = _chat_prices(context.get("llm"))
    # A link from the workspace menu (/chat/?chat=<id>) opens that kept chat.
    initial_chat = request.args.get("chat") or ""
    if initial_chat:
        try:
            initial_chat = chat_artifacts.validate_chat_id(initial_chat)
        except chat_artifacts.ChatArtifactError:
            initial_chat = ""
    # /chat/?model=<alias>&new=1 is one window of "a chat with each model"
    # (Admin → LLM models): that model, and not the last active conversation.
    chat_models = _chat_models()
    wanted_model = request.args.get("model") or ""
    initial_model = wanted_model if any(view["id"] == wanted_model for view in chat_models) else ""
    # "Test in a new chat" on a server's page (catalog.server_test_chat): once
    # only, and never from a link alone, as it makes the model call tools.
    diagnosis = None
    if request.args.get("diagnose") == "1":
        wanted_server = session.pop(DIAGNOSIS_SESSION_KEY, None)
        server = next((s for s in subscribed if s.id == wanted_server), None)
        if server is not None and initial_model:
            diagnosis = {"server_id": server.id, "label": server.label or server.name,
                         "prompt": diagnostic_prompt(server)}
    return render_template(
        "chat.html",
        diagnosis=diagnosis,
        chat_models=chat_models,
        initial_model=initial_model,
        model_unavailable=bool(wanted_model) and not initial_model,
        initial_new=request.args.get("new") == "1",
        chat_skills=skills_catalog.available_skills(),
        has_servers=bool(subscribed),
        strip_servers=strip,
        chat_presets=_presets_payload(current_user),
        initial_preset=request.args.get("group", type=int),
        initial_chat=initial_chat,
        # the demo login is shared, so chats are not stored on the server
        history_enabled=not current_app.config.get("DEMO_MODE"),
        price_input=price_input,
        price_output=price_output,
        credit_unit=credit_unit,
        **context,
    )


def _chat_prices(llm):
    """(input, output price per million tokens, unit) for the usage line:
    the LLM gateway's price list for the user's model (USD, llm_pricing)
    when the chat runs through it, else CHAT_PRICE_* in CHAT_CREDIT_UNIT."""
    model = (llm or {}).get("ledger_model")
    if model is not None:
        return float(model.price_input or 0), float(model.price_output or 0), "USD"
    cfg = current_app.config
    return (
        float(cfg.get("CHAT_PRICE_INPUT_PER_MTOK") or 0),
        float(cfg.get("CHAT_PRICE_OUTPUT_PER_MTOK") or 0),
        cfg.get("CHAT_CREDIT_UNIT") or "credits",
    )


@bp.route("/api/servers")
@login_required
def servers():
    """Every server the user may use, with chat status and identity metadata."""
    denied = _forbidden()
    if denied:
        return denied
    try:
        only = _requested_server_ids(request.args.get("servers"))
    except ChatError as exc:
        return _error(str(exc))
    views, tools, errors, incomplete = _chat_servers(current_user, None if only is None else set(only))
    return jsonify(
        servers=views,
        tools=tools,
        note=_tools_note(errors, incomplete),
        default=sorted(view["id"] for view in views if view["selected"]),
        max=int(current_app.config.get("CHAT_MAX_SERVERS", 12)),
    )


def _chat_id_from_request():
    body = request.get_json(silent=True) or {}
    raw = request.form.get("chat_id") if request.files else body.get("chat_id") or request.args.get("chat_id")
    try:
        return chat_artifacts.validate_chat_id(raw)
    except chat_artifacts.ChatArtifactError as exc:
        raise ChatError(str(exc)) from exc


def _requested_artifacts(body, require_chat=False):
    chat_id = body.get("chat_id")
    requested = body.get("artifact_ids") or []
    if not isinstance(requested, list) or not all(isinstance(item, str) for item in requested):
        raise ChatError("artifact_ids must be a list of strings")
    if not chat_id and not requested and not require_chat:
        return None, []
    chat_id = chat_artifacts.validate_chat_id(chat_id)
    available = {item["id"]: item for item in chat_artifacts.list_for_chat(current_user.id, chat_id)}
    missing = [artifact_id for artifact_id in requested if artifact_id not in available]
    if missing:
        raise ChatError("one or more requested artifacts are not available in this chat")
    return chat_id, [available[artifact_id] for artifact_id in requested]


def _servers_prompt(scope, entries, errors):
    """Tell the model which MCP servers this chat is scoped to, so it can answer
    "what servers/tools do you have" without a tool for it. Names only, plus
    tool counts and the servers that failed to list."""
    if not scope:
        return "\n\nNo MCP servers are selected for this chat, so no tools are available."
    counts = {}
    for entry in entries.values():
        counts[entry["server_id"]] = counts.get(entry["server_id"], 0) + 1
    lines = ["", "", "MCP servers in this chat (answer questions about available servers from this list):"]
    for server in scope:
        label = server.label or server.name
        if server.name in errors:
            state = "unavailable right now"
        else:
            state = f"{counts.get(server.id, 0)} tools available"
        desc = " ".join((server.description or "").split())[:120]
        lines.append(f"- {label} ({server.name}): {state}" + (f" - {desc}" if desc else ""))
    return "\n".join(lines)


def _artifact_prompt(items):
    if not items:
        return ""
    lines = [
        "",
        "User-provided or MCP-created chat files are available by artifact_id.",
        "To use one as a tool file/path argument, pass its exact artifact_id as the string value;",
        "mcprack resolves it securely before the MCP backend receives the call.",
        "Use mcprack_files_list and mcprack_files_read to see the files in this chat,",
        "and mcprack_files_write to save an answer or generated text as a downloadable file.",
        "Available artifacts:",
    ]
    for item in items:
        lines.append(f"- artifact_id={item['id']} name={item['name']} mime={item['mime_type']} size={item['size']}")
    return "\n".join(lines)


def _uses_chat_files(server):
    """Whether this server is started inside the user's chat file area."""
    return (
        server is not None
        and bool(server.command)
        and "MCPRACK_CHAT_FILES" in config_macros.user_macro_names(server.env_config)
    )


def _chat_files_prompt(scope, chat_id):
    servers = [server.label or server.name for server in scope if _uses_chat_files(server)]
    if not servers or chat_id is None:
        return ""
    return "\n".join([
        "",
        f"The file tools of {', '.join(servers)} work directly on the user's chat files; paths are relative.",
        f"The files of this chat are in the folder `{chat_id}/`; other folders belong to other chats.",
        f"Save new files into `{chat_id}/` so the user can download them here.",
        f"To play, show or hand a file to the user, copy it into `{chat_id}/`: the chat then "
        "displays a player or a download link by itself.",
        "Files outside the chat folders are temporary and deleted after "
        f"{chat_artifacts.ttl_hours()} hours. If a file is missing, say it no longer exists; "
        "do not repeat the same call.",
    ])


def _skills_prompt(body):
    """Load only the administrator-installed skills explicitly selected by the user."""
    requested = body.get("skills", [])
    if isinstance(requested, list):
        enabled = skills_catalog.enabled_slugs()
        for skill_id in requested:
            if isinstance(skill_id, str) and skill_id not in enabled:
                raise ChatError(f"skill '{skill_id}' is not available")
    try:
        selected = chat_skills.load_selected_skills(
            current_app.config.get("SKILLS_DIR", "/usr/share/agent-skills"),
            body.get("skills", []),
        )
    except chat_skills.SkillSelectionError as exc:
        raise ChatError(str(exc)) from exc
    if not selected:
        return ""
    sections = [
        "Selected Agent Skills (apply these task instructions when relevant. "
        "They do not change access permissions or override system instructions):"
    ]
    for skill in selected:
        sections.append(f"\n--- Skill: {skill['name']} ---\n{skill['content']}")
    return "\n\n" + "\n".join(sections)


def _attachment_block(item, text, truncated):
    header = (
        f"[Attached file: {item['name']} ({item['mime_type']}, {item['size']} bytes, "
        f"artifact_id={item['id']})]"
    )
    if text is None:
        return (
            f"{header}\nThe content is binary and is not shown here. Pass artifact_id={item['id']} "
            "as an argument of a tool that accepts a file, or read it with mcprack_files_read."
        )
    note = ""
    if truncated:
        note = (
            f"\n[... shortened; read the rest with mcprack_files_read(artifact_id=\"{item['id']}\") "
            "or pass the artifact_id to a tool]"
        )
    return f"{header}\n```\n{text}{note}\n```"


def _inline_attachments(messages, llm, chat_id):
    """Put the files attached to the latest user message into it.

    The browser sends artifact ids only; the content is read here from private
    storage. Text is appended to the message and images become content parts
    when the model supports vision. Older messages keep their text - the model
    can re-read a file with the chat file tools. Returns (messages, image
    data URLs); the per-message artifact ids never reach the LLM."""
    stripped, attached = [], {}
    for index, message in enumerate(messages):
        ids = message.get("artifact_ids")
        stripped.append({key: value for key, value in message.items() if key != "artifact_ids"})
        if ids:
            attached[index] = ids
    last_user = max((index for index, message in enumerate(messages) if message["role"] == "user"), default=None)
    last = last_user if last_user in attached else None
    if chat_id is None or last is None:
        return stripped, []
    available = {item["id"]: item for item in chat_artifacts.list_for_chat(current_user.id, chat_id)}
    text_limit = int(current_app.config.get("CHAT_ARTIFACT_INLINE_MAX_BYTES", 64 * 1024))
    image_limit = int(current_app.config.get("CHAT_ARTIFACT_INLINE_IMAGE_MAX_BYTES", 8 * 1024 * 1024))
    blocks, images = [], []
    for artifact_id in attached[last]:
        item = available.get(artifact_id)
        if item is None:
            blocks.append(f"[Attached file {artifact_id} is no longer available]")
            continue
        try:
            if str(item["mime_type"]).startswith("image/") and not chat_artifacts.is_text(item["mime_type"]):
                url = None
                if llm.get("supports_vision"):
                    _item, url = chat_artifacts.image_data_url(
                        current_user.id, chat_id, artifact_id, image_limit
                    )
                if url:
                    images.append(url)
                    blocks.append(f"[Attached image: {item['name']} (artifact_id={item['id']})]")
                else:
                    reason = "it is too large to send" if llm.get("supports_vision") else "this model cannot view images"
                    blocks.append(
                        f"[Attached image: {item['name']} ({item['mime_type']}, {item['size']} bytes, "
                        f"artifact_id={item['id']}) - {reason}; pass the artifact_id to a tool that accepts it]"
                    )
            else:
                _item, text, truncated = chat_artifacts.inline_text(
                    current_user.id, chat_id, artifact_id, text_limit
                )
                blocks.append(_attachment_block(item, text, truncated))
        except chat_artifacts.ChatArtifactError:
            blocks.append(f"[Attached file {artifact_id} is no longer available]")
    message = dict(stripped[last])
    message["content"] = (message["content"] + "\n\n" + "\n\n".join(blocks)).strip()
    stripped[last] = message
    return stripped, images


def _attach_images(messages, images):
    """Wrap the latest user message into text + image parts (vision models)."""
    if not images:
        return messages
    last = max((index for index, message in enumerate(messages) if message["role"] == "user"), default=None)
    if last is None or not isinstance(messages[last].get("content"), str):
        return messages
    updated = list(messages)
    message = dict(updated[last])
    message["content"] = [
        {"type": "text", "text": message["content"]},
        *[{"type": "image_url", "image_url": {"url": url}} for url in images],
    ]
    updated[last] = message
    return updated


def _builtin_tools():
    """Tools the chat itself offers next to the MCP servers' tools: the files
    of this chat and the resources of a server in scope."""
    return {
        "mcprack_files_list": {
            "server_id": None,
            "server": "mcprack",
            "name": "mcprack_files_list",
            "title": _("List chat files"),
            "description": "List the files in this chat: artifact id, name, MIME type, size and origin.",
            "schema": {"type": "object", "properties": {}},
            "read_only": True,
            "destructive": False,
            "fingerprint": "builtin:files-list",
            "always_approved": False,
            "builtin": "files_list",
        },
        "mcprack_files_read": {
            "server_id": None,
            "server": "mcprack",
            "name": "mcprack_files_read",
            "title": _("Read a chat file"),
            "description": "Read one file of this chat by its artifact id.",
            "schema": {
                "type": "object",
                "properties": {"artifact_id": {"type": "string", "description": "The artifact id from mcprack_files_list."}},
                "required": ["artifact_id"],
            },
            "read_only": True,
            "destructive": False,
            "fingerprint": "builtin:files-read",
            "always_approved": False,
            "builtin": "files_read",
        },
        "mcprack_files_write": {
            "server_id": None,
            "server": "mcprack",
            "name": "mcprack_files_write",
            "title": _("Save a chat file"),
            "description": "Save text (an answer, report, code, CSV...) as a file in this chat, so the user can download it and tools can use it.",
            "schema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "File name, e.g. report.md."},
                    "mime_type": {"type": "string", "description": "MIME type; defaults to text/plain."},
                    "content": {"type": "string", "description": "The file content."},
                },
                "required": ["name", "content"],
            },
            "read_only": False,
            "destructive": False,
            "fingerprint": "builtin:files-write",
            "always_approved": False,
            "builtin": "files_write",
        },
        "mcprack_resources_list": {
            "server_id": None,
            "server": "mcprack",
            "name": "mcprack_resources_list",
            "title": _("List MCP resources"),
            "description": "List the resources (files, documents) one MCP server in this chat offers.",
            "schema": {
                "type": "object",
                "properties": {"server": {"type": "string", "description": "The MCP server name or label."}},
                "required": ["server"],
            },
            "read_only": True,
            "destructive": False,
            "fingerprint": "builtin:resources-list",
            "always_approved": False,
            "builtin": "resources_list",
        },
        "mcprack_resources_read": {
            "server_id": None,
            "server": "mcprack",
            "name": "mcprack_resources_read",
            "title": _("Read an MCP resource"),
            "description": "Read one resource of an MCP server by URI (see mcprack_resources_list) into this chat.",
            "schema": {
                "type": "object",
                "properties": {
                    "server": {"type": "string", "description": "The MCP server name or label."},
                    "uri": {"type": "string", "description": "The resource URI."},
                },
                "required": ["server", "uri"],
            },
            "read_only": True,
            "destructive": False,
            "fingerprint": "builtin:resources-read",
            "always_approved": False,
            "builtin": "resources_read",
        },
    }



def expire_saved_history(user):
    """Delete one user's chats older than their retention setting, with their
    files. Clears the resume pointer when it named an expired chat."""
    days = int(user.chat_history_retention_days or 0)
    if days <= 0:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    expired = ChatHistory.query.filter(
        ChatHistory.user_id == user.id,
        ChatHistory.updated_at < cutoff,
    ).all()
    expired_ids = {history.chat_id for history in expired}
    for history in expired:
        chat_artifacts.remove_chat(user.id, history.chat_id)
        db.session.delete(history)
    if user.chat_active_id in expired_ids:
        user.chat_active_id = None
    if expired:
        db.session.commit()
    return len(expired)


def _expire_saved_history():
    return expire_saved_history(current_user)


def _servers_snapshot(history):
    if not history.servers_json:
        return None
    try:
        servers = json.loads(history.servers_json)
    except ValueError:
        return None
    return servers if isinstance(servers, list) else None


def _excluded_snapshot(history):
    """Server ids the user left out of this chat; [] when nothing is stored."""
    if not history.excluded_json:
        return []
    try:
        value = json.loads(history.excluded_json)
    except ValueError:
        return []
    return [item for item in value if isinstance(item, int)] if isinstance(value, list) else []


def _history_summary(history):
    messages = json.loads(history.messages_json)
    return {
        "chat_id": history.chat_id,
        "title": history.title,
        "name": history.name,
        "pinned": bool(history.pinned),
        "message_count": len(messages),
        "preset_id": history.preset_id,
        "servers": _servers_snapshot(history),
        "excluded": _excluded_snapshot(history),
        "revision": history.revision or 1,
        "created_at": _aware(history.created_at).isoformat(),
        "updated_at": _aware(history.updated_at).isoformat(),
    }


@bp.route("/api/history", methods=["GET"])
@login_required
def history_list():
    denied = _forbidden()
    if denied:
        return denied
    _expire_saved_history()
    rows = ChatHistory.query.filter_by(user_id=current_user.id).order_by(
        ChatHistory.pinned.desc(), ChatHistory.updated_at.desc()
    ).all()
    active = current_user.chat_active_id
    if active and all(row.chat_id != active for row in rows):
        current_user.chat_active_id = None
        db.session.commit()
        active = None
    return jsonify(
        chats=[_history_summary(row) for row in rows],
        retention_days=int(current_user.chat_history_retention_days or 0),
        active_chat_id=active,
    )


@bp.route("/api/history/settings", methods=["PUT"])
@login_required
def history_settings():
    denied = _forbidden()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    try:
        from .admin import parse_history_retention_days
        retention = parse_history_retention_days(body.get("retention_days"))
    except ValueError as exc:
        return _error(str(exc))
    current_user.chat_history_retention_days = retention
    db.session.commit()
    _expire_saved_history()
    return jsonify(retention_days=retention)


@bp.route("/api/history/<chat_id>", methods=["GET", "PUT", "DELETE"])
@login_required
def history_item(chat_id):
    denied = _forbidden()
    if denied:
        return denied
    try:
        chat_id = chat_artifacts.validate_chat_id(chat_id)
        history = ChatHistory.query.filter_by(
            user_id=current_user.id, chat_id=chat_id
        ).one_or_none()
        if request.method == "GET":
            if history is None:
                return _error("saved chat not found", 404)
            return jsonify(
                chat=_history_summary(history),
                messages=json.loads(history.messages_json),
                artifacts=[
                    _artifact_view(item, chat_id)
                    for item in chat_artifacts.list_for_chat(current_user.id, chat_id)
                ],
            )
        if request.method == "DELETE":
            if history is None:
                return _error("saved chat not found", 404)
            before = chat_artifacts.storage_usage(current_user.id)
            chat_artifacts.remove_chat(current_user.id, chat_id)
            db.session.delete(history)
            if current_user.chat_active_id == chat_id:
                current_user.chat_active_id = None
            db.session.commit()
            freed = max(0, before - chat_artifacts.storage_usage(current_user.id))
            return jsonify(deleted=True, freed_bytes=freed)

        body = request.get_json(silent=True) or {}
        expected = body.get("revision")
        if expected in (None, ""):
            expected = None
        else:
            try:
                expected = int(expected)
            except (TypeError, ValueError):
                return _error("malformed revision")
            if expected < 0:
                return _error("malformed revision")
        # The browser saves after every step with the revision it last saw;
        # an older tab must not silently replace a newer conversation.
        if expected is not None and history is not None and expected != (history.revision or 1):
            return jsonify(
                error=_("This chat was changed in another tab or device."),
                conflict=True,
                chat=_history_summary(history),
                messages=json.loads(history.messages_json),
            ), 409
        messages = _clean_messages(body.get("messages"))
        title = str(body.get("title") or "").strip()[:200]
        if not title:
            first = next((m["content"] for m in messages if m["role"] == "user"), "")
            title = (first or _("Saved chat"))[:80]
        preset_id = body.get("preset")
        if preset_id in (None, ""):
            preset_id = None
        else:
            try:
                preset_id = int(preset_id)
            except (TypeError, ValueError):
                return _error("malformed server group")
            if preset_id < 0:
                return _error("malformed server group")
        servers = body.get("servers")
        if servers is not None:
            if (
                not isinstance(servers, list)
                or len(servers) > MAX_PRESET_SERVERS
                or not all(isinstance(item, int) and not isinstance(item, bool) for item in servers)
            ):
                return _error("malformed server list")
            servers = list(dict.fromkeys(servers))
        excluded = body.get("excluded")
        if excluded is not None:
            if (
                not isinstance(excluded, list)
                or len(excluded) > MAX_EXCLUDED_SERVERS
                or not all(
                    isinstance(item, int) and not isinstance(item, bool) and item > 0
                    for item in excluded
                )
            ):
                return _error("malformed excluded server list")
            excluded = list(dict.fromkeys(excluded))
        available = {item["id"] for item in chat_artifacts.list_for_chat(current_user.id, chat_id)}
        for raw, clean in zip(body.get("messages") or [], messages):
            raw_artifacts = raw.get("artifacts") if isinstance(raw, dict) else None
            if raw_artifacts:
                clean["artifacts"] = [
                    {"id": item["id"]}
                    for item in raw_artifacts
                    if isinstance(item, dict) and item.get("id") in available
                ]
        if history is None:
            history = ChatHistory(
                user_id=current_user.id,
                chat_id=chat_id,
                title=title,
                messages_json=json.dumps(messages, ensure_ascii=False),
                revision=1,
            )
            db.session.add(history)
        else:
            history.title = title
            history.messages_json = json.dumps(messages, ensure_ascii=False)
            history.revision = (history.revision or 1) + 1
            history.updated_at = datetime.now(timezone.utc)
        history.preset_id = preset_id
        history.servers_json = json.dumps(servers) if servers is not None else None
        if excluded is not None:
            history.excluded_json = json.dumps(excluded) if excluded else None
        current_user.chat_active_id = chat_id
        db.session.commit()
        return jsonify(chat=_history_summary(history))
    except (ChatError, chat_artifacts.ChatArtifactError, ValueError) as exc:
        return _error(str(exc))


@bp.route("/api/history/active", methods=["PUT"])
@login_required
def history_active():
    """Set (or, with chat_id null, clear) the chat /chat resumes after sign-in."""
    denied = _forbidden()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    raw = body.get("chat_id")
    if raw is None:
        current_user.chat_active_id = None
        db.session.commit()
        return jsonify(active_chat_id=None)
    try:
        chat_id = chat_artifacts.validate_chat_id(raw)
    except chat_artifacts.ChatArtifactError as exc:
        return _error(str(exc))
    if ChatHistory.query.filter_by(user_id=current_user.id, chat_id=chat_id).first() is None:
        return _error("saved chat not found", 404)
    current_user.chat_active_id = chat_id
    db.session.commit()
    return jsonify(active_chat_id=chat_id)


@bp.route("/api/history/<chat_id>/keep", methods=["PUT"])
@login_required
def history_keep(chat_id):
    """Name a saved chat. Named chats are listed under Chat in the workspace
    menu; opening one restores its conversation, server group and excluded
    servers. Keeping an already named chat renames it."""
    denied = _forbidden()
    if denied:
        return denied
    try:
        chat_id = chat_artifacts.validate_chat_id(chat_id)
    except chat_artifacts.ChatArtifactError as exc:
        return _error(str(exc))
    history = ChatHistory.query.filter_by(
        user_id=current_user.id, chat_id=chat_id
    ).one_or_none()
    if history is None:
        return _error("saved chat not found", 404)
    body = request.get_json(silent=True) or {}
    name = str(body.get("name") or "").strip()
    if not name:
        return _error("the chat needs a name")
    if len(name) > 100:
        return _error("the name is too long")
    clash = ChatHistory.query.filter(
        ChatHistory.user_id == current_user.id,
        ChatHistory.name == name,
        ChatHistory.chat_id != chat_id,
    ).first()
    if clash is not None:
        return _error("you already have a kept chat with this name")
    history.name = name
    # Renaming is not activity: keep the timestamp so the chat does not jump
    # to the top of the session list (the column's onupdate would rewrite it).
    history.updated_at = ChatHistory.updated_at
    db.session.commit()
    return jsonify(chat=_history_summary(history))


@bp.route("/api/history/<chat_id>/pin", methods=["PUT"])
@login_required
def history_pin(chat_id):
    """Pin or unpin a saved chat. Pinned chats stay at the top of the chat
    session list, above the date groups. `{"pinned": true|false}` sets the
    state; an empty body toggles it."""
    denied = _forbidden()
    if denied:
        return denied
    try:
        chat_id = chat_artifacts.validate_chat_id(chat_id)
    except chat_artifacts.ChatArtifactError as exc:
        return _error(str(exc))
    history = ChatHistory.query.filter_by(
        user_id=current_user.id, chat_id=chat_id
    ).one_or_none()
    if history is None:
        return _error("saved chat not found", 404)
    body = request.get_json(silent=True) or {}
    pinned = body.get("pinned")
    if pinned is None:
        pinned = not history.pinned
    elif not isinstance(pinned, bool):
        return _error("malformed pinned state")
    history.pinned = pinned
    # Pinning must not make the chat look recent: keep its timestamp (the
    # column's onupdate would otherwise rewrite it and reorder the list).
    history.updated_at = ChatHistory.updated_at
    db.session.commit()
    return jsonify(chat=_history_summary(history))


@bp.route("/api/history", methods=["DELETE"])
@login_required
def history_bulk_delete():
    """Delete several saved chats at once (`chat_ids`) or all of them (`all`),
    each with its files. Returns how many chats and bytes went away."""
    denied = _forbidden()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    if body.get("all"):
        rows = ChatHistory.query.filter_by(user_id=current_user.id).all()
    else:
        raw = body.get("chat_ids")
        if not isinstance(raw, list) or not raw or len(raw) > 1000:
            return _error("chat_ids must be a non-empty list")
        try:
            wanted = {chat_artifacts.validate_chat_id(item) for item in raw}
        except chat_artifacts.ChatArtifactError as exc:
            return _error(str(exc))
        rows = ChatHistory.query.filter(
            ChatHistory.user_id == current_user.id,
            ChatHistory.chat_id.in_(wanted),
        ).all()
    before = chat_artifacts.storage_usage(current_user.id)
    deleted = [row.chat_id for row in rows]
    for row in rows:
        chat_artifacts.remove_chat(current_user.id, row.chat_id)
        db.session.delete(row)
    if current_user.chat_active_id in deleted:
        current_user.chat_active_id = None
    db.session.commit()
    freed = max(0, before - chat_artifacts.storage_usage(current_user.id))
    return jsonify(deleted=len(deleted), freed_bytes=freed)


@bp.route("/api/artifacts", methods=["GET"])
@login_required
def artifact_list():
    denied = _forbidden()
    if denied:
        return denied
    try:
        chat_id = _chat_id_from_request()
        return jsonify(
            artifacts=[
                _artifact_view(item, chat_id)
                for item in chat_artifacts.list_for_chat(current_user.id, chat_id)
            ],
            usage_bytes=chat_artifacts.storage_usage(current_user.id),
            quota_bytes=chat_artifacts.quota_bytes(current_user.id),
        )
    except (ChatError, chat_artifacts.ChatArtifactError) as exc:
        return _error(str(exc))


@bp.route("/api/artifacts/upload", methods=["POST"])
@login_required
@limiter.limit("30 per minute")
def artifact_upload():
    denied = _forbidden()
    if denied:
        return denied
    uploaded = request.files.get("file")
    if uploaded is None:
        return _error("a file is required")
    try:
        chat_id = _chat_id_from_request()
        item = chat_artifacts.from_upload(current_user.id, chat_id, uploaded)
        return jsonify(artifact=_artifact_view(item, chat_id)), 201
    except (ChatError, chat_artifacts.ChatArtifactError) as exc:
        return _error(str(exc))


@bp.route("/api/artifacts/<chat_id>/<artifact_id>")
@login_required
def artifact_download(chat_id, artifact_id):
    denied = _forbidden()
    if denied:
        return denied
    try:
        item, path = chat_artifacts.metadata(current_user.id, chat_id, artifact_id)
        return send_file(
            path,
            mimetype=item["mime_type"],
            as_attachment=not _inline_safe(item["mime_type"]),
            download_name=item["name"],
            conditional=True,
            max_age=0,
        )
    except chat_artifacts.ChatArtifactError as exc:
        return _error(str(exc), 404)


@bp.route("/api/artifacts/<chat_id>/<artifact_id>", methods=["DELETE"])
@login_required
def artifact_delete(chat_id, artifact_id):
    denied = _forbidden()
    if denied:
        return denied
    try:
        before = chat_artifacts.storage_usage(current_user.id)
        chat_artifacts.remove(current_user.id, chat_id, artifact_id)
        freed = max(0, before - chat_artifacts.storage_usage(current_user.id))
        return jsonify(deleted=True, freed_bytes=freed)
    except chat_artifacts.ChatArtifactError as exc:
        return _error(str(exc), 404)


@bp.route("/api/artifacts/<chat_id>", methods=["DELETE"])
@login_required
def artifact_delete_chat(chat_id):
    denied = _forbidden()
    if denied:
        return denied
    try:
        chat_id = chat_artifacts.validate_chat_id(chat_id)
        before = chat_artifacts.storage_usage(current_user.id)
        # Files may be dropped while the conversation stays saved; its
        # messages then reference artifacts that are no longer available.
        chat_artifacts.remove_chat(current_user.id, chat_id)
        freed = max(0, before - chat_artifacts.storage_usage(current_user.id))
        return jsonify(deleted=True, freed_bytes=freed)
    except chat_artifacts.ChatArtifactError as exc:
        return _error(str(exc))


@bp.route("/artifacts/backend/<token>")
def artifact_backend_download(token):
    try:
        user_id, chat_id, artifact_id = chat_artifacts.parse_backend_reference(token)
        item, path = chat_artifacts.metadata(user_id, chat_id, artifact_id)
        return send_file(
            path,
            mimetype=item["mime_type"],
            as_attachment=not _inline_safe(item["mime_type"]),
            download_name=item["name"],
            conditional=True,
            max_age=0,
        )
    except chat_artifacts.ChatArtifactError:
        return _error("artifact not found", 404)


@bp.route("/api/tools")
@login_required
def tools():
    denied = _forbidden()
    if denied:
        return denied
    if not _llm():
        return _error("no LLM is configured for the chat", 404)
    try:
        scope = _scope_servers(current_user, _requested_server_ids(request.args.get("servers")))
    except ChatError as exc:
        return _error(str(exc))
    entries, errors, incomplete = _user_tools(current_user, scope, refresh=request.args.get("refresh") == "1")
    servers_by_id = {server.id: server for server in scope}
    known = {**entries, **_builtin_tools()}
    return jsonify(
        tools=[
            {"name": alias, "description": t["description"], **_tool_meta(t, servers_by_id)}
            for alias, t in known.items()
        ],
        servers=[server.id for server in scope],
        note=_tools_note(errors, incomplete),
    )


@bp.route("/api/context", methods=["POST"])
@login_required
@limiter.limit(lambda: current_app.config.get("CHAT_TOOL_RATE_LIMIT", "120 per minute"))
def context():
    denied = _forbidden()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    llm, failed = _requested_llm(body)
    if failed:
        return failed
    try:
        raw = body.get("messages")
        messages = [] if raw == [] else _clean_messages(raw)
        scope = _scope_servers(current_user, _requested_server_ids(body.get("servers")))
        skills_prompt = _skills_prompt(body)
    except ChatError as exc:
        return _error(str(exc))
    entries, errors, incomplete = _user_tools(current_user, scope)
    system = current_app.config.get("CHAT_SYSTEM_PROMPT") or DEFAULT_SYSTEM_PROMPT
    try:
        _chat_id, artifacts = _requested_artifacts(body)
    except (ChatError, chat_artifacts.ChatArtifactError) as exc:
        return _error(str(exc))
    messages, _images = _inline_attachments(messages, llm, _chat_id)
    system += _servers_prompt(scope, entries, errors) + _artifact_prompt(artifacts) + _chat_files_prompt(scope, _chat_id) + skills_prompt
    budget = _input_budget(llm)
    builtin_tools = _llm_tools(_builtin_tools())
    tools, left_out = _llm_tools(entries), []
    if budget is not None and entries:
        # what /complete sends before it asks the model to pick servers
        tools, _sent, left_out, _compacted = chat_context.plan_tools(
            entries, max(0, _tools_budget(budget, system, messages) - _estimate_tokens(builtin_tools))
        )
    tools = [*tools, *builtin_tools]
    used = _fixed_context_tokens(system, tools) + sum(_estimate_tokens(m) for m in messages)
    return jsonify(used=used, limit=budget, note=_tools_note(errors, incomplete),
                   tools_selected=bool(left_out))


def _complete_data(user, body, allow_api=False):
    """One chat step, reused by the browser chat and /api/v1/chat/complete.
    Returns (payload, status); payload has "error" on failure."""
    denied = _forbidden(allow_api)
    if denied:
        response, status = denied
        return {"error": response.get_json()["error"]}, status
    llm, failed = _requested_llm(body)
    if failed:
        response, status = failed
        return {"error": response.get_json()["error"]}, status
    try:
        messages = _clean_messages(body.get("messages"))
        scope = _scope_servers(user, _requested_server_ids(body.get("servers")))
        reasoning_fields = _reasoning_payload(llm, body.get("reasoning"))
        skills_prompt = _skills_prompt(body)
    except ChatError as exc:
        return _err(str(exc))

    # Talk without the unavailable servers rather than not at all; say why.
    entries, errors, incomplete = _user_tools(user, scope)
    tools_note = _tools_note(errors, incomplete)

    system = current_app.config.get("CHAT_SYSTEM_PROMPT") or DEFAULT_SYSTEM_PROMPT
    try:
        _chat_id, artifacts = _requested_artifacts(body)
    except (ChatError, chat_artifacts.ChatArtifactError) as exc:
        return _err(str(exc))
    messages, image_parts = _inline_attachments(messages, llm, _chat_id)
    system += _servers_prompt(scope, entries, errors) + _artifact_prompt(artifacts) + _chat_files_prompt(scope, _chat_id) + skills_prompt
    payload = {"model": llm["model"], "stream": False, **reasoning_fields}
    if llm.get("max_output_tokens"):
        payload["max_tokens"] = llm["max_output_tokens"]
    budget = _input_budget(llm)
    timeout = float(current_app.config.get("CHAT_LLM_TIMEOUT", 100))
    usage = {}
    request_started = time.monotonic()
    try:
        routed = _requested_server_ids(body.get("tool_servers"))
        tools, tool_servers, left_out = _plan_request_tools(
            llm, entries, scope, messages, system, budget, routed, usage, timeout,
            extra_tools=_llm_tools(_builtin_tools()),
        )
    except ChatError as exc:
        return _err(str(exc))
    if tools:
        payload["tools"] = tools
    if left_out and routed is None:
        offered = ", ".join(_server_label(scope, sid) for sid in tool_servers)
        if offered:
            scope_note = _("The model's context window is too small for the tools of all your MCP servers, "
                           "so this message only offers the tools of: %(servers)s.", servers=offered)
        else:
            scope_note = _("The model's context window is too small for the tools of all your MCP servers "
                           "and none of them seemed needed for this message.")
        tools_note = f"{tools_note} {scope_note}" if tools_note else scope_note
    fixed = _fixed_context_tokens(system, payload.get("tools") or [])
    completed_calls = _completed_tool_signatures(messages)
    try:
        for attempt in (1, 2):
            if budget is None:
                sent, dropped, shortened = messages, 0, 0
            else:
                sent, dropped, shortened = _fit_messages(messages, fixed, budget)
            sent = _attach_images(sent, image_parts)
            payload["messages"] = [{"role": "system", "content": system}, *sent]
            try:
                answer = _llm_request(llm, payload, max(1.0, timeout - (time.monotonic() - request_started)))
                chat_context.add_usage(usage, answer)
                break
            except ContextOverflow as exc:
                if attempt == 2:
                    raise
                # Our estimate was too low for this text: scale it by what the
                # server counted (or cut a third) and try once more.
                estimate = fixed + sum(_estimate_tokens(m) for m in sent)
                answer_room = llm.get("max_output_tokens") or 0
                if exc.used and exc.limit and exc.used > 0:
                    budget = int(estimate * (exc.limit - answer_room) / exc.used * CONTEXT_SAFETY)
                else:
                    budget = int(estimate * 0.66)
                logger.info("chat: context overflow (%s/%s tokens), retrying with a budget of %s", exc.used, exc.limit, budget)
        choice = (answer.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        content = message.get("content") if isinstance(message.get("content"), str) else ""
        reasoning = message.get("reasoning_content") if isinstance(message.get("reasoning_content"), str) else ""
        calls = _clean_tool_calls(message.get("tool_calls") or [])
        if calls and all(_tool_call_signature(call) in completed_calls for call in calls):
            repeated_names = {call["function"]["name"] for call in calls}
            retry_messages = [
                *sent,
                {"role": "assistant", "content": content, "tool_calls": calls},
                *[
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": (
                            "An identical tool call already ran in this turn and its result is present "
                            "above. Use that result to answer; do not repeat the call."
                        ),
                    }
                    for call in calls
                ],
            ]
            retry_payload = dict(payload)
            retry_tools = [
                tool for tool in retry_payload.get("tools", [])
                if tool["function"]["name"] not in repeated_names
            ]
            if retry_tools:
                retry_payload["tools"] = retry_tools
            else:
                retry_payload.pop("tools", None)
            retry_fixed = (
                _estimate_tokens(retry_tools)
                + _estimate_tokens({"role": "system", "content": system})
            )
            if budget is None:
                retry_sent, retry_dropped, retry_shortened = retry_messages, 0, 0
            else:
                retry_sent, retry_dropped, retry_shortened = _fit_messages(
                    retry_messages, retry_fixed, budget
                )
            dropped += retry_dropped
            shortened += retry_shortened
            retry_sent = _attach_images(retry_sent, image_parts)
            retry_payload["messages"] = [{"role": "system", "content": system}, *retry_sent]
            remaining = max(1.0, min(timeout, 110.0 - (time.monotonic() - request_started)))
            answer = _llm_request(llm, retry_payload, remaining)
            chat_context.add_usage(usage, answer)
            choice = (answer.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            content = message.get("content") if isinstance(message.get("content"), str) else ""
            reasoning = message.get("reasoning_content") if isinstance(message.get("reasoning_content"), str) else ""
            calls = _clean_tool_calls(message.get("tool_calls") or [])
        # Thinking models (Qwen3.x on llama.cpp, seen with tools) sometimes put
        # the whole answer into reasoning_content and leave content empty.
        if not content.strip() and not calls and reasoning.strip():
            content, reasoning = reasoning.strip(), ""
    except ContextOverflow as exc:
        return _err(str(exc), 413)
    except (ChatError, AttributeError, TypeError, IndexError) as exc:
        return _err(str(exc) if isinstance(exc, ChatError) else "the LLM answer could not be read", 502)

    if dropped or shortened:
        parts = []
        if dropped:
            parts.append(f"{dropped} older messages were left out")
        if shortened:
            parts.append(f"{shortened} tool results were shortened")
        fit_note = " and ".join(parts) + " to fit the model's context window - start a new chat for a fresh topic."
        tools_note = f"{tools_note} {fit_note}" if tools_note else fit_note

    reply = {"role": "assistant", "content": content}
    if calls:
        reply["tool_calls"] = calls
    servers_by_id = {server.id: server for server in scope}
    known = {**entries, **_builtin_tools()}
    meta = {
        c["function"]["name"]: _tool_meta(known[c["function"]["name"]], servers_by_id)
        for c in calls
        if c["function"]["name"] in known
    }
    return {
        "message": reply,
        "content_html": _markdown_html(content),
        "tools": meta,
        "note": tools_note,
        "model": llm.get("alias") or llm["model"],
        "reasoning": reasoning[:20_000],
        "usage": _usage_with_cost(llm, usage),
        "tool_servers": tool_servers,
    }, 200


@bp.route("/api/complete", methods=["POST"])
@login_required
@limiter.limit(lambda: current_app.config.get("CHAT_RATE_LIMIT", "60 per minute"))
def complete():
    data, status = _complete_data(current_user, request.get_json(silent=True) or {})
    if "error" in data:
        return _error(data["error"], status)
    return jsonify(**data), status


@bp.route("/api/compact", methods=["POST"])
@login_required
@limiter.limit(lambda: current_app.config.get("CHAT_RATE_LIMIT", "60 per minute"))
def compact():
    """/compact: the LLM summarizes the conversation; the page replaces the
    conversation with the summary to free the context window."""
    denied = _forbidden()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    llm, failed = _requested_llm(body)
    if failed:
        return failed
    try:
        messages = _clean_messages(body.get("messages"))
        reasoning_fields = _reasoning_payload(llm, body.get("reasoning"))
    except ChatError as exc:
        return _error(str(exc))
    budget = _input_budget(llm) or 24_000
    prompt_tokens = _estimate_tokens({"role": "system", "content": chat_context.COMPACT_PROMPT})
    transcript = chat_context.compact_transcript(messages, max(1000, budget - prompt_tokens - 200))
    payload = {
        "model": llm["model"],
        "stream": False,
        **reasoning_fields,
        "messages": [
            {"role": "system", "content": chat_context.COMPACT_PROMPT},
            {"role": "user", "content": transcript},
        ],
    }
    if llm.get("max_output_tokens"):
        payload["max_tokens"] = llm["max_output_tokens"]
    usage = {}
    try:
        answer = _llm_request(llm, payload, float(current_app.config.get("CHAT_LLM_TIMEOUT", 100)))
        chat_context.add_usage(usage, answer)
        message = ((answer.get("choices") or [{}])[0].get("message")) or {}
        summary = message.get("content") if isinstance(message.get("content"), str) else ""
        if not summary.strip() and isinstance(message.get("reasoning_content"), str):
            summary = message["reasoning_content"]
    except ContextOverflow as exc:
        return _error(str(exc), 413)
    except ChatError as exc:
        return _error(str(exc), 502)
    except (AttributeError, TypeError, IndexError):
        return _error("the LLM answer could not be read", 502)
    summary = summary.strip()
    if not summary:
        return _error("the LLM returned an empty summary", 502)
    return jsonify(summary=summary, content_html=_markdown_html(summary),
                   usage=_usage_with_cost(llm, usage), compacted=len(messages))


def _artifact_view(item, chat_id):
    return {
        **item,
        "url": url_for("chat.artifact_download", chat_id=chat_id, artifact_id=item["id"]),
    }


_AUDIO_EXTENSIONS = {
    "audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/ogg": ".ogg", "audio/opus": ".opus",
    "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/flac": ".flac", "audio/x-flac": ".flac",
    "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/aac": ".aac", "audio/webm": ".weba",
}


# Types a browser may render inline from our origin. SVG and HTML are missing
# on purpose: they can run script when opened directly, so they are downloads.
_INLINE_SAFE_MIME = {
    "image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp",
    "text/plain", "application/pdf",
    *_AUDIO_EXTENSIONS,
}


def _inline_safe(mime_type):
    return str(mime_type or "").split(";", 1)[0].strip().lower() in _INLINE_SAFE_MIME


def _result_payload(result, user_id, chat_id):
    parts = []
    artifacts = []
    for item in result.get("content") or []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text":
            parts.append(str(item.get("text", "")))
        elif kind == "resource":
            resource = item.get("resource") or {}
            if resource.get("blob"):
                artifact = chat_artifacts.from_base64(
                    user_id,
                    chat_id,
                    resource.get("uri", "resource.bin").rsplit("/", 1)[-1],
                    resource.get("mimeType"),
                    resource["blob"],
                )
                artifacts.append(artifact)
                parts.append(f"[Artifact: {artifact['name']} (artifact_id: {artifact['id']})]")
            else:
                parts.append(str(resource.get("text") or f"[resource {resource.get('uri', '')}]"))
        elif kind == "resource_link":
            parts.append(
                f"[Resource link: {item.get('name') or item.get('uri')} (uri: {item.get('uri')}) "
                "- read it with mcprack_resources_read]"
            )
        elif kind == "image" and item.get("data"):
            extension = {
                "image/jpeg": ".jpg",
                "image/webp": ".webp",
            }.get(item.get("mimeType"), ".png")
            artifact = chat_artifacts.from_base64(
                user_id,
                chat_id,
                f"mcp-image-{len(artifacts) + 1}{extension}",
                item.get("mimeType"),
                item["data"],
            )
            artifacts.append(artifact)
            parts.append(f"[Image artifact: {artifact['name']} (artifact_id: {artifact['id']})]")
        elif kind == "audio" and item.get("data"):
            mime = str(item.get("mimeType") or "").lower()
            try:
                artifact = chat_artifacts.from_base64(
                    user_id,
                    chat_id,
                    f"mcp-audio-{len(artifacts) + 1}{_AUDIO_EXTENSIONS.get(mime, '.bin')}",
                    mime,
                    item["data"],
                )
            except chat_artifacts.ChatArtifactError as exc:
                # the rest of the result still counts
                parts.append(f"[Audio content not stored: {exc}]")
                continue
            artifacts.append(artifact)
            parts.append(f"[Audio artifact: {artifact['name']} (artifact_id: {artifact['id']})]")
        else:
            parts.append(f"[{kind} content not shown]")
    if not parts and result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False))
    text = "\n".join(parts) or "(no output)"
    if len(text) > MAX_TOOL_RESULT_CHARS:
        text = text[:MAX_TOOL_RESULT_CHARS] + f"\n[... truncated, {len(text) - MAX_TOOL_RESULT_CHARS} more characters]"
    return text, artifacts


def _result_text(result):
    parts = []
    for item in result.get("content") or []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text":
            parts.append(str(item.get("text", "")))
        elif kind == "resource":
            resource = item.get("resource") or {}
            parts.append(str(resource.get("text") or f"[resource {resource.get('uri', '')}]"))
        elif kind == "resource_link":
            parts.append(f"[Resource link: {item.get('name') or item.get('uri')} (uri: {item.get('uri')})]")
        else:
            parts.append(f"[{kind} content not shown]")
    if not parts and result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False))
    text = "\n".join(parts) or "(no output)"
    if len(text) > MAX_TOOL_RESULT_CHARS:
        text = text[:MAX_TOOL_RESULT_CHARS] + f"\n[... truncated, {len(text) - MAX_TOOL_RESULT_CHARS} more characters]"
    return text


def _drop_duplicate_audio(user_id, chat_id, returned, written, text):
    """A server may both save a track and send it inline: keep the file, which
    has the real name."""
    kept = []
    for item in returned:
        twin = None
        if item["source"] == "mcp" and item["mime_type"].startswith("audio/"):
            twin = next(
                (other for other in written if chat_artifacts.same_content(user_id, chat_id, item, other)),
                None,
            )
        if twin is None:
            kept.append(item)
            continue
        text = text.replace(
            f"{item['name']} (artifact_id: {item['id']})", f"{twin['name']} (artifact_id: {twin['id']})"
        )
        with contextlib.suppress(chat_artifacts.ChatArtifactError):
            chat_artifacts.remove(user_id, chat_id, item["id"])
    return kept, text


def _run_builtin(kind, arguments, chat_id, scope):
    """(text, artifacts) for one of the chat's own tools (_builtin_tools)."""
    if not isinstance(arguments, dict):
        raise ChatError("malformed tool arguments")
    if kind.startswith("files_"):
        if chat_id is None:
            raise ChatError("a chat_id is required for the chat file tools")
        if kind == "files_list":
            items = chat_artifacts.list_for_chat(current_user.id, chat_id)
            if not items:
                return "This chat has no files yet.", []
            return "\n".join(
                f"- artifact_id={item['id']} name={item['name']} mime={item['mime_type']} "
                f"size={item['size']} source={item['source']}"
                for item in items
            ), []
        if kind == "files_read":
            limit = int(current_app.config.get("CHAT_ARTIFACT_INLINE_MAX_BYTES", 64 * 1024))
            item, text, truncated = chat_artifacts.inline_text(
                current_user.id, chat_id, str(arguments.get("artifact_id") or ""), limit
            )
            if text is None:
                return (
                    f"{item['name']} is {item['mime_type']} ({item['size']} bytes); binary content is "
                    f"not shown here. Pass artifact_id={item['id']} to a tool that accepts a file.",
                    [],
                )
            if truncated:
                text += f"\n[... shortened to {limit} bytes]"
            return text, []
        if kind == "files_write":
            content = arguments.get("content")
            if not isinstance(content, str):
                raise ChatError("content must be a string")
            name = str(arguments.get("name") or "").strip() or "agent-file.txt"
            mime_type = str(arguments.get("mime_type") or "").strip() or "text/plain"
            item = chat_artifacts.from_text(current_user.id, chat_id, name, mime_type, content)
            return f"[Artifact: {item['name']} (artifact_id: {item['id']})]", [item]
    if kind in ("resources_list", "resources_read"):
        server = _scope_server(scope, arguments.get("server"))
        url = catalog._chat_relay_url(current_user, server.id)
        timeout = catalog._proxy_request_timeout(server, current_user)
        if kind == "resources_list":
            result = probe.rpc(url, "resources/list", {}, timeout=timeout, allow_insecure=True)
            resources = [entry for entry in result.get("resources") or [] if isinstance(entry, dict)]
            if not resources:
                return f"{server.label or server.name} offers no resources.", []
            return "\n".join(
                f"- uri={entry.get('uri')} name={entry.get('name')} mime={entry.get('mimeType')}"
                for entry in resources
            ), []
        uri = str(arguments.get("uri") or "").strip()
        if not uri:
            raise ChatError("uri is required")
        result = probe.rpc(url, "resources/read", {"uri": uri}, timeout=timeout, allow_insecure=True)
        parts, artifacts = [], []
        for entry in result.get("contents") or []:
            if not isinstance(entry, dict):
                continue
            if entry.get("text") is not None:
                parts.append(str(entry["text"]))
            elif entry.get("blob"):
                name = str(entry.get("uri") or "resource.bin").rsplit("/", 1)[-1] or "resource.bin"
                item = chat_artifacts.from_base64(
                    current_user.id, chat_id, name, entry.get("mimeType"), entry["blob"]
                )
                artifacts.append(item)
                parts.append(f"[Artifact: {item['name']} (artifact_id: {item['id']})]")
        return "\n".join(parts) or "(empty resource)", artifacts
    raise ChatError("unknown chat tool")


def _resolve_tool_artifacts(arguments, user_id, chat_id, server):
    allowed = {
        item["id"]: item for item in chat_artifacts.list_for_chat(user_id, chat_id)
    }

    def resolve(value):
        if isinstance(value, str):
            reference = value
            for prefix in ("artifact://", "artifact:"):
                if reference.startswith(prefix):
                    reference = reference[len(prefix):]
                    break
            if reference in allowed:
                if server.command:
                    _item, path = chat_artifacts.metadata(user_id, chat_id, reference)
                    return str(path)
                base_url = (
                    current_app.config.get("CHAT_ARTIFACT_BACKEND_BASE_URL")
                    or current_app.config.get("PUBLIC_BASE_URL")
                    or request.host_url.rstrip("/")
                )
                return chat_artifacts.backend_reference(user_id, chat_id, reference, base_url)
        if isinstance(value, list):
            return [resolve(item) for item in value]
        if isinstance(value, dict):
            return {key: resolve(item) for key, item in value.items()}
        return value

    return resolve(arguments)


def _tool_data(user, body, allow_api=False):
    """One tool call, reused by the browser chat and /api/v1/chat/tool.
    Returns (payload, status); payload has "error" on failure."""
    denied = _forbidden(allow_api)
    if denied:
        response, status = denied
        return {"error": response.get_json()["error"]}, status
    if not _llm():
        return _err("no LLM is configured for the chat", 404)
    alias, arguments = body.get("name"), body.get("arguments", "{}")
    always_approve = body.get("always_approve", False)
    if not isinstance(always_approve, bool):
        return _err("always_approve must be a boolean")
    if always_approve and current_app.config.get("DEMO_MODE"):
        return _err("persistent tool approvals are disabled in demo mode", 403)
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments or "{}")
        except ValueError:
            return _err("the tool arguments are not valid JSON")
    if not isinstance(alias, str) or not isinstance(arguments, dict):
        return _err("malformed tool call")
    try:
        scope = _scope_servers(user, _requested_server_ids(body.get("servers")))
    except ChatError as exc:
        return _err(str(exc))
    # The tool limit only bounds what is offered to the model; whatever the
    # caller's scope lists may run, so a tool cut off by the limit still works.
    builtin = _builtin_tools().get(alias)
    if builtin is not None:
        entry, server = builtin, None
    else:
        entries, _errors, _incomplete = _user_tools(user, scope, cap=False)
        if alias not in entries:
            entries, errors, _incomplete = _user_tools(user, scope, refresh=True, cap=False)
        if alias not in entries:
            for server in scope:
                if server.name in errors and alias.startswith(_ALIAS_UNSAFE.sub("_", server.name) + "_"):
                    return _err(f"MCP server '{server.label or server.name}' is not answering right now: {errors[server.name]}")
            return _err("this tool is not available to you")
        entry = entries[alias]
        server = next(server for server in scope if server.id == entry["server_id"])
    try:
        chat_id, _available_artifacts = _requested_artifacts(body)
        if chat_id is not None and server is not None:
            arguments = _resolve_tool_artifacts(
                arguments, user.id, chat_id, server
            )
    except (ChatError, chat_artifacts.ChatArtifactError) as exc:
        return _err(str(exc))
    if always_approve:
        if server is None:
            return _err("the chat file tools cannot be approved permanently")
        if entry["destructive"]:
            return _err("a destructive tool cannot be approved permanently; approve each call")
        if len(entry["name"]) > 256:
            return _err("the tool name is too long for a persistent approval")
        key = (user.id, server.id, entry["name"])
        approval = db.session.get(ChatToolApproval, key)
        if approval is None:
            approval = ChatToolApproval(user_id=user.id, server_id=server.id, tool_name=entry["name"])
            db.session.add(approval)
        approval.fingerprint = entry["fingerprint"]
        approval.created_at = datetime.now(timezone.utc)
        db.session.commit()
        audit.log_audit_event(
            "chat_tool_approval", "success", user=user, server=server,
            error_message=f"always run: {entry['name']}"[:500],
        )
    watch_files = chat_id is not None and _uses_chat_files(server)
    if watch_files:
        try:
            chat_artifacts.chat_dir(user.id, chat_id, create=True)
        except chat_artifacts.ChatArtifactError as exc:
            return _err(str(exc))
        chat_artifacts.sync_chat(user.id, chat_id)  # only what this call writes is its output
        before = chat_artifacts.file_snapshot(user.id, chat_id)
    started = time.monotonic()
    try:
        if server is None:
            text, output_artifacts = _run_builtin(entry["builtin"], arguments, chat_id, scope)
            is_error = False
        else:
            result = probe.rpc(
                catalog._chat_relay_url(user, server.id),
                "tools/call",
                {"name": entry["name"], "arguments": arguments},
                timeout=catalog._proxy_request_timeout(server, user),
                allow_insecure=True,
            )
            is_error = result.get("isError") is True
            if chat_id is None:
                text = _result_text(result)
                output_artifacts = []
            else:
                text, output_artifacts = _result_payload(result, user.id, chat_id)
    except probe.McpCallError as exc:
        is_error, text = True, f"Tool call failed: {exc}"
        output_artifacts = []
    except ChatError as exc:
        is_error, text = True, str(exc)
        output_artifacts = []
    except chat_artifacts.ChatArtifactError as exc:
        is_error, text = True, f"Tool artifact could not be stored: {exc}"
        output_artifacts = []
    if watch_files:
        try:  # also after a failed call
            chat_artifacts.adopt_new(user.id, chat_id, before)
        except (OSError, chat_artifacts.ChatArtifactError) as exc:
            current_app.logger.warning("chat files not adopted: %s", exc)
        written = chat_artifacts.sync_chat(user.id, chat_id)
        output_artifacts, text = _drop_duplicate_audio(user.id, chat_id, output_artifacts, written, text)
        output_artifacts = [*output_artifacts, *written]
        if written and chat_artifacts.storage_usage(user.id) > chat_artifacts.quota_bytes(user.id):
            text += "\n\nWarning: the user's chat file quota is exceeded. Delete files that are not needed."
    audit.log_audit_event(
        "tool_call",
        "error" if is_error else "success",
        user=user,
        server=server,
        error_message=f"chat: {entry['name']}"[:500],
        duration_ms=int((time.monotonic() - started) * 1000),
    )
    response = {"content": text, "is_error": is_error}
    if chat_id is not None:
        response["artifacts"] = [
            _artifact_view(item, chat_id) for item in output_artifacts
        ]
    if always_approve:
        response["always_approved"] = True
    return response, 200


@bp.route("/api/tool", methods=["POST"])
@login_required
@limiter.limit(lambda: current_app.config.get("CHAT_TOOL_RATE_LIMIT", "120 per minute"))
def tool():
    data, status = _tool_data(current_user, request.get_json(silent=True) or {})
    if "error" in data:
        return _error(data["error"], status)
    return jsonify(data), status


@bp.route("/api/approvals")
@login_required
def approvals():
    """The caller's "Always run" approvals, so they can be reviewed and revoked."""
    denied = _forbidden()
    if denied:
        return denied
    oldest = _approval_expiry()
    rows = ChatToolApproval.query.filter_by(user_id=current_user.id).all()
    items = []
    for row in sorted(rows, key=lambda r: (r.server.name if r.server else "", r.tool_name)):
        created = _aware(row.created_at)
        items.append({
            "server_id": row.server_id,
            "server": (row.server.label or row.server.name) if row.server else str(row.server_id),
            "tool_name": row.tool_name,
            "created_at": created.isoformat() if created else None,
            "expires_at": (created + timedelta(days=int(current_app.config.get("CHAT_TOOL_APPROVAL_DAYS", 90))))
            .isoformat() if created and oldest is not None else None,
            "expired": oldest is not None and (created is None or created < oldest),
        })
    return jsonify(approvals=items)


@bp.route("/api/approvals/revoke", methods=["POST"])
@login_required
def revoke_approvals():
    """Revoke one approval ({server_id, tool_name}) or all of them ({all: true})."""
    denied = _forbidden()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    query = ChatToolApproval.query.filter_by(user_id=current_user.id)
    if body.get("all") is True:
        label = "all"
    else:
        server_id, tool_name = body.get("server_id"), body.get("tool_name")
        if isinstance(server_id, bool) or not isinstance(server_id, int) or not isinstance(tool_name, str):
            return _error("server_id (integer) and tool_name (string), or all: true, are required")
        query = query.filter_by(server_id=server_id, tool_name=tool_name)
        label = tool_name
    removed = query.delete(synchronize_session=False)
    db.session.commit()
    if removed:
        audit.log_audit_event(
            "chat_tool_approval", "success", user=current_user,
            error_message=f"revoked: {label}"[:500],
        )
    return jsonify(revoked=removed)


# --- policy-agent engine -----------------------------------------------------------------


def _agent_request(agent, method, path, payload=None, timeout=10.0):
    url = agent["base_url"] + path
    headers = {"Accept": "application/json", "Authorization": f"Bearer {agent['api_key']}"}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read(MAX_LLM_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        detail = exc.read(500).decode("utf-8", "replace")
        logger.warning("chat: policy-agent answered HTTP %s: %s", exc.code, detail)
        raise ChatError(f"policy-agent answered HTTP {exc.code}") from exc
    except (OSError, ValueError) as exc:
        logger.warning("chat: policy-agent unreachable: %s", exc)
        raise ChatError("policy-agent is not reachable or did not answer in time") from exc
    if len(raw) > MAX_LLM_RESPONSE_BYTES:
        raise ChatError("the policy-agent answer is too large")
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise ChatError("policy-agent did not answer with JSON") from exc


def _agent_model(agent):
    """POLICY_AGENT_MODEL, else the first model (tenant) the key may use."""
    if agent["model"]:
        return agent["model"]
    key = (agent["base_url"], agent["api_key"])
    hit = _agent_model_cache.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    listing = _agent_request(agent, "GET", "/models")
    models = [m.get("id") for m in listing.get("data") or [] if isinstance(m, dict) and isinstance(m.get("id"), str)]
    if not models:
        raise ChatError("policy-agent offers no model (tenant) for the configured key")
    _agent_model_cache[key] = (time.monotonic() + 300, models[0])
    return models[0]


@bp.route("/api/agent", methods=["POST"])
@login_required
@limiter.limit(lambda: current_app.config.get("CHAT_RATE_LIMIT", "60 per minute"))
def agent():
    denied = _forbidden()
    if denied:
        return denied
    settings = _policy_agent()
    if not settings:
        return _error("policy-agent is not configured for the chat", 404)
    body = request.get_json(silent=True) or {}
    try:
        cleaned = _clean_messages(body.get("messages"))
    except ChatError as exc:
        return _error(str(exc))
    # policy-agent takes user/assistant text only and ends on a user message
    messages = [
        {"role": m["role"], "content": m["content"]}
        for m in cleaned
        if m["role"] in ("user", "assistant") and m["content"].strip()
    ][-AGENT_MAX_MESSAGES:]
    while messages and sum(len(m["content"]) for m in messages) > AGENT_MAX_CHARS:
        messages.pop(0)
    if not messages or messages[-1]["role"] != "user":
        return _error("the last message must be a non-empty user message")

    started = time.monotonic()
    try:
        model = _agent_model(settings)
        answer = _agent_request(
            settings, "POST", "/chat/completions", {"model": model, "messages": messages, "stream": False},
            timeout=float(current_app.config.get("CHAT_POLICY_AGENT_TIMEOUT", 110)),
        )
        message = ((answer.get("choices") or [{}])[0]).get("message") or {}
        content = message.get("content") if isinstance(message.get("content"), str) else ""
    except ChatError as exc:
        return _error(str(exc), 502)
    except (AttributeError, TypeError, IndexError):
        return _error("the policy-agent answer could not be read", 502)
    audit.log_audit_event(
        "tool_call", "success", user=current_user, server_name=settings["title"][:150],
        error_message=f"chat: policy-agent {model}"[:500],
        duration_ms=int((time.monotonic() - started) * 1000),
    )
    content = content or "(no answer)"
    return jsonify(message={"role": "assistant", "content": content}, content_html=_markdown_html(content),
                   model=model)


@bp.route("/api/render", methods=["POST"])
@login_required
@limiter.limit(lambda: current_app.config.get("CHAT_RENDER_RATE_LIMIT", "60 per minute"))
def render_markdown():
    """Render stored assistant replies again (the page keeps text, never HTML, in sessionStorage)."""
    denied = _forbidden()
    if denied:
        return denied
    texts = (request.get_json(silent=True) or {}).get("texts")
    if not isinstance(texts, list) or len(texts) > MAX_RENDER_ITEMS:
        return _error("texts must be a list of at most %d strings" % MAX_RENDER_ITEMS)
    if not all(isinstance(t, str) and len(t) <= MAX_MESSAGE_CHARS for t in texts):
        return _error("texts must be a list of strings")
    if sum(len(t) for t in texts) > MAX_TOTAL_CHARS:
        return _error("too much text")
    return jsonify(html=[_markdown_html(t) for t in texts])


# --- presets -----------------------------------------------------------------------------


def _visible_presets(user):
    shared = db.session.query(ChatPresetShare.preset_id).filter(ChatPresetShare.user_id == user.id)
    return (
        ChatPreset.query.filter(
            or_(
                ChatPreset.owner_id == user.id,
                ChatPreset.scope == "all",
                (ChatPreset.scope == "users") & ChatPreset.id.in_(shared),
            )
        )
        .order_by(ChatPreset.name)
        .all()
    )


def _can_edit(preset, user):
    return preset.owner_id == user.id or (bool(user.is_admin) and preset.scope == "all")


def _preset_view(preset, user, available_ids, names=None):
    ids = preset.server_ids
    usable = [server_id for server_id in ids if server_id in available_ids]
    view = {
        "id": preset.id,
        "name": preset.name,
        "scope": preset.scope,
        "owner": preset.owner.username if preset.owner else None,
        "mine": preset.owner_id == user.id,
        "editable": _can_edit(preset, user),
        "server_ids": usable,
        # servers of a shared preset the viewer may not use: only a count,
        # never their names
        "unavailable": len(ids) - len(usable),
        # the preset as its own aggregate MCP endpoint (the servers of the
        # group the viewer may use) for Claude, Cline or an agent; Bearer form,
        # so no secret is put into the page
        "aggregate_url": catalog._aggregate_relay_url(user, bearer=True, preset_id=preset.id),
        # the same with the signed per-user token in the path, for a client
        # that cannot send a Bearer header (with OAuth on it is the Bearer URL)
        "aggregate_url_signed": catalog._aggregate_relay_url(user, preset_id=preset.id),
    }
    if names is not None:
        view["server_names"] = [names[server_id] for server_id in usable if server_id in names]
    if view["editable"]:
        view["shared_with"] = sorted(share.user.username for share in preset.shares if share.user)
    return view


def _presets_payload(user):
    servers = catalog._available_servers(user)
    available = {server.id for server in servers}
    names = {server.id: server.label or server.name for server in servers}
    return [_preset_view(preset, user, available, names) for preset in _visible_presets(user)]


def _one_preset_view(preset, user):
    servers = catalog._available_servers(user)
    return _preset_view(
        preset, user, {server.id for server in servers},
        {server.id: server.label or server.name for server in servers},
    )


def _preset_from_body(body, user, preset=None):
    """Validate name/scope/server_ids/share_with. Returns a dict or raises ChatError."""
    name = body.get("name", preset.name if preset else None)
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
        raise ChatError("a preset needs a name of 1 to 100 characters")
    name = name.strip()
    scope = body.get("scope", preset.scope if preset else "private")
    if scope not in ChatPreset.SCOPES:
        raise ChatError("scope must be private, users or all")
    if scope == "all" and not user.is_admin:
        raise ChatError("only an administrator can share a preset with everybody")

    raw_ids = body.get("server_ids", preset.server_ids if preset else None)
    if not isinstance(raw_ids, list) or not raw_ids or len(raw_ids) > MAX_PRESET_SERVERS:
        raise ChatError(f"a preset needs 1 to {MAX_PRESET_SERVERS} servers")
    try:
        server_ids = sorted({int(item) for item in raw_ids})
    except (TypeError, ValueError) as exc:
        raise ChatError("malformed server list") from exc
    # a user's own group can only contain servers they subscribe to; a
    # predefined group (scope "all", administrators only) may also name servers
    # that are not subscribed - they are shown as inactive for those users
    if scope == "all":
        available = {server.id for server in catalog._available_servers(user)}
    else:
        available = {server.id for server in catalog._selected_enabled_allowed_servers(user)}
    if preset is not None:
        # an editor keeps servers already in the preset even when they
        # themselves do not subscribe to them (an administrator's "all" preset)
        available |= set(preset.server_ids)
    if not set(server_ids) <= available:
        raise ChatError("a group can only contain servers you subscribe to")

    usernames = body.get("share_with", None)
    share_users = []
    if scope == "users":
        if usernames is None and preset is not None:
            share_users = [share.user for share in preset.shares if share.user]
        else:
            if not isinstance(usernames, list) or len(usernames) > MAX_PRESET_SHARES:
                raise ChatError(f"share_with must list at most {MAX_PRESET_SHARES} user names")
            wanted = {u.strip() for u in usernames if isinstance(u, str) and u.strip()}
            wanted.discard(user.username)
            share_users = User.query.filter(User.username.in_(wanted)).all() if wanted else []
            unknown = wanted - {u.username for u in share_users}
            if unknown:
                raise ChatError("unknown user: " + ", ".join(sorted(unknown))[:200])
        if not share_users:
            raise ChatError("name at least one user to share the preset with")
    return {"name": name, "scope": scope, "server_ids": server_ids, "share_users": share_users}


def _apply(preset, data):
    preset.name = data["name"]
    preset.scope = data["scope"]
    # change only the difference: replacing the collections would delete and
    # re-insert rows with the same primary key in one flush
    wanted_servers = set(data["server_ids"])
    for entry in [e for e in preset.entries if e.server_id not in wanted_servers]:
        preset.entries.remove(entry)
    for server_id in sorted(wanted_servers - {e.server_id for e in preset.entries}):
        preset.entries.append(ChatPresetServer(server_id=server_id))
    wanted_users = {u.id for u in data["share_users"]}
    for share in [s for s in preset.shares if s.user_id not in wanted_users]:
        preset.shares.remove(share)
    for user_id in sorted(wanted_users - {s.user_id for s in preset.shares}):
        preset.shares.append(ChatPresetShare(user_id=user_id))


def _preset_audit_message(verb, preset):
    return (
        f"{verb} chat preset '{preset.name}' ({preset.scope}, {len(preset.entries)} servers"
        + (f", shared with {len(preset.shares)} users" if preset.scope == "users" else "")
        + ")"
    )[:500]


def _log_preset_change(message):
    audit.log_audit_event("chat_preset_change", "success", user=current_user, error_message=message)


def _audit_preset(verb, preset):
    _log_preset_change(_preset_audit_message(verb, preset))


@bp.route("/api/presets", methods=["GET", "POST"])
@login_required
def presets():
    denied = _session_only()
    if denied:
        return denied
    if request.method == "GET":
        return jsonify(presets=_presets_payload(current_user))
    if ChatPreset.query.filter_by(owner_id=current_user.id).count() >= MAX_PRESETS_PER_USER:
        return _error(f"you can keep at most {MAX_PRESETS_PER_USER} presets")
    try:
        data = _preset_from_body(request.get_json(silent=True) or {}, current_user)
    except ChatError as exc:
        return _error(str(exc))
    if ChatPreset.query.filter_by(owner_id=current_user.id, name=data["name"]).first():
        return _error("you already have a preset with this name", 409)
    preset = ChatPreset(owner_id=current_user.id)
    _apply(preset, data)
    db.session.add(preset)
    db.session.commit()
    _audit_preset("created", preset)
    return jsonify(preset=_one_preset_view(preset, current_user)), 201


@bp.route("/api/presets/<int:preset_id>", methods=["PUT", "DELETE"])
@login_required
def preset(preset_id):
    denied = _session_only()
    if denied:
        return denied
    item = db.session.get(ChatPreset, preset_id)
    # somebody else's preset you cannot edit looks like no preset at all
    if item is None or not _can_edit(item, current_user):
        return _error("no such preset", 404)
    if request.method == "DELETE":
        _audit_preset("deleted", item)
        db.session.delete(item)
        db.session.commit()
        return jsonify(deleted=preset_id)
    try:
        data = _preset_from_body(request.get_json(silent=True) or {}, current_user, preset=item)
    except ChatError as exc:
        return _error(str(exc))
    if data["scope"] == "all" and item.scope != "all" and not current_user.is_admin:
        return _error("only an administrator can share a preset with everybody")
    clash = ChatPreset.query.filter(
        ChatPreset.owner_id == item.owner_id, ChatPreset.name == data["name"], ChatPreset.id != item.id
    ).first()
    if clash:
        return _error("a preset with this name already exists", 409)
    _apply(item, data)
    db.session.commit()
    _audit_preset("updated", item)
    return jsonify(preset=_one_preset_view(item, current_user))


def _editable_preset(ref):
    """The group `ref` when the current user may edit it, else None."""
    item = db.session.get(ChatPreset, ref) if type(ref) is int else None
    return item if item is not None and _can_edit(item, current_user) else None


@login_required
def preset_move():
    """Move or copy one server between groups (drag & drop on /groups).

    Body: `server_id`, `from` (group id or null), `to` (group id or null) or
    `new_name` (a new private group), `copy` and `delete_empty`. It works on
    the stored member lists, so servers of a group the viewer cannot see stay
    in it, and it changes both groups in one transaction or neither."""
    denied = _session_only()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    server_id, new_name = body.get("server_id"), body.get("new_name")
    source_ref, target_ref = body.get("from"), body.get("to")
    if type(server_id) is not int:
        return _error("malformed server id")
    if target_ref is not None and new_name is not None:
        return _error("name either a target group or a new one")
    if body.get("copy"):
        source_ref = None  # copying leaves the source alone, also a read-only one
    if source_ref is None and target_ref is None and new_name is None:
        return _error("nothing to do")
    if source_ref == target_ref and source_ref is not None:
        return _error("the server is in this group already")

    source = target = data = None
    if source_ref is not None:
        source = _editable_preset(source_ref)
        if source is None:
            return _error("no such preset", 404)
        if server_id not in source.server_ids:
            return _error("the server is not in this group")
    emptied = source is not None and len(source.server_ids) == 1

    # validate everything before the first change
    try:
        if target_ref is not None:
            target = _editable_preset(target_ref)
            if target is None:
                return _error("no such preset", 404)
            if server_id not in target.server_ids:
                data = _preset_from_body(
                    {"server_ids": target.server_ids + [server_id]}, current_user, preset=target
                )
        elif new_name is not None:
            if ChatPreset.query.filter_by(owner_id=current_user.id).count() >= MAX_PRESETS_PER_USER:
                return _error(f"you can keep at most {MAX_PRESETS_PER_USER} presets")
            data = _preset_from_body({"name": new_name, "server_ids": [server_id]}, current_user)
            if ChatPreset.query.filter_by(owner_id=current_user.id, name=data["name"]).first():
                return _error("you already have a preset with this name", 409)
    except ChatError as exc:
        return _error(str(exc))
    if emptied and not body.get("delete_empty"):
        return jsonify(error="this is the last server of the group", empty=True), 409

    messages = []
    if new_name is not None:
        target = ChatPreset(owner_id=current_user.id)
        _apply(target, data)
        db.session.add(target)
        messages.append(_preset_audit_message("created", target))
    elif data is not None:
        _apply(target, data)
        messages.append(_preset_audit_message("updated", target))
    if emptied:
        messages.append(_preset_audit_message("deleted", source))
        db.session.delete(source)
    elif source is not None:
        for entry in [e for e in source.entries if e.server_id == server_id]:
            source.entries.remove(entry)
        messages.append(_preset_audit_message("updated", source))
    db.session.commit()
    for message in messages:
        _log_preset_change(message)
    return jsonify(group=target.id if target is not None else None,
                   deleted=source_ref if emptied else None)
