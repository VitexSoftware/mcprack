"""LLM gateway: per-model provider (local / openrouter), automatic prices, upstream cost in the ledger.

Revision ID: add_llm_openrouter
Revises: add_llm_model_upstream_sync
"""

from alembic import op
import sqlalchemy as sa

revision = "add_llm_openrouter"
down_revision = "add_llm_model_upstream_sync"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("llm_models") as batch:
        batch.add_column(sa.Column("provider", sa.String(30), nullable=False, server_default="local"))
        batch.add_column(sa.Column("price_auto", sa.Boolean(), nullable=False, server_default=sa.false()))
    with op.batch_alter_table("llm_usage") as batch:
        batch.add_column(sa.Column("provider", sa.String(30), nullable=True))
        batch.add_column(sa.Column("upstream_cost_usd", sa.Float(), nullable=True))


def downgrade():
    with op.batch_alter_table("llm_usage") as batch:
        batch.drop_column("upstream_cost_usd")
        batch.drop_column("provider")
    with op.batch_alter_table("llm_models") as batch:
        batch.drop_column("price_auto")
        batch.drop_column("provider")
