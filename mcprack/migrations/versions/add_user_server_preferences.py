"""Add per-user server preferences (user-defined MCP request timeout).

Revision ID: add_user_server_preferences
Revises: add_chat_artifacts_history
"""

from alembic import op
import sqlalchemy as sa

revision = "add_user_server_preferences"
down_revision = "add_chat_artifacts_history"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "user_server_preferences",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("server_id", sa.Integer(), sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("request_timeout", sa.Float(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade():
    op.drop_table("user_server_preferences")
