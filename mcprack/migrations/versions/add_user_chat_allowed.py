"""Add users.chat_allowed.

Whether the user may use the web chat (/chat) with the recommended LLM.
Administrators switch it per user; it defaults to allowed, so the chat is
ready for everybody as soon as an LLM is configured.

Revision ID: add_user_chat_allowed
Revises: add_user_server_access_requests
Create Date: 2026-12-01 00:30:00.000000

"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "add_user_chat_allowed"
down_revision = "add_user_server_access_requests"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(sa.Column("chat_allowed", sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade():
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("chat_allowed")
