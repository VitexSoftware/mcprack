"""Billing of generation time spent behind MCP tools (images, videos).

A server with `price_gpu_second` set reports what a call cost in the tool
result: `_meta[USAGE_META] = {job, queued, state, kind, seconds}`
(mcp-server-invokeai). The relay hands such answers to `observe()`; every job
ends up at most once in the usage ledger (llm_usage). Only a call that queued
the job can open it, so fetching somebody else's result never bills anyone
twice. Jobs whose result nobody collects are asked for by `settle()`.
"""

import json
import logging
import math
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError

from flask import current_app

from .extensions import db
from .models import LlmUsage, McpJob, McpServer, User

logger = logging.getLogger(__name__)

USAGE_META = "com.vitexsoftware/usage"
ENDPOINT = "mcp/generation"
MAX_SECONDS = 86400
# a job not finished by then failed, was canceled or left InvokeAI's queue
PENDING_MAX_AGE = timedelta(hours=24)


def _messages(payload):
    """JSON-RPC messages of a relayed answer, plain JSON or an SSE stream."""
    text = payload.decode("utf-8", "replace")
    if text.lstrip().startswith(("{", "[")):
        candidates = [text]
    else:
        candidates = [line[5:] for line in text.splitlines() if line.startswith("data:")]
    for candidate in candidates:
        try:
            message = json.loads(candidate)
        except ValueError:
            continue
        yield from (message if isinstance(message, list) else [message])


def observe(payload, user_id, server_id):
    """Book what a relayed tools/call answer reports. Never raises - billing
    must not break the answer."""
    if USAGE_META.encode() not in payload:
        return
    try:
        for message in _messages(payload):
            result = message.get("result") if isinstance(message, dict) else None
            meta = result.get("_meta") if isinstance(result, dict) else None
            usage = meta.get(USAGE_META) if isinstance(meta, dict) else None
            if isinstance(usage, dict):
                record(usage, user_id, server_id)
    except Exception:
        db.session.rollback()
        logger.exception("could not book generation usage of server %s", server_id)


def record(usage, user_id, server_id):
    server = db.session.get(McpServer, server_id)
    job_id = usage.get("job")
    if server is None or not server.price_gpu_second or not isinstance(job_id, str) or not 0 < len(job_id) <= 128:
        return
    catalog_id = server.parent_id or server.id
    job = McpJob.query.filter_by(server_id=catalog_id, job_id=job_id).first()
    if job is None:
        if usage.get("queued") is not True:
            return
        kind = usage.get("kind") if usage.get("kind") in ("image", "video") else "media"
        job = McpJob(server_id=catalog_id, relay_server_id=server.id, user_id=user_id, job_id=job_id,
                     kind=kind, price_gpu_second=server.price_gpu_second)
        db.session.add(job)
        try:
            db.session.commit()
        except IntegrityError:  # another worker opened it just now
            db.session.rollback()
            job = McpJob.query.filter_by(server_id=catalog_id, job_id=job_id).one()
    if usage.get("state") == "done":
        _bill(job, usage.get("seconds"))


def _bill(job, seconds):
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return
    if not math.isfinite(seconds) or not 0 < seconds <= MAX_SECONDS:
        return
    # claim first, in the same transaction as the ledger row: billed once
    claimed = McpJob.query.filter_by(id=job.id, state="pending").update(
        {"state": "billed", "seconds": seconds}, synchronize_session=False)
    if not claimed:
        db.session.rollback()
        return
    server = db.session.get(McpServer, job.server_id)
    name = server.name if server else "mcp"
    db.session.add(LlmUsage(
        user_id=job.user_id,
        model_alias=f"{name}: {job.kind}"[:150],
        endpoint=ENDPOINT,
        status="ok",
        provider="mcp",
        duration_ms=seconds * 1000,
        cost_usd=seconds * job.price_gpu_second,
    ))
    db.session.commit()


def settle(call=None):
    """Ask for the jobs still open; returns {billed, pending, expired}. `call(user,
    job)` makes the tool call through the relay, which books the answer."""
    call = call or _ask
    now = datetime.now(timezone.utc)
    counts = {"billed": 0, "pending": 0, "expired": 0}
    for job_id in [row.id for row in McpJob.query.filter_by(state="pending").order_by(McpJob.id)]:
        job = db.session.get(McpJob, job_id)
        user = db.session.get(User, job.user_id) if job.user_id else None
        if user is not None and user.is_active and job.relay_server_id:
            try:
                call(user, job)
            except Exception as exc:  # one broken server must not stop the rest
                logger.warning("could not settle job %s: %s", job.job_id, type(exc).__name__)
        db.session.expire_all()
        job = db.session.get(McpJob, job_id)
        created = job.created_at if job.created_at.tzinfo else job.created_at.replace(tzinfo=timezone.utc)
        if job.state == "pending" and now - created > PENDING_MAX_AGE:
            job.state = "expired"
            db.session.commit()
        counts[job.state] += 1
    return counts


def _ask(user, job):
    from . import catalog, probe

    # outside a request (the timer) the URL comes from PUBLIC_BASE_URL
    with current_app.test_request_context():
        url = catalog.settle_relay_url(user, job.relay_server_id)
    probe.rpc(
        url, "tools/call",
        {"name": "get_generation_result",
         "arguments": {"batch_id": job.job_id, "wait_seconds": 0, "include_media": "none"}},
        timeout=120, allow_insecure=True,
    )
