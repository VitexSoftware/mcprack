"""Web chat with the recommended LLM, using the caller's MCP servers as tools.

The browser keeps the conversation; the server is stateless per request:

- ``POST /chat/api/complete`` - the conversation so far goes to the LLM
  advertised by RECOMMENDED_LLM_* (OpenAI-compatible ``/chat/completions``),
  together with the tools of the caller's own aggregate endpoint. The answer is
  either text or tool calls. The system prompt is added here, never taken from
  the browser, and the LLM key never leaves the server.
- ``POST /chat/api/tool`` - after the user approved a tool call in the page,
  it is executed through the caller's aggregate relay (path-token URL on
  PUBLIC_BASE_URL), i.e. through ``_serve_user_proxy_mcp`` with the usual
  selection, ACL and credential handling - exactly what Cline or Claude Code
  would get. Nothing runs on the mcprack host itself: no shell, no files.

Like Cline, a tool call is shown to the user first; tools annotated
``readOnlyHint`` may be approved automatically when the user ticks that box.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request

from flask import Blueprint, current_app, g, jsonify, render_template, request
from flask_login import current_user, login_required

from . import audit, catalog, probe
from .config_formats import recommended_llm
from .extensions import limiter

bp = Blueprint("chat", __name__, url_prefix="/chat")
logger = logging.getLogger(__name__)

DEFAULT_SYSTEM_PROMPT = (
    "You are an assistant inside mcprack, a catalog of MCP servers. The tools you can call are the "
    "MCP servers this user selected in mcprack. Use them when they help to answer; the user approves "
    "each call. Say plainly when a tool failed or you do not know. Answer in the user's language."
)
MAX_MESSAGES = 200
MAX_MESSAGE_CHARS = 100_000
MAX_TOTAL_CHARS = 600_000
MAX_TOOLS = 128
MAX_TOOL_RESULT_CHARS = 30_000
MAX_LLM_RESPONSE_BYTES = 4 * 1024 * 1024
TOOLS_TTL_SECONDS = 120
_ALIAS_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")

_tools_cache: dict = {}
_tools_lock = threading.Lock()


class ChatError(RuntimeError):
    """Shown to the user as is - keep the message free of secrets."""


def _llm():
    if not current_app.config.get("CHAT_ENABLED", True):
        return None
    return recommended_llm(current_app.config)


def _forbidden():
    """None when the caller may chat, else the error response (403).

    The chat is for an interactive browser session only. api_auth's
    request_loader also logs in a Bearer credential (API token, OAuth token,
    internal grant) on every route; such a caller must use the MCP relay with
    its proper scope (proxy:access) instead of driving tools through here."""
    if getattr(g, "api_token", None) is not None:
        return _error("the chat is available to signed-in browser sessions only", 403)
    if getattr(current_user, "chat_allowed", True):
        return None
    return _error("the chat is not enabled for your account - ask an administrator", 403)


def _aggregate_url(user):
    # The signed path-token URL, never the tokenless bearer one: the chat acts
    # as this user without holding an API token.
    token = catalog._make_composition_token(user)
    return catalog._external_proxy_url("catalog.user_proxy_mcp_aggregate", token=token)


def _mcp(user, method, params=None, timeout=None):
    # The target is this mcprack's own PUBLIC_BASE_URL - the same self-call
    # the composition makes - so plain http there is the operator's choice.
    return probe.rpc(
        _aggregate_url(user),
        method,
        params,
        timeout=timeout or float(current_app.config.get("CHAT_TOOL_TIMEOUT", 90)),
        allow_insecure=True,
    )


def _alias(name, taken):
    """An OpenAI function name (^[A-Za-z0-9_-]{1,64}$) for an MCP tool name."""
    base = _ALIAS_UNSAFE.sub("_", name)[:64] or "tool"
    alias, n = base, 1
    while alias in taken:
        n += 1
        alias = f"{base[: 64 - len(str(n)) - 1]}_{n}"
    return alias


def _fetch_tools(user):
    tools, cursor = [], None
    for _page in range(10):
        result = _mcp(user, "tools/list", {"cursor": cursor} if cursor else {}, timeout=60)
        tools.extend(t for t in result.get("tools") or [] if isinstance(t, dict) and isinstance(t.get("name"), str))
        cursor = result.get("nextCursor")
        if not cursor or len(tools) >= MAX_TOOLS:
            break
    entries, taken = {}, set()
    for tool in tools[:MAX_TOOLS]:
        alias = _alias(tool["name"], taken)
        taken.add(alias)
        annotations = tool.get("annotations") if isinstance(tool.get("annotations"), dict) else {}
        schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {}
        entries[alias] = {
            "name": tool["name"],
            "title": str(tool.get("title") or annotations.get("title") or tool["name"])[:200],
            "description": str(tool.get("description") or "")[:1024],
            "schema": schema or {"type": "object", "properties": {}},
            "read_only": annotations.get("readOnlyHint") is True,
        }
    return entries


def _user_tools(user, refresh=False):
    """alias -> tool info for `user`, cached briefly per (user, token version,
    selected servers) so every chat turn does not cold-list the aggregate."""
    selected = tuple(sorted(server.id for server in catalog._selected_enabled_allowed_servers(user)))
    if not selected:
        return {}
    key = (user.id, user.token_version or 0, selected)
    now = time.monotonic()
    with _tools_lock:
        hit = _tools_cache.get(key)
        if hit and not refresh and hit[0] > now:
            return hit[1]
    entries = _fetch_tools(user)
    with _tools_lock:
        for stale in [k for k in _tools_cache if k[0] == user.id]:
            del _tools_cache[stale]
        _tools_cache[key] = (now + TOOLS_TTL_SECONDS, entries)
    return entries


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
            cleaned.append({"role": "user", "content": content})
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


def _llm_request(llm, payload, timeout):
    """POST /chat/completions on the LLM. Returns the decoded JSON."""
    url = llm["base_url"].rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if llm.get("api_key") and llm["api_key"] != "none":
        headers["Authorization"] = f"Bearer {llm['api_key']}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read(MAX_LLM_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        detail = exc.read(500).decode("utf-8", "replace")
        logger.warning("chat: LLM answered HTTP %s: %s", exc.code, detail)
        raise ChatError(f"the LLM answered HTTP {exc.code}") from exc
    except (OSError, ValueError) as exc:
        logger.warning("chat: LLM unreachable: %s", exc)
        raise ChatError("the LLM is not reachable or did not answer in time") from exc
    if len(raw) > MAX_LLM_RESPONSE_BYTES:
        raise ChatError("the LLM answer is too large")
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise ChatError("the LLM did not answer with JSON") from exc


def _error(message, status=400):
    return jsonify(error=message), status


@bp.route("/")
@login_required
def index():
    llm = _llm()
    if getattr(g, "api_token", None) is not None or not current_user.chat_allowed:
        return render_template("chat.html", llm=None, chat_denied=True, has_servers=False), 403
    return render_template("chat.html", llm=llm, has_servers=bool(catalog._selected_enabled_allowed_servers(current_user)))


@bp.route("/api/tools")
@login_required
def tools():
    denied = _forbidden()
    if denied:
        return denied
    if not _llm():
        return _error("no LLM is configured for the chat", 404)
    try:
        entries = _user_tools(current_user, refresh=request.args.get("refresh") == "1")
    except probe.McpCallError as exc:
        return _error(f"could not list your MCP tools: {exc}", 502)
    return jsonify(
        tools=[
            {"name": alias, "title": t["title"], "description": t["description"], "read_only": t["read_only"]}
            for alias, t in entries.items()
        ]
    )


@bp.route("/api/complete", methods=["POST"])
@login_required
@limiter.limit(lambda: current_app.config.get("CHAT_RATE_LIMIT", "60 per minute"))
def complete():
    denied = _forbidden()
    if denied:
        return denied
    llm = _llm()
    if not llm:
        return _error("no LLM is configured for the chat", 404)
    body = request.get_json(silent=True) or {}
    try:
        messages = _clean_messages(body.get("messages"))
    except ChatError as exc:
        return _error(str(exc))

    try:
        entries = _user_tools(current_user)
        tools_note = None
    except probe.McpCallError as exc:
        # Talk without tools rather than not at all; say why.
        entries, tools_note = {}, f"MCP tools are unavailable right now: {exc}"

    system = current_app.config.get("CHAT_SYSTEM_PROMPT") or DEFAULT_SYSTEM_PROMPT
    payload = {"model": llm["model"], "messages": [{"role": "system", "content": system}, *messages], "stream": False}
    if entries:
        payload["tools"] = [
            {"type": "function", "function": {"name": alias, "description": t["description"], "parameters": t["schema"]}}
            for alias, t in entries.items()
        ]
    try:
        answer = _llm_request(llm, payload, float(current_app.config.get("CHAT_LLM_TIMEOUT", 100)))
        choice = (answer.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        content = message.get("content") if isinstance(message.get("content"), str) else ""
        reasoning = message.get("reasoning_content") if isinstance(message.get("reasoning_content"), str) else ""
        calls = _clean_tool_calls(message.get("tool_calls") or [])
        # Thinking models (Qwen3.x on llama.cpp, seen with tools) sometimes put
        # the whole answer into reasoning_content and leave content empty.
        if not content.strip() and not calls and reasoning.strip():
            content, reasoning = reasoning.strip(), ""
    except (ChatError, AttributeError, TypeError, IndexError) as exc:
        return _error(str(exc) if isinstance(exc, ChatError) else "the LLM answer could not be read", 502)

    reply = {"role": "assistant", "content": content}
    if calls:
        reply["tool_calls"] = calls
    meta = {
        c["function"]["name"]: {
            "title": entries[c["function"]["name"]]["title"],
            "read_only": entries[c["function"]["name"]]["read_only"],
        }
        for c in calls
        if c["function"]["name"] in entries
    }
    return jsonify(message=reply, tools=meta, note=tools_note, model=llm["model"], reasoning=reasoning[:20_000])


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
        else:
            parts.append(f"[{kind} content not shown]")
    if not parts and result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False))
    text = "\n".join(parts) or "(no output)"
    if len(text) > MAX_TOOL_RESULT_CHARS:
        text = text[:MAX_TOOL_RESULT_CHARS] + f"\n[... truncated, {len(text) - MAX_TOOL_RESULT_CHARS} more characters]"
    return text


@bp.route("/api/tool", methods=["POST"])
@login_required
@limiter.limit(lambda: current_app.config.get("CHAT_TOOL_RATE_LIMIT", "120 per minute"))
def tool():
    denied = _forbidden()
    if denied:
        return denied
    if not _llm():
        return _error("no LLM is configured for the chat", 404)
    body = request.get_json(silent=True) or {}
    alias, arguments = body.get("name"), body.get("arguments", "{}")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments or "{}")
        except ValueError:
            return _error("the tool arguments are not valid JSON")
    if not isinstance(alias, str) or not isinstance(arguments, dict):
        return _error("malformed tool call")
    try:
        entries = _user_tools(current_user)
        if alias not in entries:
            entries = _user_tools(current_user, refresh=True)
    except probe.McpCallError as exc:
        return _error(f"could not list your MCP tools: {exc}", 502)
    if alias not in entries:
        return _error("this tool is not available to you")

    name = entries[alias]["name"]
    started = time.monotonic()
    try:
        result = _mcp(current_user, "tools/call", {"name": name, "arguments": arguments})
        is_error = result.get("isError") is True
        text = _result_text(result)
    except probe.McpCallError as exc:
        is_error, text = True, f"Tool call failed: {exc}"
    audit.log_audit_event(
        "tool_call",
        "error" if is_error else "success",
        user=current_user,
        error_message=f"chat: {name}"[:500],
        duration_ms=int((time.monotonic() - started) * 1000),
    )
    return jsonify(content=text, is_error=is_error)
