"""Name kept chats and remember the servers left out of each chat.

models.ChatHistory.name is set by the Keep button and lists the chat under
Chat in the workspace menu; excluded_json restores the strip's disabled
members when the chat is reopened.

Revision ID: add_chat_history_name
Revises: add_chat_history_revision
"""

from alembic import op
import sqlalchemy as sa

revision = "add_chat_history_name"
down_revision = "add_chat_history_revision"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("chat_history") as batch_op:
        batch_op.add_column(sa.Column("name", sa.String(length=100), nullable=True))
        batch_op.add_column(sa.Column("excluded_json", sa.Text(), nullable=True))


def downgrade():
    with op.batch_alter_table("chat_history") as batch_op:
        batch_op.drop_column("excluded_json")
        batch_op.drop_column("name")
