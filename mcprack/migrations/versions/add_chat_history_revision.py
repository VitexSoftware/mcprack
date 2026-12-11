"""Add a revision to saved chats for concurrent tabs/devices.

The web chat saves after every step; a browser tab sends the revision it last
saw, so a stale tab cannot overwrite a newer conversation
(models.ChatHistory.revision, chat.history_item).

Revision ID: add_chat_history_revision
Revises: add_chat_resume_scope
"""

from alembic import op
import sqlalchemy as sa

revision = "add_chat_history_revision"
down_revision = "add_chat_resume_scope"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("chat_history") as batch_op:
        batch_op.add_column(
            sa.Column("revision", sa.Integer(), nullable=False, server_default="1")
        )


def downgrade():
    with op.batch_alter_table("chat_history") as batch_op:
        batch_op.drop_column("revision")
