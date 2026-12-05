"""Add private chat artifacts, quotas and opt-in saved history.

Revision ID: add_chat_artifacts_history
Revises: add_server_request_timeout
"""

from alembic import op
import sqlalchemy as sa

revision = "add_chat_artifacts_history"
down_revision = "add_server_request_timeout"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(sa.Column("chat_artifact_quota_mb", sa.Integer(), nullable=True))
        batch_op.add_column(
            sa.Column(
                "chat_history_retention_days",
                sa.Integer(),
                nullable=False,
                server_default="90",
            )
        )
    op.create_table(
        "chat_history",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("chat_id", sa.String(length=36), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("messages_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("chat_id"),
    )
    op.create_index("ix_chat_history_user_id", "chat_history", ["user_id"])
    op.create_index("ix_chat_history_chat_id", "chat_history", ["chat_id"])


def downgrade():
    op.drop_index("ix_chat_history_chat_id", table_name="chat_history")
    op.drop_index("ix_chat_history_user_id", table_name="chat_history")
    op.drop_table("chat_history")
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("chat_history_retention_days")
        batch_op.drop_column("chat_artifact_quota_mb")
