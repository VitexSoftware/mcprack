"""Every hardening migration must be reversible: downgrade to its parent and
upgrade again on a real (file) database, with the schema as expected."""

from pathlib import Path

import pytest
from flask_migrate import downgrade, upgrade
from sqlalchemy import inspect

from mcprack.app import create_app
from mcprack.extensions import db

from conftest import TestConfig

# revision -> (parent revision, table, column added by the revision)
HARDENING_MIGRATIONS = [
    ("add_user_token_version", "add_user_override_env_config", "users", "token_version"),
    ("add_user_session_version", "materialize_server_permissions", "users", "session_version"),
    ("add_login_throttle", "add_user_session_version", "login_throttle", "locked_until"),
    ("add_user_mfa", "add_login_throttle", "users", "totp_secret"),
    ("add_user_mfa", "add_login_throttle", "users", "totp_enabled"),
    ("add_user_mfa", "add_login_throttle", "users", "totp_last_step"),
    ("add_user_mfa", "add_login_throttle", "users", "recovery_codes"),
    ("add_server_tool_prefix", "add_chat_presets", "mcp_servers", "tool_prefix"),
    ("add_chat_tool_approvals", "add_server_tool_prefix", "chat_tool_approvals", "tool_name"),
    ("add_chat_approval_fingerprint", "add_chat_tool_approvals", "chat_tool_approvals", "fingerprint"),
    ("add_server_request_timeout", "add_chat_approval_fingerprint", "mcp_servers", "request_timeout"),
    ("add_chat_artifacts_history", "add_server_request_timeout", "users", "chat_artifact_quota_mb"),
    ("add_chat_artifacts_history", "add_server_request_timeout", "users", "chat_history_retention_days"),
    ("add_llm_gateway", "add_user_server_preferences", "llm_usage", "cost_usd"),
    ("add_llm_gateway", "add_user_server_preferences", "llm_models", "price_output"),
    ("add_llm_reasoning_options", "add_llm_gateway", "llm_models", "reasoning_efforts"),
    ("add_llm_reasoning_options", "add_llm_gateway", "llm_models", "thinking_toggle"),
    ("add_chat_resume_scope", "add_llm_openrouter", "users", "chat_active_id"),
    ("add_chat_resume_scope", "add_llm_openrouter", "chat_history", "preset_id"),
    ("add_chat_resume_scope", "add_llm_openrouter", "chat_history", "servers_json"),
    ("add_llm_backends", "add_skills", "llm_usage", "backend"),
    ("add_training_replay", "add_llm_backends", "training_samples", "session_id"),
    ("add_training_replay", "add_llm_backends", "training_replay_steps", "verdict"),
]


@pytest.fixture
def file_app(tmp_path):
    class FileConfig(TestConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'migrate.db'}"

    app = create_app(FileConfig)
    with app.app_context():
        yield app
        db.session.remove()


def _columns(table):
    inspector = inspect(db.engine)
    if not inspector.has_table(table):
        return set()
    return {col["name"] for col in inspector.get_columns(table)}


@pytest.mark.parametrize("revision,parent,table,column", HARDENING_MIGRATIONS)
def test_migration_round_trips(file_app, revision, parent, table, column):
    # create_app() bootstraps a fresh database at head
    assert column in _columns(table)

    downgrade(revision=parent)
    assert column not in _columns(table)

    upgrade()
    assert column in _columns(table)


def test_revision_ids_fit_alembic_version_column(file_app):
    from mcprack.app import MIGRATIONS_DIR
    from alembic.script import ScriptDirectory

    revisions = ScriptDirectory(MIGRATIONS_DIR).walk_revisions()
    assert all(len(revision.revision) <= 32 for revision in revisions)


def test_legacy_fingerprint_revision_is_normalized(tmp_path):
    from sqlalchemy import text

    class FileConfig(TestConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'legacy-revision.db'}"

    app = create_app(FileConfig)
    with app.app_context():
        with db.engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE alembic_version "
                    "SET version_num = 'add_chat_tool_approval_fingerprint'"
                )
            )
        db.session.remove()

    restarted_app = create_app(FileConfig)
    with restarted_app.app_context():
        with db.engine.connect() as connection:
            revision = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
        assert revision == "add_chat_approval_fingerprint"
        db.session.remove()


def test_debian_postinst_fails_if_database_migration_fails():
    postinst = (Path(__file__).parents[1] / "debian" / "postinst").read_text()

    migration_command = "FLASK_APP=mcprack.app:create_app python3 -m flask db upgrade"
    assert migration_command in postinst
    migration_block = postinst.split(migration_command, 1)[1].split("\n    fi", 1)[0]
    assert "exit 1" in migration_block
    assert '2>/dev/null' not in migration_block


def test_materialize_server_permissions_keeps_everybodys_current_access(file_app):
    """The data migration behind the fail-closed default (audit A-06): a user
    with no rows gets an explicit grant for every ENABLED server, a user that
    already has rows is untouched, and re-running does not duplicate."""
    from sqlalchemy import text

    downgrade(revision="add_user_token_version")
    with db.engine.begin() as conn:
        conn.execute(text("INSERT INTO users (id, username, auth_type, is_admin, is_active, token_version) VALUES "
                          "(1, 'open', 'local', 0, 1, 5), (2, 'curated', 'local', 0, 1, 6)"))
        conn.execute(text("INSERT INTO mcp_servers (id, name, label, transport, allow_user_override, enabled) VALUES "
                          "(10, 'a', 'A', 'stdio', 1, 1), (11, 'b', 'B', 'stdio', 1, 1), (12, 'off', 'Off', 'stdio', 1, 0)"))
        conn.execute(text("INSERT INTO user_server_permissions (user_id, server_id, is_allowed) VALUES (2, 10, 0)"))

    upgrade()

    def rows():
        with db.engine.connect() as conn:
            return sorted(
                (r[0], r[1], bool(r[2]))
                for r in conn.execute(text("SELECT user_id, server_id, is_allowed FROM user_server_permissions"))
            )

    assert rows() == [(1, 10, True), (1, 11, True), (2, 10, False)]

    downgrade(revision="add_user_token_version")  # a no-op for data
    upgrade()
    assert rows() == [(1, 10, True), (1, 11, True), (2, 10, False)]  # not duplicated


def test_add_user_mfa_leaves_existing_accounts_without_a_second_factor(file_app):
    """The upgrade from a release without MFA: every existing account keeps
    working with the password alone (MFA off, nothing stored), and the
    migration can be undone without losing the account."""
    from sqlalchemy import text

    downgrade(revision="add_login_throttle")
    assert "totp_enabled" not in _columns("users")
    with db.engine.begin() as conn:
        conn.execute(text("INSERT INTO users (id, username, auth_type, is_admin, is_active, token_version, session_version) "
                          "VALUES (1, 'old', 'local', 1, 1, 5, 7)"))

    upgrade()

    with db.engine.begin() as conn:
        row = conn.execute(text("SELECT totp_enabled, totp_last_step, totp_secret, recovery_codes, is_admin FROM users WHERE id = 1")).one()
    assert not row.totp_enabled and row.totp_last_step == 0 and row.totp_secret is None and row.recovery_codes is None
    assert row.is_admin  # untouched

    downgrade(revision="add_login_throttle")
    with db.engine.begin() as conn:
        assert conn.execute(text("SELECT username FROM users WHERE id = 1")).scalar() == "old"
    upgrade()


def test_tool_prefix_migration_fills_existing_servers_in_id_order(file_app):
    """Existing servers get their prefix from the name; on a clash the older
    server keeps the plain one (vitex#218)."""
    from sqlalchemy import text

    downgrade(revision="add_chat_presets")
    with db.engine.begin() as connection:
        for name in ("mcp-server-email", "email", "mcprack-management"):
            connection.execute(
                text("INSERT INTO mcp_servers (uuid, name, label, transport, command, enabled, allow_user_override) "
                     "VALUES (:uuid, :name, :name, 'stdio', '/bin/true', 1, 1)"),
                {"uuid": name, "name": name},
            )
    upgrade()
    with db.engine.connect() as connection:
        rows = connection.execute(text("SELECT name, tool_prefix FROM mcp_servers ORDER BY id")).all()
    assert rows == [("mcp-server-email", "email"), ("email", "email_2"), ("mcprack-management", "management")]


@pytest.mark.parametrize("catalog_exists", [False, True])
def test_oauth_startup_allows_cli_upgrade_of_old_schema(tmp_path, catalog_exists, capsys):
    class FileConfig(TestConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'oauth-upgrade.db'}"
        OAUTH_ENABLED = catalog_exists

    old_app = create_app(FileConfig)
    with old_app.app_context():
        downgrade(revision="add_chat_presets")
        db.session.remove()

    class OAuthConfig(FileConfig):
        OAUTH_ENABLED = True

    app = create_app(OAuthConfig)
    assert "flask db upgrade" in capsys.readouterr().err
    with app.app_context():
        assert "tool_prefix" not in _columns("mcp_servers")

    result = app.test_cli_runner().invoke(args=["db", "upgrade"])
    assert result.exit_code == 0, result.output

    restarted_app = create_app(OAuthConfig)
    with restarted_app.app_context():
        from mcprack.management_mcp import CATALOG_NAME
        from mcprack.models import McpServer

        assert "tool_prefix" in _columns("mcp_servers")
        server = McpServer.query.filter_by(name=CATALOG_NAME).one()
        assert server.tool_prefix == "management"
        db.session.remove()
