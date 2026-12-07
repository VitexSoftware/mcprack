"""Fitting a chat request into a small context window.

A model with a 32k window cannot take the tool definitions of a dozen MCP
servers (AbraFlexi alone brings about 90 tools). Instead of refusing the
message, the chat

1. sends every tool when they fit into their share of the input budget,
2. else sends the same tools with shortened descriptions,
3. else asks the model which servers the message needs (one short routing
   request listing only server names and tool names) and sends only those.

It also builds the `/compact` summary request and adds up token usage.
"""
from __future__ import annotations

import json
import re

CHARS_PER_TOKEN = 2.5  # same estimate as chat.CHARS_PER_TOKEN
TOOL_DESCRIPTION_CHARS = 200
PROPERTY_DESCRIPTION_CHARS = 80
ROUTER_TOOL_NAMES = 40
ROUTER_MESSAGE_CHARS = 2000
COMPACT_TOOL_RESULT_CHARS = 1500
_DROP_SCHEMA_KEYS = {"examples", "example", "$comment", "title"}
_ARRAY = re.compile(r"\[\s*(?:\d+\s*(?:,\s*\d+\s*)*)?\]")

ROUTER_PROMPT = (
    "You choose which MCP servers an assistant needs to answer the user's latest message. "
    "Each server is listed with a number, its description and its tool names. Reply with only "
    "a JSON array of the numbers of the servers needed, for example [2, 5]. Reply [] when no "
    "tool is needed. Choose few servers, but every one the message needs."
)

COMPACT_PROMPT = (
    "Summarize the conversation below so that it can continue from the summary alone. Keep "
    "facts, numbers, names, decisions, results of tool calls, file and artifact ids, and open "
    "questions or tasks. Leave out greetings and repetition. Write in the language of the "
    "user's messages. Output only the summary."
)


def estimate_tokens(obj):
    return int(len(json.dumps(obj, ensure_ascii=False)) / CHARS_PER_TOKEN) + 1


def _shorten(text, limit):
    text = str(text or "")
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _compact_schema(node, depth=0):
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key in _DROP_SCHEMA_KEYS and depth > 0:
                continue
            if key == "description" and isinstance(value, str):
                out[key] = _shorten(value, PROPERTY_DESCRIPTION_CHARS)
            elif key == "properties" and isinstance(value, dict):
                # property names are data here, not schema keywords
                out[key] = {name: _compact_schema(prop, depth + 1) for name, prop in value.items()}
            else:
                out[key] = _compact_schema(value, depth + 1)
        return out
    if isinstance(node, list):
        return [_compact_schema(item, depth + 1) for item in node]
    return node


def compact_tool(tool):
    """The OpenAI tool definition with shorter descriptions; names, types,
    required fields and enums stay as they are."""
    function = tool["function"]
    return {
        "type": "function",
        "function": {
            "name": function["name"],
            "description": _shorten(function.get("description"), TOOL_DESCRIPTION_CHARS),
            "parameters": _compact_schema(function.get("parameters") or {"type": "object", "properties": {}}),
        },
    }


def server_order(entries):
    """Server ids in the order their tools appear."""
    seen = []
    for item in entries.values():
        if item["server_id"] not in seen:
            seen.append(item["server_id"])
    return seen


def _tools_of(entries, server_ids, compact):
    wanted = set(server_ids)
    tools = []
    for alias, item in entries.items():
        if item["server_id"] not in wanted:
            continue
        tool = {"type": "function", "function": {"name": alias, "description": item["description"],
                                                 "parameters": item["schema"]}}
        tools.append(compact_tool(tool) if compact else tool)
    return tools


def plan_tools(entries, budget, servers=None):
    """Tool definitions for `servers` (default: all) within `budget` tokens.

    Returns (tools, sent server ids, left-out server ids, compacted). Whole
    servers are taken in the given order; a server that does not fit is left
    out, except that the first one is cut tool by tool rather than dropped."""
    order = server_order(entries)
    if servers is not None:
        present = set(order)
        order = [sid for sid in dict.fromkeys(servers) if sid in present]
    full = _tools_of(entries, order, compact=False)
    if estimate_tokens(full) <= budget:
        return full, order, [], False
    compact = _tools_of(entries, order, compact=True)
    if estimate_tokens(compact) <= budget:
        return compact, order, [], True
    tools, sent, used = [], [], 2
    for sid in order:
        group = _tools_of(entries, [sid], compact=True)
        size = estimate_tokens(group)
        if used + size <= budget:
            tools.extend(group)
            sent.append(sid)
            used += size
        elif not sent:
            for tool in group:
                size = estimate_tokens(tool) + 1
                if used + size > budget:
                    break
                tools.append(tool)
                used += size
            if tools:
                sent.append(sid)
    return tools, sent, [sid for sid in order if sid not in sent], True


def router_messages(entries, servers_by_id, messages):
    """The routing request: numbered servers with their tool names, and the
    user's recent messages. Returns (messages, number -> server id)."""
    numbers, lines = {}, []
    for number, sid in enumerate(server_order(entries), start=1):
        server = servers_by_id.get(sid)
        if server is None:
            continue
        numbers[number] = sid
        names = [item["name"] for item in entries.values() if item["server_id"] == sid]
        more = f" (+{len(names) - ROUTER_TOOL_NAMES} more)" if len(names) > ROUTER_TOOL_NAMES else ""
        label = server.label or server.name
        description = _shorten(server.description, 200)
        lines.append(f"{number}. {label}" + (f" - {description}" if description else "")
                     + "\n   tools: " + ", ".join(names[:ROUTER_TOOL_NAMES]) + more)
    users = [m["content"] for m in messages if m["role"] == "user" and m["content"].strip()]
    recent = users[-3:]
    conversation = "\n".join(f"- {_shorten(text, 500)}" for text in recent[:-1])
    latest = _shorten(recent[-1], ROUTER_MESSAGE_CHARS) if recent else ""
    called = [call["function"]["name"] for m in messages for call in (m.get("tool_calls") or [])][-10:]
    prompt = "Servers:\n" + "\n".join(lines)
    if conversation:
        prompt += "\n\nEarlier user messages:\n" + conversation
    if called:
        prompt += "\n\nTools already called in this chat: " + ", ".join(called)
    prompt += "\n\nLatest user message:\n" + latest
    return [{"role": "system", "content": ROUTER_PROMPT}, {"role": "user", "content": prompt}], numbers


def parse_router_answer(answer, numbers):
    """Server ids from the router's reply, or None when it gave no array."""
    choice = (answer.get("choices") or [{}])[0] if isinstance(answer, dict) else {}
    message = choice.get("message") or {}
    for field in ("content", "reasoning_content"):
        text = message.get(field)
        if not isinstance(text, str):
            continue
        found = _ARRAY.findall(text)
        if found:
            picked = json.loads(found[-1])
            return [numbers[n] for n in dict.fromkeys(picked) if n in numbers]
    return None


def current_turn_servers(entries, messages):
    """Servers whose tools the model called since the latest user message."""
    start = max((i for i, m in enumerate(messages) if m["role"] == "user"), default=-1)
    ids = []
    for message in messages[start + 1:]:
        for call in message.get("tool_calls") or []:
            item = entries.get(call["function"]["name"])
            if item and item["server_id"] not in ids:
                ids.append(item["server_id"])
    return ids


def compact_transcript(messages, budget_tokens):
    """The conversation as plain text for the summary request, newest part
    kept when it is too long (the first user message is always kept)."""
    lines = []
    for message in messages:
        role = message["role"]
        content = message.get("content") or ""
        if role == "user":
            lines.append(f"User: {content}")
        elif role == "assistant":
            if content.strip():
                lines.append(f"Assistant: {content}")
            for call in message.get("tool_calls") or []:
                lines.append(f"Assistant called tool {call['function']['name']} with "
                             f"{_shorten(call['function'].get('arguments'), 500)}")
        elif role == "tool":
            lines.append(f"Tool result: {_shorten(content, COMPACT_TOOL_RESULT_CHARS)}")
    limit = int(budget_tokens * CHARS_PER_TOKEN)
    text = "\n\n".join(lines)
    if len(text) <= limit:
        return text
    first = lines[0] if lines else ""
    kept, size = [], len(first) + 40
    for line in reversed(lines[1:]):
        if size + len(line) + 2 > limit:
            break
        kept.append(line)
        size += len(line) + 2
    return "\n\n".join([first, "[... earlier part of the conversation left out ...]", *reversed(kept)])


def add_usage(total, answer):
    """Add the LLM's reported `usage` to `total` (prompt/completion tokens)."""
    usage = answer.get("usage") if isinstance(answer, dict) else None
    if not isinstance(usage, dict):
        return total
    for key in ("prompt_tokens", "completion_tokens"):
        value = usage.get(key)
        if isinstance(value, int) and value >= 0:
            total[key] = total.get(key, 0) + value
    return total
