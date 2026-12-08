"""LLM models: reasoning controls the web chat offers (effort levels, thinking off).

Revision ID: add_llm_reasoning_options
Revises: add_llm_gateway
"""

from alembic import op
import sqlalchemy as sa

revision = "add_llm_reasoning_options"
down_revision = "add_llm_gateway"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("llm_models") as batch:
        batch.add_column(sa.Column("reasoning_efforts", sa.String(150), nullable=True))
        batch.add_column(sa.Column("thinking_toggle", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    with op.batch_alter_table("llm_models") as batch:
        batch.drop_column("thinking_toggle")
        batch.drop_column("reasoning_efforts")
