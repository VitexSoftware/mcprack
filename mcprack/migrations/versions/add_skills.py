"""Add Agent Skills distribution: enabled skills and users' selections.

Revision ID: add_skills
Revises: cascade_config_template_servers
Create Date: 2026-12-21 12:00:00.000000

"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "add_skills"
down_revision = "cascade_config_template_servers"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "skills",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("slug", sa.String(length=64), nullable=False, unique=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "user_skill_selections",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("skill_id", sa.Integer(), sa.ForeignKey("skills.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("selected_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade():
    op.drop_table("user_skill_selections")
    op.drop_table("skills")
