"""LLM gateway: offered models with prices, per-user model access, usage ledger.

Revision ID: add_llm_gateway
Revises: add_user_server_preferences
"""

from alembic import op
import sqlalchemy as sa

revision = "add_llm_gateway"
down_revision = "add_user_server_preferences"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "llm_models",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("alias", sa.String(150), nullable=False),
        sa.Column("upstream_model", sa.String(255), nullable=False),
        sa.Column("display_name", sa.String(255), nullable=True),
        sa.Column("context_window", sa.Integer(), nullable=True),
        sa.Column("max_input_tokens", sa.Integer(), nullable=True),
        sa.Column("max_output_tokens", sa.Integer(), nullable=True),
        sa.Column("supports_vision", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("price_input", sa.Float(), nullable=False, server_default="0"),
        sa.Column("price_output", sa.Float(), nullable=False, server_default="0"),
        sa.Column("price_cache_read", sa.Float(), nullable=False, server_default="0"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("sort", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_llm_models_alias", "llm_models", ["alias"], unique=True)
    op.create_table(
        "user_llm_models",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("model_id", sa.Integer(), sa.ForeignKey("llm_models.id", ondelete="CASCADE"), primary_key=True),
    )
    op.create_table(
        "llm_usage",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("api_token_id", sa.Integer(), sa.ForeignKey("api_tokens.id", ondelete="SET NULL"), nullable=True),
        sa.Column("client", sa.String(150), nullable=True),
        sa.Column("model_alias", sa.String(150), nullable=False),
        sa.Column("endpoint", sa.String(50), nullable=False, server_default="chat/completions"),
        sa.Column("status", sa.String(20), nullable=False, server_default="ok"),
        sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cached_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("prompt_ms", sa.Float(), nullable=True),
        sa.Column("predicted_ms", sa.Float(), nullable=True),
        sa.Column("duration_ms", sa.Float(), nullable=True),
        sa.Column("price_input", sa.Float(), nullable=False, server_default="0"),
        sa.Column("price_output", sa.Float(), nullable=False, server_default="0"),
        sa.Column("price_cache_read", sa.Float(), nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Float(), nullable=False, server_default="0"),
    )
    op.create_index("ix_llm_usage_created_at", "llm_usage", ["created_at"])
    op.create_index("ix_llm_usage_user_id", "llm_usage", ["user_id"])
    op.create_index("ix_llm_usage_model_alias", "llm_usage", ["model_alias"])


def downgrade():
    op.drop_index("ix_llm_usage_model_alias", table_name="llm_usage")
    op.drop_index("ix_llm_usage_user_id", table_name="llm_usage")
    op.drop_index("ix_llm_usage_created_at", table_name="llm_usage")
    op.drop_table("llm_usage")
    op.drop_table("user_llm_models")
    op.drop_index("ix_llm_models_alias", table_name="llm_models")
    op.drop_table("llm_models")
