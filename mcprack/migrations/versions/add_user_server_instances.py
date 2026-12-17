"""Add per-user server instances and per-user server icons (vitex#332).

Revision ID: add_user_server_instances
Revises: add_chat_history_pinned
"""

from alembic import op
import sqlalchemy as sa

revision = "add_user_server_instances"
down_revision = "add_chat_history_pinned"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("mcp_servers") as batch:
        batch.add_column(sa.Column("parent_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("owner_user_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_mcp_servers_parent_id", "mcp_servers", ["parent_id"], ["id"], ondelete="CASCADE"
        )
        batch.create_foreign_key(
            "fk_mcp_servers_owner_user_id", "users", ["owner_user_id"], ["id"], ondelete="CASCADE"
        )
        batch.create_index("ix_mcp_servers_parent_id", ["parent_id"])
        batch.create_index("ix_mcp_servers_owner_user_id", ["owner_user_id"])
    op.create_table(
        "user_server_icons",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("server_id", sa.Integer(), sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("mimetype", sa.String(32), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade():
    op.drop_table("user_server_icons")
    with op.batch_alter_table("mcp_servers") as batch:
        batch.drop_index("ix_mcp_servers_owner_user_id")
        batch.drop_index("ix_mcp_servers_parent_id")
        batch.drop_constraint("fk_mcp_servers_owner_user_id", type_="foreignkey")
        batch.drop_constraint("fk_mcp_servers_parent_id", type_="foreignkey")
        batch.drop_column("owner_user_id")
        batch.drop_column("parent_id")
