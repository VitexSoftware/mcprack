"""Delete config template entries when their server is deleted.

Revision ID: cascade_config_template_servers
Revises: add_training_mode
Create Date: 2026-12-19 00:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "cascade_config_template_servers"
down_revision = "add_training_mode"
branch_labels = None
depends_on = None


_SQLITE_FK_NAME = "fk_config_template_servers_server_id_mcp_servers"


def _server_foreign_key_name(bind):
    # The constraint was created unnamed, so each server named it its own way
    # (PostgreSQL ..._server_id_fkey, MySQL/MariaDB ..._ibfk_2): ask it.
    return next(
        fk["name"]
        for fk in sa.inspect(bind).get_foreign_keys("config_template_servers")
        if fk["constrained_columns"] == ["server_id"]
    )


def _replace_server_foreign_key(ondelete):
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        # The original SQLite constraint is unnamed. Give reflected
        # constraints a deterministic name so batch mode can replace it.
        with op.batch_alter_table(
            "config_template_servers",
            naming_convention={
                "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s"
            },
        ) as batch_op:
            batch_op.drop_constraint(_SQLITE_FK_NAME, type_="foreignkey")
            batch_op.create_foreign_key(
                _SQLITE_FK_NAME,
                "mcp_servers",
                ["server_id"],
                ["id"],
                ondelete=ondelete,
            )
        return

    name = _server_foreign_key_name(bind)
    op.drop_constraint(name, "config_template_servers", type_="foreignkey")
    op.create_foreign_key(
        name,
        "config_template_servers",
        "mcp_servers",
        ["server_id"],
        ["id"],
        ondelete=ondelete,
    )


def upgrade():
    _replace_server_foreign_key("CASCADE")


def downgrade():
    _replace_server_foreign_key(None)
