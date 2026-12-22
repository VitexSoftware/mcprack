"""Add several local LLM backends behind the gateway: their models, the calls in
flight and which backend served a call.

Revision ID: add_llm_backends
Revises: add_skills
Create Date: 2026-12-22 12:00:00.000000

"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "add_llm_backends"
down_revision = "add_skills"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "llm_backends",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=60), nullable=False, unique=True),
        sa.Column("base_url", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("api_key_encrypted", sa.Text(), nullable=True),
        sa.Column("timeout", sa.Float(), nullable=True),
        sa.Column("max_parallel", sa.Integer(), nullable=False, server_default="2"),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("from_env", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("last_sync_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=500), nullable=True),
    )
    op.create_table(
        "llm_backend_models",
        sa.Column("backend_id", sa.Integer(), sa.ForeignKey("llm_backends.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("upstream_model", sa.String(length=255), primary_key=True),
        sa.Column("context_length", sa.Integer(), nullable=True),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "llm_inflight",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("backend_id", sa.Integer(), sa.ForeignKey("llm_backends.id", ondelete="CASCADE"), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_llm_inflight_backend_id", "llm_inflight", ["backend_id"])
    op.add_column("llm_usage", sa.Column("backend", sa.String(length=60), nullable=True))


def downgrade():
    op.drop_column("llm_usage", "backend")
    op.drop_index("ix_llm_inflight_backend_id", table_name="llm_inflight")
    op.drop_table("llm_inflight")
    op.drop_table("llm_backend_models")
    op.drop_table("llm_backends")
