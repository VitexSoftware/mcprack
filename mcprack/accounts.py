"""Taking a user's access away (docs/AUDIT-2026-11.md A-03).

Disabling or deleting an account must also end what the account can do
without a browser session: its MCP proxy path tokens, API tokens, OAuth
tokens and the MCP server processes already running on its behalf.
"""

import logging
import time

from flask import current_app

from . import user_proxy
from .extensions import db
from .models import (
    ChatPreset,
    ChatPresetServer,
    McpServer,
    UserServerPermission,
    UserServerSelection,
    new_token_version,
)

logger = logging.getLogger(__name__)

STARTER_GROUP_NAME = "MCPRack"


def provision_starter_group(user):
    """Let `user` manage mcprack through an AI agent right away (vitex#440):
    allow and subscribe the built-in management server and put it into their
    private group STARTER_GROUP_NAME, whose URL is what an agent connects to.
    All three are needed, a group alone serves nothing. Returns "added",
    "unchanged", "denied" (an explicit deny is kept) or "unavailable" (no
    enabled management server, e.g. without OAUTH_ENABLED). Caller commits."""
    from .chat import MAX_PRESETS_PER_USER
    from .management_mcp import CATALOG_NAME

    server = McpServer.query.filter_by(name=CATALOG_NAME, parent_id=None, enabled=True).first()
    if server is None:
        return "unavailable"
    db.session.flush()
    changed = False
    row = UserServerPermission.query.filter_by(user_id=user.id, server_id=server.id).first()
    if row is not None and not row.is_allowed:
        return "denied"
    # Without STRICT_SERVER_PERMISSIONS a user with no rows sees every server,
    # and a first row would hide all the others (see admin.grant_new_server).
    if row is None and (
        current_app.config["STRICT_SERVER_PERMISSIONS"]
        or UserServerPermission.query.filter_by(user_id=user.id).first() is not None
    ):
        db.session.add(UserServerPermission(user_id=user.id, server_id=server.id, is_allowed=True))
        changed = True
    if UserServerSelection.query.filter_by(user_id=user.id, server_id=server.id).first() is None:
        db.session.add(UserServerSelection(user_id=user.id, server_id=server.id))
        changed = True
    groups = ChatPreset.query.filter_by(owner_id=user.id)
    if (
        groups.filter_by(name=STARTER_GROUP_NAME).first() is None
        and groups.count() < MAX_PRESETS_PER_USER
    ):
        group = ChatPreset(owner_id=user.id, name=STARTER_GROUP_NAME, scope="private")
        group.entries.append(ChatPresetServer(server_id=server.id))
        db.session.add(group)
        changed = True
    return "added" if changed else "unchanged"


def revoke_tokens(user):
    """Invalidate every credential `user` holds for programmatic access:
    proxy path tokens (version bump), API tokens and OAuth tokens. Does not
    commit; the caller does."""
    from .models import ApiToken, OAuthToken
    from datetime import datetime, timezone

    user.token_version = new_token_version(user.token_version)
    user.session_version = new_token_version(user.session_version)

    now = datetime.now(timezone.utc)
    for token in ApiToken.query.filter_by(user_id=user.id, revoked_at=None).all():
        token.revoked_at = now

    stamp = int(time.time())
    for token in OAuthToken.query.filter_by(user_id=user.id).all():
        if not token.access_token_revoked_at:
            token.access_token_revoked_at = stamp
        if not token.refresh_token_revoked_at:
            token.refresh_token_revoked_at = stamp


def invalidate_sessions(user, keep_current=False):
    """Kill every browser session of `user` (their cookies stop working). With
    keep_current the session making this request stays logged in, e.g. when
    the user changes their own password. Does not commit."""
    user.session_version = new_token_version(user.session_version)
    if keep_current:
        from flask import has_request_context, session

        if has_request_context():
            session["sv"] = user.session_version


def stop_processes(user):
    """Stop the MCP server processes running for `user` and drop their state
    (credentials included). Never raises: ending access must not fail halfway
    because one process refused to die."""
    try:
        from . import composition_proxy

        composition_proxy.stop_user_composition(user.id)
    except Exception:
        logger.exception("could not stop the MCP composition of user %s", user.id)
    try:
        user_proxy.stop_user_proxies(user.id)
    except Exception:
        logger.exception("could not stop the MCP proxies of user %s", user.id)
