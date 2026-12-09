"""LLM models: availability flag and last-seen time maintained by `llm sync`.

Revision ID: add_llm_model_upstream_sync
Revises: add_llm_reasoning_options
"""

from alembic import op
import sqlalchemy as sa

revision = "add_llm_model_upstream_sync"
down_revision = "add_llm_reasoning_options"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("llm_models") as batch:
        batch.add_column(sa.Column("available", sa.Boolean(), nullable=False, server_default=sa.true()))
        batch.add_column(sa.Column("upstream_seen_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    with op.batch_alter_table("llm_models") as batch:
        batch.drop_column("upstream_seen_at")
        batch.drop_column("available")
