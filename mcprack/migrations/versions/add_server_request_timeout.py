"""Add a per-server MCP request timeout.

Revision ID: add_server_request_timeout
Revises: add_chat_approval_fingerprint
"""

from alembic import op
import sqlalchemy as sa

revision = "add_server_request_timeout"
down_revision = "add_chat_approval_fingerprint"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("mcp_servers") as batch_op:
        batch_op.add_column(sa.Column("request_timeout", sa.Float(), nullable=True))


def downgrade():
    with op.batch_alter_table("mcp_servers") as batch_op:
        batch_op.drop_column("request_timeout")
