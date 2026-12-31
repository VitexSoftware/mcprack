"""Pin saved chats to the top of the chat session list.

models.ChatHistory.pinned is toggled from the chat sidebar
(chat.history_pin); pinned chats sort before the date groups.

Revision ID: add_chat_history_pinned
Revises: add_chat_history_name
"""

from alembic import op
import sqlalchemy as sa

revision = "add_chat_history_pinned"
down_revision = "add_chat_history_name"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("chat_history") as batch_op:
        batch_op.add_column(
            sa.Column("pinned", sa.Boolean(), nullable=False, server_default=sa.false())
        )


def downgrade():
    with op.batch_alter_table("chat_history") as batch_op:
        batch_op.drop_column("pinned")
