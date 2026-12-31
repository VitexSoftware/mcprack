"""Start the MCP servers of a group ahead of the chat and tell how far each
one is (/api/v1/groups/<id>/prepare).

Listing a server's tools through its chat relay is what starts it, so that is
what runs in the background here. The outcome is kept in a small file next to
the proxy state, because the next poll may reach another gunicorn worker."""

from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor

from flask import current_app

from . import catalog, chat, user_proxy

logger = logging.getLogger(__name__)

# A "starting" record older than this belongs to a worker which went away.
STARTING_STALE_SECONDS = 300

_pool = None


def _path(user_id, server_id):
    return user_proxy.STATE_DIR / f"{user_proxy._server_key(user_id, server_id)}.prepare"


def _read(user_id, server_id):
    try:
        record = json.loads(_path(user_id, server_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _write(user_id, server_id, version, state, error=""):
    user_proxy._ensure_state_dir()
    record = {"state": state, "error": error, "time": time.time(), "version": version}
    user_proxy._write_private(_path(user_id, server_id), json.dumps(record))


def ready_since(user_id, server_id, when):
    """Has the server been found ready after `when` (epoch seconds)?"""
    record = _read(user_id, server_id)
    return record.get("state") == "ready" and record.get("time", 0) > when


def _current(user, server):
    """The record which still holds for this server, else None."""
    record = _read(user.id, server.id)
    if record.get("version") != (user.token_version or 0):
        return None
    age = time.time() - record.get("time", 0)
    state = record.get("state")
    if state == "starting" and age < STARTING_STALE_SECONDS:
        return record
    if state == "failed" and age < chat.TOOLS_ERROR_TTL_SECONDS:
        return record
    if state == "ready":
        # a local proxy is stopped when idle; a remote server has no process
        if server.command:
            return record if user_proxy.running_proxy_port(user.id, server.id) else None
        return record if age < chat.TOOLS_TTL_SECONDS else None
    return None


def _start(user_id, server_id, version, url, timeout):
    # queued behind other servers until now: restart the staleness clock
    _write(user_id, server_id, version, "starting")
    try:
        chat._list_tools(url, timeout, 1)
    except chat.probe.McpCallError as exc:
        _write(user_id, server_id, version, "failed", str(exc))
    except Exception:  # noqa: BLE001 - nobody is waiting for this thread
        logger.exception("Preparing server %s for user %s failed", server_id, user_id)
        _write(user_id, server_id, version, "failed", "internal error")
    else:
        _write(user_id, server_id, version, "ready")


def prepare(user, servers):
    """Start whatever is neither ready nor on its way, without waiting, and
    return one {server_id, name, label, state, error} per server. A failed
    server is retried once its failure is as old as the chat keeps it."""
    global _pool
    if _pool is None:
        workers = max(1, int(current_app.config.get("CHAT_TOOLS_LIST_CONCURRENCY", 3)))
        _pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="prepare")
    list_timeout = float(current_app.config.get("CHAT_TOOLS_LIST_TIMEOUT", 30))
    version = user.token_version or 0
    result = []
    for server in servers:
        record = _current(user, server)
        if record is None:
            record = {"state": "starting", "error": ""}
            _write(user.id, server.id, version, "starting")
            # the URL needs the request context, the thread only does HTTP
            url = catalog._chat_relay_url(user, server.id)
            timeout = min(60.0, max(list_timeout, catalog._proxy_request_timeout(server, user)))
            _pool.submit(_start, user.id, server.id, version, url, timeout)
        result.append({
            "server_id": server.id,
            "name": server.name,
            "label": server.label or server.name,
            "state": record["state"],
            "error": record.get("error", ""),
        })
    return result
