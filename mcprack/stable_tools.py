"""The fixed tools every aggregate offers next to its backends' tools.

A group keeps its URL while its members change, and some clients keep the
tools/list they got first (the aggregate has no notification stream,
vitex#414). These three tools never change, so such a client can still reach
whatever the group holds now. What they do is in composition_proxy's
AggregateGuard: a call through them takes the same path as a direct call.

The annotations of backend tools come from the backends, so the split between
reading and writing is a help for the client's permission prompts, not a
security boundary: access is enforced by the relay of each backend.
"""

import json
import unicodedata

# tool_prefix.py reserves it: no server's tools can carry these names.
NAMESPACE = "mcprack"
FIND = f"{NAMESPACE}__find_tools"
CALL_READ = f"{NAMESPACE}__call_read_tool"
CALL = f"{NAMESPACE}__call_tool"
NAMES = (FIND, CALL_READ, CALL)

# Sent with what find_tools found: a small model that only gets the names may
# search again and again instead of calling one (vitex#452).
HOW_TO_CALL = (
    f"These tools are not run by {FIND}. To run one, call {CALL_READ} (tools with "
    f'readOnlyHint true) or {CALL} (all others) with {{"name": "<its name>", '
    f'"arguments": {{...}}}}.'
)

DEFAULT_LIMIT = 10
MAX_LIMIT = 50
_MAX_QUERY_WORDS = 20

_CALL_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": "Tool name as returned by " + FIND},
        "arguments": {"type": "object", "description": "The tool's arguments"},
    },
    "required": ["name"],
}

_DEFINITIONS = (
    {
        "name": FIND,
        "description": (
            "Search the tools this group has right now (they can change). "
            f"Use it when a tool you need is missing from your tool list. "
            f"It only searches: run what it finds with {CALL_READ} or {CALL}."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Words to look for in names and descriptions"},
                "server": {"type": "string", "description": "Only this server (the part of a tool name before __)"},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "default": DEFAULT_LIMIT},
            },
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": CALL_READ,
        "description": (
            f"Call a read-only tool of this group by name. The group's tools can change; "
            f"if one you need is missing, find it with {FIND}."
        ),
        "parameters": _CALL_SCHEMA,
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": CALL,
        "description": (
            f"Call any tool of this group by name, including ones that change data. The group's "
            f"tools can change; if one you need is missing, find it with {FIND}."
        ),
        "parameters": _CALL_SCHEMA,
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
)


def definitions():
    """The three tools as tools/list entries. They are never run by FastMCP:
    AggregateGuard answers or redirects every call to them."""
    from fastmcp.tools.base import Tool
    from mcp.types import ToolAnnotations

    return [
        Tool(
            name=item["name"],
            description=item["description"],
            parameters=item["parameters"],
            annotations=ToolAnnotations(**item["annotations"]),
        )
        for item in _DEFINITIONS
    ]


def _folded(text):
    """Lower case without diacritics: "Předpisy" matches "predpisy"."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def search(tools, query=None, limit=DEFAULT_LIMIT):
    """(matching tools up to `limit`, how many more matched). A tool matches
    when any word of `query` is in its name or description; more words, and
    words in the name, rank higher. Without a query every tool matches."""
    words = _folded(query).split()[:_MAX_QUERY_WORDS]
    ranked = []
    for tool in tools:
        name, description = _folded(tool.name), _folded(tool.description)
        in_name = sum(word in name for word in words)
        matched = sum(word in name or word in description for word in words)
        if matched or not words:
            ranked.append((-matched, -in_name, tool.name, tool))
    ranked.sort(key=lambda item: item[:3])
    return [item[3] for item in ranked[:limit]], max(0, len(ranked) - limit)


def describe(tool):
    """What a client needs to call `tool` through the stable tools."""
    data = tool.to_mcp_tool().model_dump(mode="json", by_alias=True, exclude_none=True)
    return {key: data[key] for key in ("name", "description", "inputSchema", "annotations") if key in data}


def as_text(payload):
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
