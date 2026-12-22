"""Are there enough gunicorn threads for what this instance serves?

A request holds a worker thread until it is answered: an LLM call for minutes,
an aggregate request while the composition calls back into mcprack once per
server. With too few threads those inner calls queue behind the outer ones and
time out (vitex#218). Shown on Admin -> Source LLM Diagnostics.
"""

from __future__ import annotations

import math
import os
import shlex
import sys

from sqlalchemy import func

from .extensions import db
from .models import McpServer, UserServerSelection

# Threads left for the web UI, the API and the health checks.
WEB_RESERVE = 4


def _option(args, names):
    """The last value given for one of `names` (`--x N`, `--x=N`, `-wN`)."""
    value = None
    for i, arg in enumerate(args):
        for name in names:
            if arg == name and i + 1 < len(args):
                value = args[i + 1]
            elif arg.startswith(name + "="):
                value = arg[len(name) + 1:]
            elif len(name) == 2 and arg.startswith(name) and arg[2:].isdigit():
                value = arg[2:]
    return value


def gunicorn_size(argv=None, environ=None):
    """(workers, threads) of the gunicorn serving this process, or None when it
    is not gunicorn. A forked worker keeps the master's command line, which
    wins over GUNICORN_CMD_ARGS; a gunicorn config file is not read."""
    argv = sys.argv if argv is None else argv
    environ = os.environ if environ is None else environ
    if not argv or "gunicorn" not in argv[0]:
        return None
    try:
        args = shlex.split(environ.get("GUNICORN_CMD_ARGS", "")) + list(argv[1:])
        workers = int(_option(args, ("--workers", "-w")) or environ.get("WEB_CONCURRENCY") or 1)
        threads = int(_option(args, ("--threads",)) or 1)
    except ValueError:
        return None
    return workers, threads


def _largest_aggregate():
    """Most enabled servers any one user has selected."""
    counts = (
        db.session.query(func.count().label("servers"))
        .select_from(UserServerSelection)
        .join(McpServer, McpServer.id == UserServerSelection.server_id)
        .filter(McpServer.enabled.is_(True))
        .group_by(UserServerSelection.user_id)
        .subquery()
    )
    return db.session.query(func.max(counts.c.servers)).scalar() or 0


def thread_report(llm_slots, size=None):
    """What the diagnostics page shows, or None outside gunicorn. `llm_slots` =
    LLM calls the local backends can work on at once. `required` is the least
    that serves them all plus one user's aggregate request (a client asks for
    tools, prompts and resources together: 1 + 3 per server)."""
    size = size or gunicorn_size()
    if size is None:
        return None
    workers, threads = size
    servers = _largest_aggregate()
    aggregate = 1 + 3 * servers if servers else 0
    required = llm_slots + aggregate + WEB_RESERVE
    total = workers * threads
    return {
        "workers": workers, "threads": threads, "total": total,
        "llm_slots": llm_slots, "servers": servers, "aggregate": aggregate,
        "reserve": WEB_RESERVE, "required": required,
        "suggested_threads": math.ceil(required / workers),
        "enough": total >= required,
    }
