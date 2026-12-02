"""Persist per-user chat tool approvals.

Revision ID: add_chat_tool_approvals
Revises: add_server_tool_prefix
"""

from alembic import op
import sqlalchemy as sa

revision = "add_chat_tool_approvals"
down_revision = "add_server_tool_prefix"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "chat_tool_approvals",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("server_id", sa.Integer(), sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("tool_name", sa.String(length=256), primary_key=True),
    )


def downgrade():
    op.drop_table("chat_tool_approvals")
