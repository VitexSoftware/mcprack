"""Add the training mode ("pay with data").

Per-user permission and consent, how each LLM call was billed, and the table of
collected samples. Everything is off until an administrator grants it.

Revision ID: add_training_mode
Revises: add_user_server_instances
Create Date: 2026-12-18 12:00:00.000000

"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "add_training_mode"
down_revision = "add_user_server_instances"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(sa.Column("training_mode_allowed", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch_op.add_column(sa.Column("training_consent_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column("training_consent_version", sa.String(length=20), nullable=True))
    with op.batch_alter_table("llm_usage") as batch_op:
        batch_op.add_column(sa.Column("billing_mode", sa.String(length=20), nullable=False, server_default="paid"))
        batch_op.add_column(sa.Column("list_cost_usd", sa.Float(), nullable=True))
    op.create_table(
        "training_samples",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("usage_id", sa.Integer(), sa.ForeignKey("llm_usage.id", ondelete="SET NULL"), nullable=True),
        sa.Column("source", sa.String(length=20), nullable=False),
        sa.Column("model_alias", sa.String(length=150), nullable=False),
        sa.Column("consent_version", sa.String(length=20), nullable=False),
        sa.Column("request_json", sa.Text(), nullable=False),
        sa.Column("response_json", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
    )
    op.create_index("ix_training_samples_user_id", "training_samples", ["user_id"])
    op.create_index("ix_training_samples_created_at", "training_samples", ["created_at"])


def downgrade():
    op.drop_table("training_samples")
    with op.batch_alter_table("llm_usage") as batch_op:
        batch_op.drop_column("list_cost_usd")
        batch_op.drop_column("billing_mode")
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("training_consent_version")
        batch_op.drop_column("training_consent_at")
        batch_op.drop_column("training_mode_allowed")
