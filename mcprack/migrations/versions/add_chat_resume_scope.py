"""Add chat resume pointer and the server group of a saved chat.

Revision ID: add_chat_resume_scope
Revises: add_llm_openrouter
"""

from alembic import op
import sqlalchemy as sa

revision = "add_chat_resume_scope"
down_revision = "add_llm_openrouter"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(sa.Column("chat_active_id", sa.String(length=36), nullable=True))
    with op.batch_alter_table("chat_history") as batch_op:
        batch_op.add_column(sa.Column("preset_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("servers_json", sa.Text(), nullable=True))


def downgrade():
    with op.batch_alter_table("chat_history") as batch_op:
        batch_op.drop_column("servers_json")
        batch_op.drop_column("preset_id")
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("chat_active_id")
