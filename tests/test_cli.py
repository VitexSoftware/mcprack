from unittest.mock import patch

from mcprack import secret_store
from mcprack.extensions import db
from mcprack.models import McpServer, User


def _make_user(username="alice", admin=False, active=True):
    user = User(username=username, auth_type="local", is_admin=admin, is_active_flag=active)
    user.set_password("secret")
    db.session.add(user)
    db.session.commit()
    return user


def _make_server(name="jenkins", enabled=True, env_var_names=None):
    server = McpServer(name=name, label=name.title(), transport="stdio", command="/bin/true", enabled=enabled)
    if env_var_names is not None:
        server.env_var_names = env_var_names
    db.session.add(server)
    db.session.commit()
    return server


def test_user_create_and_list(app):
    with app.app_context():
        runner = app.test_cli_runner()

        result = runner.invoke(args=["user", "create", "--username", "bob", "--password", "a-long-enough-pass-1", "--admin"])
        assert result.exit_code == 0, result.output

        user = User.query.filter_by(username="bob").first()
        assert user is not None
        assert user.is_admin is True
        assert user.check_password("a-long-enough-pass-1")

        result = runner.invoke(args=["user", "list"])
        assert "bob" in result.output
        assert "admin" in result.output


def test_user_create_duplicate_fails(app):
    with app.app_context():
        _make_user("bob")
        runner = app.test_cli_runner()
        result = runner.invoke(args=["user", "create", "--username", "bob", "--password", "a-long-enough-pass-1"])
        assert result.exit_code != 0
        assert "already exists" in result.output


def test_user_passwd_promote_demote_enable_disable(app):
    with app.app_context():
        _make_user("carol")
        runner = app.test_cli_runner()

        result = runner.invoke(args=["user", "passwd", "carol", "--password", "another-long-pass-2"])
        assert result.exit_code == 0, result.output
        assert User.query.filter_by(username="carol").first().check_password("another-long-pass-2")

        runner.invoke(args=["user", "promote", "carol"])
        assert User.query.filter_by(username="carol").first().is_admin is True

        runner.invoke(args=["user", "demote", "carol"])
        assert User.query.filter_by(username="carol").first().is_admin is False

        runner.invoke(args=["user", "disable", "carol"])
        assert User.query.filter_by(username="carol").first().is_active_flag is False

        runner.invoke(args=["user", "enable", "carol"])
        assert User.query.filter_by(username="carol").first().is_active_flag is True


def test_user_delete(app):
    with app.app_context():
        _make_user("dave")
        runner = app.test_cli_runner()
        result = runner.invoke(args=["user", "delete", "dave", "--yes"])
        assert result.exit_code == 0, result.output
        assert User.query.filter_by(username="dave").first() is None


def test_user_commands_fail_for_unknown_username(app):
    with app.app_context():
        runner = app.test_cli_runner()
        for args in (
            ["user", "passwd", "ghost", "--password", "x"],
            ["user", "enable", "ghost"],
            ["user", "disable", "ghost"],
            ["user", "promote", "ghost"],
            ["user", "demote", "ghost"],
            ["user", "delete", "ghost", "--yes"],
        ):
            result = runner.invoke(args=args)
            assert result.exit_code != 0
            assert "No such user" in result.output


def test_server_list_show_enable_disable(app):
    with app.app_context():
        _make_server("jenkins", enabled=True)
        runner = app.test_cli_runner()

        result = runner.invoke(args=["server", "list"])
        assert "jenkins" in result.output
        assert "enabled" in result.output

        result = runner.invoke(args=["server", "show", "jenkins"])
        assert "name:        jenkins" in result.output

        runner.invoke(args=["server", "disable", "jenkins"])
        assert McpServer.query.filter_by(name="jenkins").first().enabled is False

        runner.invoke(args=["server", "enable", "jenkins"])
        assert McpServer.query.filter_by(name="jenkins").first().enabled is True


def test_server_edit_updates_config_and_keys(app):
    with app.app_context(), patch("mcprack.secret_store.is_vaultwarden_configured", return_value=False):
        server = _make_server("jenkins", enabled=True)
        server.env_config = {"OLD": "value"}
        server.env_var_names = ["API_TOKEN"]
        server.required_env_keys = ["OLD"]
        db.session.commit()
        secret_store.save_server_secrets(server, {"API_TOKEN": "abc123", "UNUSED": "x"})

        runner = app.test_cli_runner()
        result = runner.invoke(
            args=[
                "server",
                "edit",
                "jenkins",
                "--label",
                "Jenkins CI",
                "--category",
                "CI",
                "--disabled",
                "--disallow-user-override",
                "--set-env",
                "JENKINS_URL=https://ci.example.com",
                "--unset-env",
                "OLD",
                "--add-secret-key",
                "JENKINS_TOKEN",
                "--remove-secret-key",
                "API_TOKEN",
                "--add-required-key",
                "JENKINS_URL",
                "--remove-required-key",
                "OLD",
                "--arg",
                "--foo",
                "--arg",
                "bar",
            ]
        )
        assert result.exit_code == 0, result.output
        assert "updated" in result.output

        server = McpServer.query.filter_by(name="jenkins").first()
        assert server.label == "Jenkins CI"
        assert server.category == "CI"
        assert server.enabled is False
        assert server.allow_user_override is False
        assert server.env_config == {"JENKINS_URL": "https://ci.example.com"}
        assert server.env_var_names == ["JENKINS_TOKEN"]
        assert server.required_env_keys == ["JENKINS_URL"]
        assert server.args == ["--foo", "bar"]

        secrets_after = secret_store.load_server_secrets(server)
        assert "API_TOKEN" not in secrets_after


def test_server_edit_fails_with_wrong_transport_options(app):
    with app.app_context():
        server = McpServer(name="httpsvc", label="HTTPSvc", transport="http", url="https://example.com")
        db.session.add(server)
        db.session.commit()

        runner = app.test_cli_runner()
        result = runner.invoke(args=["server", "edit", "httpsvc", "--command", "/bin/echo"])
        assert result.exit_code != 0
        assert "not applicable" in result.output


def test_server_edit_requires_key_value_for_set_env(app):
    with app.app_context():
        _make_server("jenkins")
        runner = app.test_cli_runner()
        result = runner.invoke(args=["server", "edit", "jenkins", "--set-env", "BROKEN"])
        assert result.exit_code != 0
        assert "expects KEY=VALUE" in result.output


def test_server_delete_clears_secrets(app):
    with app.app_context(), patch("mcprack.secret_store.is_vaultwarden_configured", return_value=False):
        server = _make_server("jenkins", env_var_names=["API_TOKEN"])
        secret_store.save_server_secrets(server, {"API_TOKEN": "abc123"})
        db.session.commit()

        runner = app.test_cli_runner()
        result = runner.invoke(args=["server", "delete", "jenkins", "--yes"])
        assert result.exit_code == 0, result.output
        assert McpServer.query.filter_by(name="jenkins").first() is None


def test_server_commands_fail_for_unknown_name(app):
    with app.app_context():
        runner = app.test_cli_runner()
        for args in (
            ["server", "show", "ghost"],
            ["server", "enable", "ghost"],
            ["server", "disable", "ghost"],
            ["server", "edit", "ghost", "--label", "x"],
        ):
            result = runner.invoke(args=args)
            assert result.exit_code != 0
            assert "No such MCP server" in result.output


def test_secret_set_list_unset(app):
    with app.app_context(), patch("mcprack.secret_store.is_vaultwarden_configured", return_value=False):
        _make_server("jenkins", env_var_names=["API_TOKEN"])
        runner = app.test_cli_runner()

        result = runner.invoke(args=["secret", "list", "jenkins"])
        assert "API_TOKEN\tunset" in result.output

        result = runner.invoke(args=["secret", "set", "jenkins", "API_TOKEN", "--value", "s3cr3t"])
        assert result.exit_code == 0, result.output

        server = McpServer.query.filter_by(name="jenkins").first()
        assert secret_store.load_server_secrets(server) == {"API_TOKEN": "s3cr3t"}

        result = runner.invoke(args=["secret", "list", "jenkins"])
        assert "API_TOKEN\tset" in result.output

        result = runner.invoke(args=["secret", "unset", "jenkins", "API_TOKEN"])
        assert result.exit_code == 0, result.output
        assert secret_store.load_server_secrets(server) == {}


def test_secret_set_refuses_an_undeclared_key(app):
    """Only declared secret keys are read back when the server starts; a value
    stored under any other name would sit in the store unused - and could not
    be listed or unset either."""
    with app.app_context(), patch("mcprack.secret_store.is_vaultwarden_configured", return_value=False):
        _make_server("jenkins", env_var_names=["API_TOKEN"])
        runner = app.test_cli_runner()

        result = runner.invoke(args=["secret", "set", "jenkins", "OTHER_TOKEN", "--value", "x"])

        assert result.exit_code != 0
        assert "not a declared secret" in result.output
        assert "--add-secret-key OTHER_TOKEN" in result.output
        server = McpServer.query.filter_by(name="jenkins").first()
        assert secret_store.load_server_secrets(server) == {}


def test_secret_unset_unknown_key_fails(app):
    with app.app_context(), patch("mcprack.secret_store.is_vaultwarden_configured", return_value=False):
        _make_server("jenkins", env_var_names=["API_TOKEN"])
        runner = app.test_cli_runner()
        result = runner.invoke(args=["secret", "unset", "jenkins", "NOPE"])
        assert result.exit_code != 0
        assert "is not set" in result.output


def test_secret_backend_reports_vaultwarden_when_configured(app):
    with app.app_context(), patch("mcprack.secret_store.is_vaultwarden_configured", return_value=True):
        runner = app.test_cli_runner()
        result = runner.invoke(args=["secret", "backend"])
        assert "Vaultwarden" in result.output


def test_secret_backend_reports_local_when_not_configured(app):
    with app.app_context(), patch("mcprack.secret_store.is_vaultwarden_configured", return_value=False):
        runner = app.test_cli_runner()
        result = runner.invoke(args=["secret", "backend"])
        assert "Local encrypted fallback" in result.output


def test_server_import_env_splits_plain_and_secret(app, tmp_path):
    with app.app_context(), patch("mcprack.secret_store.is_vaultwarden_configured", return_value=False):
        _make_server("jenkins")
        dotenv_file = tmp_path / "sample.env"
        dotenv_file.write_text('JENKINS_URL=https://ci.example.com\nAPI_TOKEN="s3cr3t"\n# comment\n\n')

        runner = app.test_cli_runner()
        result = runner.invoke(args=["server", "import-env", "jenkins", str(dotenv_file)])
        assert result.exit_code == 0, result.output
        assert "Plain:  JENKINS_URL" in result.output
        assert "Secret: API_TOKEN" in result.output

        server = McpServer.query.filter_by(name="jenkins").first()
        assert server.env_config == {"JENKINS_URL": "https://ci.example.com"}
        assert server.env_var_names == ["API_TOKEN"]
        assert secret_store.load_server_secrets(server) == {"API_TOKEN": "s3cr3t"}


def test_server_import_env_no_overwrite_skips_existing(app, tmp_path):
    with app.app_context(), patch("mcprack.secret_store.is_vaultwarden_configured", return_value=False):
        server = _make_server("jenkins")
        server.env_config = {"JENKINS_URL": "https://old.example.com"}
        db.session.commit()

        dotenv_file = tmp_path / "sample.env"
        dotenv_file.write_text("JENKINS_URL=https://new.example.com\n")

        runner = app.test_cli_runner()
        result = runner.invoke(
            args=["server", "import-env", "jenkins", str(dotenv_file), "--no-overwrite"]
        )
        assert result.exit_code == 0, result.output
        assert "Skipped" in result.output
        assert "JENKINS_URL" in result.output

        server = McpServer.query.filter_by(name="jenkins").first()
        assert server.env_config == {"JENKINS_URL": "https://old.example.com"}


def test_server_import_env_reclassifies_existing_key(app, tmp_path):
    with app.app_context(), patch("mcprack.secret_store.is_vaultwarden_configured", return_value=False):
        server = _make_server("jenkins")
        server.env_config = {"API_TOKEN": "plain-oops"}
        db.session.commit()

        dotenv_file = tmp_path / "sample.env"
        dotenv_file.write_text("API_TOKEN=now-a-secret\n")

        runner = app.test_cli_runner()
        result = runner.invoke(args=["server", "import-env", "jenkins", str(dotenv_file)])
        assert result.exit_code == 0, result.output

        server = McpServer.query.filter_by(name="jenkins").first()
        assert server.env_config == {}
        assert server.env_var_names == ["API_TOKEN"]
        assert secret_store.load_server_secrets(server) == {"API_TOKEN": "now-a-secret"}


def test_server_import_env_unknown_server_fails(app, tmp_path):
    with app.app_context():
        dotenv_file = tmp_path / "sample.env"
        dotenv_file.write_text("X=1\n")
        runner = app.test_cli_runner()
        result = runner.invoke(args=["server", "import-env", "ghost", str(dotenv_file)])
        assert result.exit_code != 0
        assert "No such MCP server" in result.output


def test_user_token_create_prints_raw_token_once(app):
    from mcprack.models import ApiToken

    with app.app_context():
        user = _make_user("tok")
        runner = app.test_cli_runner()
        result = runner.invoke(args=[
            "user", "token", "create", "tok", "--name", "agent",
            "--scope", "proxy:access", "--scope", "config:read", "--expires-in-days", "30",
        ])
        assert result.exit_code == 0, result.output
        raw = result.stdout.strip().splitlines()[-1]
        assert raw.startswith("mcpk_")
        token = ApiToken.query.filter_by(user_id=user.id).one()
        assert token.name == "agent"
        assert sorted(token.scope_list) == ["config:read", "proxy:access"]
        assert token.expires_at is not None
        assert raw not in result.stderr


def test_user_token_create_output_file_is_private(app, tmp_path):
    import os
    import stat

    with app.app_context():
        _make_user("tok")
        out = tmp_path / "t.token"
        runner = app.test_cli_runner()
        result = runner.invoke(args=["user", "token", "create", "tok", "--name", "x", "--no-expiry", "--output", str(out)])
        assert result.exit_code == 0, result.output
        assert "mcpk_" not in result.output
        assert out.read_text().startswith("mcpk_")
        assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
        assert "expires: never" in result.output


def test_user_token_create_rejects_bad_input(app):
    with app.app_context():
        _make_user("tok")
        runner = app.test_cli_runner()
        bad_scope = runner.invoke(args=["user", "token", "create", "tok", "--name", "x", "--scope", "nope"])
        assert bad_scope.exit_code != 0 and "Unknown scope" in bad_scope.output
        not_admin = runner.invoke(args=["user", "token", "create", "tok", "--name", "x", "--scope", "admin:read"])
        assert not_admin.exit_code != 0
        both = runner.invoke(args=["user", "token", "create", "tok", "--name", "x", "--no-expiry", "--expires-in-days", "5"])
        assert both.exit_code != 0
        missing = runner.invoke(args=["user", "token", "create", "ghost", "--name", "x"])
        assert missing.exit_code != 0


def test_user_token_list_and_revoke(app):
    from mcprack.models import ApiToken

    with app.app_context():
        user = _make_user("tok")
        runner = app.test_cli_runner()
        runner.invoke(args=["user", "token", "create", "tok", "--name", "first"])
        token = ApiToken.query.filter_by(user_id=user.id).one()
        listed = runner.invoke(args=["user", "token", "list", "tok"])
        assert "first" in listed.output and "active" in listed.output
        revoked = runner.invoke(args=["user", "token", "revoke", "tok", str(token.id)])
        assert revoked.exit_code == 0
        assert db.session.get(ApiToken, token.id).is_revoked
        assert "No active tokens" in runner.invoke(args=["user", "token", "list", "tok"]).output
        assert "revoked" in runner.invoke(args=["user", "token", "list", "tok", "--all"]).output
        other = _make_user("other")
        assert runner.invoke(args=["user", "token", "revoke", "other", str(token.id)]).exit_code != 0
