"""What the signed-in user sees first: problems, their servers and whether a
client uses them.

Built only from stored data. Loading the page never starts or probes an MCP
server: reachability comes from the last monitoring snapshot."""

import logging
from datetime import datetime, timedelta, timezone

from . import monitoring, secret_store, vaultwarden
from .extensions import db
from .models import ApiToken, AuditLogEntry, UserServerAccessRequest

logger = logging.getLogger(__name__)

# An older monitoring result says nothing about the server now.
SNAPSHOT_MAX_AGE = 24 * 3600
# How long a decided access request is announced.
DECIDED_REQUEST_DAYS = 7


def server_states(user, servers):
    """{server.id: "needs_config" | "down" | "ok" | "unknown"} for `user`."""
    states = dict.fromkeys((s.id for s in servers), "unknown")
    for server_id, ok in monitoring.last_results(SNAPSHOT_MAX_AGE).items():
        if server_id in states and ok is not None:
            states[server_id] = "ok" if ok else "down"

    needing = [s for s in servers if s.required_env_keys]
    if needing:
        try:
            resolved = secret_store.resolve_server_envs(needing, user=user)
        except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
            logger.warning("dashboard: cannot check configuration: %s", exc)
            return states
        for server in needing:
            env = resolved[server.id]
            # A failed lookup is not "missing": keep what monitoring says.
            if not isinstance(env, Exception) and not all(env.get(k) for k in server.required_env_keys):
                states[server.id] = "needs_config"
    return states


def decided_requests(user, subscribed_ids):
    """Recently decided access requests still worth announcing."""
    since = datetime.now(timezone.utc) - timedelta(days=DECIDED_REQUEST_DAYS)
    rows = UserServerAccessRequest.query.filter(
        UserServerAccessRequest.user_id == user.id,
        UserServerAccessRequest.status.in_(("approved", "denied")),
        UserServerAccessRequest.resolved_at >= since,
    ).all()
    return [r for r in rows if not (r.status == "approved" and r.server_id in subscribed_ids)]


def last_client_activity(user):
    """When a client of `user` last reached this instance (sync with an API
    token, or a tool call through the proxy), or None."""
    token = db.session.query(db.func.max(ApiToken.last_used_at)).filter(ApiToken.user_id == user.id).scalar()
    call = (
        db.session.query(db.func.max(AuditLogEntry.timestamp))
        .filter(AuditLogEntry.user_id == user.id, AuditLogEntry.action == "tool_call")
        .scalar()
    )
    return max((t for t in (token, call) if t is not None), default=None)
