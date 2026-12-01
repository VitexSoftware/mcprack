"""Add mcp_servers.tool_prefix - stable aggregate tool-name prefix (vitex#218).

Filled for existing servers from their name (in id order, so the oldest server
keeps the plain prefix on a clash). The rules are copied from tool_prefix.py
at the time of writing; a migration must not change with the code.

Revision ID: add_server_tool_prefix
Revises: add_chat_presets
Create Date: 2026-12-01 14:00:00.000000

"""

import re

from alembic import op
import sqlalchemy as sa

revision = "add_server_tool_prefix"
down_revision = "add_chat_presets"
branch_labels = None
depends_on = None

_MAX = 24
_NOISE_PREFIXES = ("mcprack_mcp_server_", "mcp_server_", "mcprack_", "mcp_")
_NOISE_SUFFIXES = ("_mcp_server", "_mcp")


def _derive(name):
    slug = re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")
    for noise in _NOISE_PREFIXES:
        if slug.startswith(noise) and len(slug) > len(noise):
            slug = slug[len(noise):]
            break
    for noise in _NOISE_SUFFIXES:
        if slug.endswith(noise) and len(slug) > len(noise):
            slug = slug[: -len(noise)]
            break
    slug = re.sub(r"_+", "_", slug)[:_MAX].strip("_") or "server"
    if not slug[0].isalpha():
        slug = ("s_" + slug)[:_MAX].rstrip("_")
    return slug


def _unique(name, taken):
    base = _derive(name)
    if base not in taken:
        return base
    number = 2
    while True:
        suffix = f"_{number}"
        candidate = base[: _MAX - len(suffix)].rstrip("_") + suffix
        if candidate not in taken:
            return candidate
        number += 1


def upgrade():
    with op.batch_alter_table("mcp_servers") as batch:
        batch.add_column(sa.Column("tool_prefix", sa.String(length=24), nullable=True))
    connection = op.get_bind()
    servers = sa.table("mcp_servers", sa.column("id", sa.Integer), sa.column("name", sa.String),
                       sa.column("tool_prefix", sa.String))
    taken = set()
    for server_id, name in connection.execute(sa.select(servers.c.id, servers.c.name).order_by(servers.c.id)):
        prefix = _unique(name, taken)
        taken.add(prefix)
        connection.execute(servers.update().where(servers.c.id == server_id).values(tool_prefix=prefix))
    with op.batch_alter_table("mcp_servers") as batch:
        batch.create_index("ix_mcp_servers_tool_prefix", ["tool_prefix"], unique=True)


def downgrade():
    with op.batch_alter_table("mcp_servers") as batch:
        batch.drop_index("ix_mcp_servers_tool_prefix")
        batch.drop_column("tool_prefix")
