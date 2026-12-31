"""Stable tool-name prefixes of the aggregate (vitex#218).

The aggregate used to name a server's tools `<name>_<db id>_<tool>`; deleting
and re-registering a server changed the id and with it every tool name a
client had stored (permissions, workflows). Each server now carries its own
`tool_prefix`, assigned once from its name and kept: tools are named
`<prefix>__<tool>`, e.g. `cnb_cache__get_rate`.

Kept free of model imports: the migration and the model's insert hook both
use it.
"""

import re

MAX_LENGTH = 24
PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,23}$")
# Name prefixes/suffixes that only say "this is an MCP server" - dropped so the
# prefix is the part that tells servers apart.
_NOISE_PREFIXES = ("mcprack_mcp_server_", "mcp_server_", "mcprack_", "mcp_")
_NOISE_SUFFIXES = ("_mcp_server", "_mcp")
# "mcprack" names the aggregate's own fixed tools (stable_tools.py).
RESERVED = frozenset({"mcprack"})


def derive(name):
    """The preferred prefix for a server called `name` (not yet unique)."""
    slug = re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")
    for noise in _NOISE_PREFIXES:
        if slug.startswith(noise) and len(slug) > len(noise):
            slug = slug[len(noise):]
            break
    for noise in _NOISE_SUFFIXES:
        if slug.endswith(noise) and len(slug) > len(noise):
            slug = slug[: -len(noise)]
            break
    slug = re.sub(r"_+", "_", slug)[:MAX_LENGTH].strip("_") or "server"
    if not slug[0].isalpha():
        slug = ("s_" + slug)[:MAX_LENGTH].rstrip("_")
    return slug


def unique(name, taken):
    """derive(name), made unique against the set `taken` with _2, _3, ...
    A reserved prefix counts as taken."""
    taken = set(taken) | RESERVED
    base = derive(name)
    if base not in taken:
        return base
    number = 2
    while True:
        suffix = f"_{number}"
        candidate = base[: MAX_LENGTH - len(suffix)].rstrip("_") + suffix
        if candidate not in taken:
            return candidate
        number += 1


def error(prefix):
    """Why `prefix` cannot be used (None when it can). Uniqueness is the caller's."""
    if not isinstance(prefix, str) or not PATTERN.match(prefix):
        return "tool_prefix must be 1-24 characters: a lowercase letter, then lowercase letters, digits or _"
    if prefix.endswith("_") or "__" in prefix:
        return "tool_prefix must not end with _ or contain __ (the separator of the tool name)"
    if prefix in RESERVED:
        return f"tool_prefix {prefix} is reserved for the aggregate's own tools"
    return None
