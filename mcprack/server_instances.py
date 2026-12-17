"""A user's private instances of a server (vitex#332).

An instance is an ordinary McpServer row with `parent_id` and `owner_user_id`
set, so selections, overrides, the per-user proxy and the aggregate treat it
like any other server. It takes its endpoint and the administrator's defaults
from the parent (models.INSTANCE_INHERITED_FIELDS); who may use it is decided
by the parent's ACL (catalog._allowed_enabled_server_ids). Callers commit -
except delete(), whose secret-store teardown cannot be rolled back.
"""

import logging
import re

from . import secret_store, tool_prefix, user_proxy, vaultwarden
from .extensions import db
from .management_mcp import CATALOG_NAME
from .models import McpServer, UserServerOverride, UserServerSelection, inherit_from_parent

logger = logging.getLogger(__name__)

SHORT_NAME = re.compile(r"^[a-z][a-z0-9_]{0,11}$")
MAX_PER_PARENT = 10


class InstanceError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def owned(user, parent=None):
    query = McpServer.query.filter(McpServer.owner_user_id == user.id, McpServer.parent_id.isnot(None))
    if parent is not None:
        query = query.filter(McpServer.parent_id == parent.id)
    return query.order_by(McpServer.label, McpServer.name).all()


def _clean_label(label):
    label = (label or "").strip()
    if len(label) > 255:
        raise InstanceError("label is too long (255 characters at most)")
    return label


def can_create(parent):
    """Whether this kind of server may have instances at all (the caller's
    own permission for it is checked by create())."""
    return (
        not parent.is_instance
        and parent.enabled
        and parent.allow_user_override
        and parent.name != CATALOG_NAME
    )


def create(parent, user, short_name, label=None, subscribe=True):
    from .catalog import _server_permission_allowed  # catalog imports this module

    if not _server_permission_allowed(user.id, parent.id):
        raise InstanceError("This server is not permitted", 403)
    if not can_create(parent):
        raise InstanceError("This server does not allow private instances", 403)
    short_name = (short_name or "").strip().lower()
    if not SHORT_NAME.match(short_name) or short_name.endswith("_") or "__" in short_name:
        raise InstanceError(
            "short_name must be 1-12 characters: a lowercase letter, then lowercase letters, "
            "digits or single _, not ending with _"
        )
    if len(owned(user, parent)) >= MAX_PER_PARENT:
        raise InstanceError(f"At most {MAX_PER_PARENT} instances of one server", 409)
    name = f"{parent.name[:120]}-u{user.id}-{short_name}"
    if McpServer.query.filter_by(name=name).first() is not None:
        raise InstanceError(f"You already have an instance named '{short_name}'", 409)

    taken = {row[0] for row in db.session.query(McpServer.tool_prefix) if row[0]}
    # the short name is what tells two instances apart: cut the parent's part
    base = (parent.tool_prefix or tool_prefix.derive(parent.name))[: tool_prefix.MAX_LENGTH - len(short_name) - 1]
    prefix = tool_prefix.unique(f"{base.rstrip('_')}_{short_name}", taken)

    instance = McpServer(
        name=name,
        tool_prefix=prefix,
        label=_clean_label(label) or f"{parent.label} ({short_name})"[:255],
        enabled=True,
        parent=parent,
        owner=user,
    )
    inherit_from_parent(instance, parent)
    db.session.add(instance)
    db.session.flush()
    if subscribe:
        db.session.add(UserServerSelection(user_id=user.id, server_id=instance.id))
    return instance


def rename(instance, label):
    label = _clean_label(label)
    if not label:
        raise InstanceError("label must not be empty")
    instance.label = label


def delete(instance):
    """Stop the instance's processes, drop the user's secrets and the row.
    Commits."""
    if not instance.is_instance:
        raise InstanceError("Not a private instance", 404)
    teardown(instance)
    db.session.delete(instance)
    db.session.commit()


def teardown_all(servers):
    """teardown() for instances that are about to disappear by cascade: their
    parent server or their owner is being deleted."""
    for server in list(servers):
        teardown(server)


def teardown_for_deletion(server):
    """Call before deleting any server row: tears down the server itself if it
    is an instance, else the instances that go with it by cascade."""
    teardown_all([server] if server.is_instance else server.instances)


def teardown(server):
    """Stop processes and remove the secret items of one instance, before its
    row goes away. A secret backend that is down must not keep it alive."""
    user_proxy.stop_server_proxies(server.id)
    for row in UserServerOverride.query.filter_by(server_id=server.id).all():
        try:
            secret_store.delete_user_override(server, row.user)
        except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
            logger.warning("could not remove the stored secrets of instance %s: %s", server.name, exc)
