"""Bind chat tool approvals to the tool and server they were given for.

An approval made before this revision has no fingerprint and therefore no
longer counts: the user is asked once more (vitex#265).

Revision ID: add_chat_tool_approval_fingerprint
Revises: add_chat_tool_approvals
"""

from alembic import op
import sqlalchemy as sa

revision = "add_chat_tool_approval_fingerprint"
down_revision = "add_chat_tool_approvals"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("chat_tool_approvals") as batch:
        batch.add_column(sa.Column("fingerprint", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("created_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    with op.batch_alter_table("chat_tool_approvals") as batch:
        batch.drop_column("created_at")
        batch.drop_column("fingerprint")
