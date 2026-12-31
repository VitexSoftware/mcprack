"""Add sessions to the training samples and the replay of them against other
models with its results.

Revision ID: add_training_replay
Revises: add_llm_backends
Create Date: 2026-12-24 12:00:00.000000

"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "add_training_replay"
down_revision = "add_llm_backends"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("training_samples", sa.Column("session_id", sa.String(length=32), nullable=True))
    op.add_column("training_samples", sa.Column("answer_hash", sa.String(length=64), nullable=True))
    op.create_index("ix_training_samples_session_id", "training_samples", ["session_id"])
    op.create_index("ix_training_samples_answer_hash", "training_samples", ["answer_hash"])
    op.create_table(
        "training_replays",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
        sa.Column("scope", sa.String(length=10), nullable=False),
        sa.Column("models_json", sa.Text(), nullable=False),
        sa.Column("judge_model", sa.String(length=150), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_training_replays_created_at", "training_replays", ["created_at"])
    op.create_index("ix_training_replays_created_by_id", "training_replays", ["created_by_id"])
    op.create_table(
        "training_replay_steps",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("replay_id", sa.Integer(), sa.ForeignKey("training_replays.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sample_id", sa.Integer(), sa.ForeignKey("training_samples.id", ondelete="CASCADE"), nullable=False),
        sa.Column("model_alias", sa.String(length=150), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("error", sa.String(length=500), nullable=True),
        sa.Column("response_json", sa.Text(), nullable=True),
        sa.Column("finish_reason", sa.String(length=30), nullable=True),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("prompt_ms", sa.Float(), nullable=True),
        sa.Column("predicted_ms", sa.Float(), nullable=True),
        sa.Column("duration_ms", sa.Float(), nullable=True),
        sa.Column("checks_json", sa.Text(), nullable=True),
        sa.Column("judge_verdict", sa.String(length=10), nullable=True),
        sa.Column("judge_note", sa.Text(), nullable=True),
        sa.Column("verdict", sa.String(length=10), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("rated_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("rated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_training_replay_steps_replay_id", "training_replay_steps", ["replay_id"])
    op.create_index("ix_training_replay_steps_sample_id", "training_replay_steps", ["sample_id"])


def downgrade():
    op.drop_table("training_replay_steps")
    op.drop_table("training_replays")
    op.drop_index("ix_training_samples_answer_hash", table_name="training_samples")
    op.drop_index("ix_training_samples_session_id", table_name="training_samples")
    op.drop_column("training_samples", "answer_hash")
    op.drop_column("training_samples", "session_id")
