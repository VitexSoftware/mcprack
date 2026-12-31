"""Remember what the upstream reported about a model's vision support.

Revision ID: add_llm_vision_detected
Revises: add_training_replay
Create Date: 2026-12-24 12:00:00.000000

"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "add_llm_vision_detected"
down_revision = "add_training_replay"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("llm_models", sa.Column("vision_detected", sa.Boolean(), nullable=False,
                                          server_default=sa.false()))


def downgrade():
    op.drop_column("llm_models", "vision_detected")
