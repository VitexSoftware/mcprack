"""Macros an administrator may put into a server's environment values.

Instead of a fixed value a configuration entry may contain a macro in single
braces:

* ``{MCPRACK_LLM_URL}`` - the mcprack LLM gateway (``PUBLIC_BASE_URL`` +
  ``/llm/v1``). It is installation-wide: expanded wherever the configuration
  is read, so the admin form keeps the macro and the server process gets the
  address.
* ``{MCPRACK_LLM_KEY}`` - a personal LLM gateway key of the user the server
  runs for. It is per-user: minted on the first spawn and reused afterwards
  (see ``user_proxy._expand_user_macros``), so the gateway ledger counts the
  tokens to that user.
* ``{MCPRACK_CHAT_FILES}`` - the folder holding the files of the user's web
  chats (``chat_artifacts.user_dir``). Per-user, expanded at spawn. Meant for
  ``FS_ROOT`` of mcp-server-filesystem.
* ``{MCPRACK_USER_UID}`` - a never reused identifier of the user the server
  runs for (``User.data_uid``). Per-user, expanded at spawn. Lets a server that
  serves several users from one command keep their data apart (``REA_TENANT``
  of mcp-server-rea).

An unknown macro is left untouched, so a typo stays visible in the process
environment instead of silently becoming an empty string.
"""

import os
import re

_MACRO_RE = re.compile(r"\{([A-Za-z][A-Za-z0-9_]*)\}")

# Macros that depend on the user the server runs for (resolved at spawn).
USER_MACROS = frozenset({"MCPRACK_LLM_KEY", "MCPRACK_CHAT_FILES", "MCPRACK_USER_UID"})


def llm_url():
    """The LLM gateway base URL, or "" when the installation does not know
    its own public address (a relative path is useless to a child process)."""
    from . import llm_gateway

    try:
        url = llm_gateway.public_base_url()
    except RuntimeError:  # no application context (CLI helper, tests)
        base = (os.environ.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
        url = f"{base}/llm/v1" if base else ""
    return url if "://" in url else ""


def instance_macro(name):
    """Value of an installation-wide macro, or None when unknown/unresolved."""
    if name == "MCPRACK_LLM_URL":
        return llm_url()
    return None


def expand_instance(value):
    """Replace known installation-wide macros in one value."""
    if not isinstance(value, str) or "{" not in value:
        return value
    return _MACRO_RE.sub(
        lambda match: instance_macro(match.group(1)) or match.group(0), value
    )


def expand_instance_env(env):
    """`env` with every installation-wide macro expanded."""
    return {key: expand_instance(value) for key, value in (env or {}).items()}


def user_macro_names(env):
    """Per-user macro names used anywhere in `env`."""
    names = set()
    for value in (env or {}).values():
        if isinstance(value, str):
            names.update(_MACRO_RE.findall(value))
    return names & USER_MACROS


def expand_user_env(env, values):
    """`env` with per-user macros replaced from `values`. A name missing from
    `values` (unknown, or not resolvable here) keeps its macro."""
    def replace(value):
        if not isinstance(value, str):
            return value
        return _MACRO_RE.sub(
            lambda match: values.get(match.group(1), match.group(0)), value
        )

    return {key: replace(value) for key, value in (env or {}).items()}
