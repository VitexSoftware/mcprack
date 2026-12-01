"""Add chat presets (named server sets for the web chat).

chat_presets + chat_preset_servers + chat_preset_shares - see
models.ChatPreset. A preset scopes the chat only; it never touches
user_server_selections.

Revision ID: add_chat_presets
Revises: add_user_chat_allowed
Create Date: 2026-12-01 12:00:00.000000

"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "add_chat_presets"
down_revision = "add_user_chat_allowed"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "chat_presets",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("owner_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("scope", sa.String(length=10), nullable=False, server_default="private"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("owner_id", "name", name="uq_chat_preset_owner_name"),
    )
    op.create_index("ix_chat_presets_owner_id", "chat_presets", ["owner_id"])
    op.create_table(
        "chat_preset_servers",
        sa.Column("preset_id", sa.Integer(), sa.ForeignKey("chat_presets.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("server_id", sa.Integer(), sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True),
    )
    op.create_table(
        "chat_preset_shares",
        sa.Column("preset_id", sa.Integer(), sa.ForeignKey("chat_presets.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    )


def downgrade():
    op.drop_table("chat_preset_shares")
    op.drop_table("chat_preset_servers")
    op.drop_index("ix_chat_presets_owner_id", table_name="chat_presets")
    op.drop_table("chat_presets")
