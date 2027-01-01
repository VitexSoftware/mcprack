"""Command-line administration for mcprack: user accounts, MCP catalog
servers, and their per-server credential (secret env var) values.

Invoked via `flask --app mcprack.app:create_app <group> <command>` (or the
`mcprack` launcher script / console entry point, which forwards its
arguments here). Kept separate from
app.py's own top-level create-admin/audit-archive commands, which existing
scripts (debian/postinst) already call by name and must keep working
unchanged.
"""

import json
import os
import re
from pathlib import Path

import click
from dotenv import dotenv_values
from flask import current_app
from flask.cli import AppGroup

from . import accounts
from . import admin
from . import catalog
from . import chat_artifacts
from . import env_policy
from . import health
from . import passwords
from . import secret_store
from . import server_instances
from . import vaultwarden
from .env_detection import looks_sensitive_name
from .extensions import db
from .models import ChatPreset, ChatPresetServer, ConfigTemplate, ConfigTemplateServer, McpServer, User, UserServerSelection


def _parse_key_value_pair(raw_value, option_name):
    if "=" not in raw_value:
        raise click.ClickException(f"{option_name} expects KEY=VALUE, got '{raw_value}'.")
    key, value = raw_value.split("=", 1)
    key = key.strip()
    if not key:
        raise click.ClickException(f"{option_name} expects non-empty KEY in KEY=VALUE.")
    return key, value


user_cli = AppGroup("user", help="Manage mcprack user accounts.")
server_cli = AppGroup("server", help="Manage MCP catalog servers.")
secret_cli = AppGroup("secret", help="Manage a server's credential (secret env var) values.")

# Subgroups of `user`: everything an admin needs to fully configure a
# non-technical user's MCP config without that user ever logging in — the
# CLI equivalent of Admin → Users → edit, sharing the same underlying
# helpers (admin.py, catalog.py, secret_store.py) as the web UI so both
# stay consistent.
user_server_cli = AppGroup("server", help="Manage which MCP servers a user may use / has selected.")
user_override_cli = AppGroup("override", help="Manage a user's individual (per-user) credential values.")
user_config_cli = AppGroup("config", help="Show or export a user's generated MCP client config.")
user_preset_cli = AppGroup(
    "preset",
    help="Manage a user's presets: named server subsets, each with its own aggregate MCP URL.",
)
user_cli.add_command(user_server_cli, name="server")
user_cli.add_command(user_preset_cli, name="preset")
user_cli.add_command(user_override_cli, name="override")
user_cli.add_command(user_config_cli, name="config")

template_cli = AppGroup("template", help="Manage reusable server ACL/selection presets for users.")


def _get_user_or_fail(username):
    user = User.query.filter_by(username=username).first()
    if not user:
        raise click.ClickException(f"No such user: '{username}'.")
    return user


def _get_server_or_fail(name):
    server = McpServer.query.filter_by(name=name).first()
    if not server:
        raise click.ClickException(f"No such MCP server: '{name}'.")
    return server


def _get_catalog_server_or_fail(name):
    """For commands that change a server's configuration or defaults: those of
    a private instance come from its parent."""
    server = _get_server_or_fail(name)
    if server.is_instance:
        raise click.ClickException(
            f"'{name}' is a private instance; change the server '{server.parent.name}' instead."
        )
    return server


def _get_template_or_fail(name):
    template = ConfigTemplate.query.filter_by(name=name).first()
    if not template:
        raise click.ClickException(f"No such template: '{name}'.")
    return template


def _with_public_request(build):
    """Proxy URLs can only be built inside a request context, which a CLI
    invocation never has. If PUBLIC_BASE_URL is configured, fake one with that
    as the host; a plain RuntimeError from Flask otherwise becomes a clear,
    actionable error instead of a raw traceback."""
    base_url = current_app.config.get("PUBLIC_BASE_URL")
    try:
        if base_url:
            with current_app.test_request_context(base_url=base_url):
                return build()
        return build()
    except RuntimeError as exc:
        raise click.ClickException(
            f"Could not build a config URL outside a web request ({exc}). Set "
            "PUBLIC_BASE_URL (e.g. https://mcprack.example.com) in /etc/mcprack/env "
            "so the CLI can build the servers' proxy URLs."
        )


def _build_user_config_or_fail(user, client, mode="servers"):
    """catalog._build_client_config_json builds absolute proxy URLs (see
    catalog.py), so it runs inside the faked request of _with_public_request."""
    return _with_public_request(lambda: catalog._build_client_config_json(client, user=user, mode=mode))


# The relay routes that carry no credential in the URL: the caller has to send
# Authorization: Bearer (an OAuth token, or an API token with proxy:access).
_TOKENLESS_RELAY_PATH = re.compile(r"/proxy/mcp/(?:aggregate/p/\d+|\d+)/?$")


@user_cli.command("list")
def user_list():
    """List all user accounts."""
    users = User.query.order_by(User.username).all()
    if not users:
        click.echo("No users.")
        return
    for u in users:
        flags = []
        if u.is_admin:
            flags.append("admin")
        if not u.is_active_flag:
            flags.append("disabled")
        flag_str = f" [{', '.join(flags)}]" if flags else ""
        click.echo(f"{u.id}\t{u.username}\t{u.auth_type}\t{u.email or '-'}{flag_str}")


@user_cli.command("uid")
@click.argument("username")
def user_uid(username):
    """Print the {MCPRACK_USER_UID} value of an account."""
    click.echo(_get_user_or_fail(username).data_uid)


@user_cli.command("create")
@click.option("--username", prompt=True)
@click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
@click.option("--email", default="")
@click.option("--admin", is_flag=True, help="Grant admin privileges.")
def user_create(username, password, email, admin):
    """Create a local user account."""
    if User.query.filter_by(username=username).first():
        raise click.ClickException(f"User '{username}' already exists.")
    problem = passwords.check_strength(password, username)
    if problem:
        raise click.ClickException(problem)
    user = User(username=username, email=email, auth_type="local", is_admin=admin)
    user.set_password(password)
    db.session.add(user)
    accounts.provision_starter_group(user)
    db.session.commit()
    click.echo(f"User '{username}' created{' (admin)' if admin else ''}.")


@user_cli.command("starter-group")
@click.argument("username", required=False)
@click.option("--all", "everybody", is_flag=True, help="Every account.")
def user_starter_group(username, everybody):
    """Give an existing account the "MCPRack" group (server mcprack-management)
    that new accounts get, so an AI agent can manage mcprack for its owner.
    An explicit deny of the server is kept."""
    if bool(username) == everybody:
        raise click.UsageError("Give USERNAME or --all.")
    users = User.query.order_by(User.username).all() if everybody else [_get_user_or_fail(username)]
    for user in users:
        result = accounts.provision_starter_group(user)
        if result == "unavailable":
            raise click.ClickException(
                "No enabled mcprack-management server (it is registered with OAUTH_ENABLED=true)."
            )
        db.session.commit()
        click.echo(f"{user.username}\t{result}")


@user_cli.command("delete")
@click.argument("username")
@click.confirmation_option(prompt="This permanently deletes the user and their selections/overrides. Continue?")
def user_delete(username):
    """Delete a user account."""
    user = _get_user_or_fail(username)
    accounts.stop_processes(user)
    server_instances.teardown_all(user.owned_servers)
    user_id = user.id
    db.session.delete(user)
    db.session.commit()
    chat_artifacts.remove_user(user_id)
    click.echo(f"User '{username}' deleted.")


@user_cli.command("passwd")
@click.argument("username")
@click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
def user_passwd(username, password):
    """Reset a local user's password."""
    user = _get_user_or_fail(username)
    if user.auth_type != "local":
        raise click.ClickException(
            f"User '{username}' authenticates via {user.auth_type}, not a local password."
        )
    problem = passwords.check_strength(password, username)
    if problem:
        raise click.ClickException(problem)
    user.set_password(password)
    accounts.invalidate_sessions(user)
    db.session.commit()
    click.echo(f"Password updated for '{username}'.")


@user_cli.command("enable")
@click.argument("username")
def user_enable(username):
    """Re-enable a disabled user account."""
    user = _get_user_or_fail(username)
    user.is_active_flag = True
    db.session.commit()
    click.echo(f"User '{username}' enabled.")


@user_cli.command("disable")
@click.argument("username")
def user_disable(username):
    """Disable a user account (blocks login without deleting it)."""
    user = _get_user_or_fail(username)
    user.is_active_flag = False
    db.session.commit()
    accounts.stop_processes(user)
    click.echo(f"User '{username}' disabled.")


@user_cli.command("revoke-tokens")
@click.argument("username")
def user_revoke_tokens(username):
    """Revoke a user's MCP proxy URLs, API tokens and OAuth tokens and stop
    their running MCP servers (the account itself stays usable)."""
    user = _get_user_or_fail(username)
    accounts.revoke_tokens(user)
    db.session.commit()
    accounts.stop_processes(user)
    click.echo(f"All tokens of '{username}' revoked; they must download a new configuration.")


@user_cli.group("token")
def user_token():
    """Manage a user's personal API tokens (create, list, revoke one)."""


@user_token.command("create")
@click.argument("username")
@click.option("--name", required=True, help="Token name, shown in the token list.")
@click.option(
    "--scope", "scopes", multiple=True, metavar="SCOPE",
    help="Restrict the token to this scope (repeatable). Omit for an unrestricted token.",
)
@click.option(
    "--expires-in-days", type=click.IntRange(min=1, max=3650), default=None,
    help="Lifetime in days (default: API_TOKEN_DEFAULT_EXPIRY_DAYS, 90).",
)
@click.option("--no-expiry", is_flag=True, help="Create a token that never expires.")
@click.option(
    "--output", type=click.Path(dir_okay=False, writable=True), default=None,
    help="Write the raw token to this file (mode 0600) instead of printing it.",
)
def user_token_create(username, name, scopes, expires_in_days, no_expiry, output):
    """Create a personal API token for USERNAME, as POST /api/v1/tokens does
    for a signed-in user. The raw token is shown only once: printed alone on
    stdout (so `$(mcprack user token create ...)` captures it) or written to
    --output, which keeps it out of the terminal and shell history.

    Example, a token for a MultiFlexi agent run (MCP proxy + LLM gateway):

      mcprack user token create vitex --name multiflexi --scope proxy:access
      --scope config:read --scope llm:access --expires-in-days 365
      --output /root/vitex.token
    """
    from datetime import datetime, timedelta, timezone

    from . import audit
    from .models import API_TOKEN_SCOPE_ALL, API_TOKEN_SCOPES, ApiToken

    user = _get_user_or_fail(username)
    name = name.strip()
    if not name:
        raise click.ClickException("--name must not be empty.")
    if no_expiry and expires_in_days is not None:
        raise click.ClickException("Use either --expires-in-days or --no-expiry, not both.")

    scope_list = sorted(set(scopes))
    unknown = [s for s in scope_list if s not in API_TOKEN_SCOPES and s != API_TOKEN_SCOPE_ALL]
    if unknown:
        raise click.ClickException(
            f"Unknown scope(s): {', '.join(unknown)}. Valid: {', '.join(API_TOKEN_SCOPES)}."
        )
    if API_TOKEN_SCOPE_ALL in scope_list:
        scope_list = []  # "*" means unrestricted, stored as NULL
    if not user.is_admin and any(s.startswith("admin:") for s in scope_list):
        raise click.ClickException(f"'{username}' is not an admin; admin:* scopes would grant nothing.")

    if no_expiry:
        expires_at = None
    else:
        days = expires_in_days or int(current_app.config.get("API_TOKEN_DEFAULT_EXPIRY_DAYS", 90))
        expires_at = datetime.now(timezone.utc) + timedelta(days=days) if days > 0 else None

    raw, token = ApiToken.generate(name, user.id, expires_at=expires_at, scopes=scope_list or None)

    if output:
        # Create the file 0600 before any secret is written to it.
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, (raw + "\n").encode())
        finally:
            os.close(fd)

    db.session.add(token)
    db.session.commit()
    audit.log_audit_event(
        "credential_access", "success", user=user,
        error_message=f"API token '{name}' created by `mcprack user token create`",
    )

    scope_text = ", ".join(scope_list) if scope_list else "unrestricted"
    expiry_text = expires_at.date().isoformat() if expires_at else "never"
    summary = f"Token #{token.id} '{name}' for '{username}' created (scopes: {scope_text}; expires: {expiry_text})."
    if output:
        click.echo(f"{summary} Written to {output}.")
    else:
        click.echo(summary, err=True)
        click.echo(raw)


@user_token.command("list")
@click.argument("username")
@click.option("--all", "show_all", is_flag=True, help="Include revoked and expired tokens.")
def user_token_list(username, show_all):
    """List USERNAME's API tokens (prefix only - the raw value is never stored)."""
    from .models import ApiToken

    user = _get_user_or_fail(username)
    tokens = ApiToken.query.filter_by(user_id=user.id).order_by(ApiToken.id).all()
    shown = 0
    for t in tokens:
        if not show_all and (t.is_revoked or t.is_expired):
            continue
        shown += 1
        state = "revoked" if t.is_revoked else ("expired" if t.is_expired else "active")
        scopes = ",".join(t.scope_list) if t.scope_list is not None else "*"
        expires = t.expires_at_utc.date().isoformat() if t.expires_at_utc else "never"
        click.echo(f"{t.id}\t{t.prefix}…\t{t.name}\t{scopes}\texpires {expires}\t{state}")
    if not shown:
        click.echo(f"No {'' if show_all else 'active '}tokens for '{username}'.")


@user_token.command("revoke")
@click.argument("username")
@click.argument("token_id", type=int)
def user_token_revoke(username, token_id):
    """Revoke one of USERNAME's API tokens by id (see `user token list`)."""
    from datetime import datetime, timezone

    from . import audit
    from .models import ApiToken

    user = _get_user_or_fail(username)
    token = ApiToken.query.filter_by(id=token_id, user_id=user.id).first()
    if token is None:
        raise click.ClickException(f"'{username}' has no token #{token_id}.")
    if token.is_revoked:
        click.echo(f"Token #{token_id} is already revoked.")
        return
    token.revoked_at = datetime.now(timezone.utc)
    db.session.commit()
    audit.log_audit_event(
        "credential_access", "success", user=user,
        error_message=f"API token '{token.name}' revoked by `mcprack user token revoke`",
    )
    click.echo(f"Token #{token_id} '{token.name}' of '{username}' revoked.")


@user_cli.command("mfa-reset")
@click.argument("username")
def user_mfa_reset(username):
    """Switch off a user's two-factor authentication (lost device and recovery
    codes) and end their sessions. The way back in for a locked-out
    administrator - it needs shell access to the server, as it should."""
    from . import mfa

    user = _get_user_or_fail(username)
    mfa.disable(user)
    accounts.invalidate_sessions(user)
    db.session.commit()
    click.echo(f"Two-factor authentication of '{username}' is off; their sessions were ended.")


@user_cli.command("mfa-status")
@click.argument("username")
def user_mfa_status(username):
    """Show whether a user has two-factor authentication and how many recovery codes are left."""
    from . import mfa

    user = _get_user_or_fail(username)
    state = "on" if mfa.is_enabled(user) else ("being set up" if mfa.is_enrolling(user) else "off")
    click.echo(f"{username}: two-factor authentication {state}; {mfa.remaining_recovery_codes(user)} recovery code(s) left")


@user_cli.command("promote")
@click.argument("username")
def user_promote(username):
    """Grant admin privileges to a user."""
    user = _get_user_or_fail(username)
    user.is_admin = True
    db.session.commit()
    click.echo(f"User '{username}' is now an admin.")


@user_cli.command("demote")
@click.argument("username")
def user_demote(username):
    """Revoke admin privileges from a user."""
    user = _get_user_or_fail(username)
    user.is_admin = False
    db.session.commit()
    click.echo(f"User '{username}' is no longer an admin.")


@user_server_cli.command("list")
@click.argument("username")
def user_server_list(username):
    """Show each enabled server's allow/deny and config-selection state for a user."""
    user = _get_user_or_fail(username)
    servers = McpServer.query.filter_by(enabled=True, parent_id=None).order_by(McpServer.name).all()
    if not servers:
        click.echo("No enabled servers.")
        return
    permission_map = admin.get_effective_permission_map(user, servers)
    selected_ids = {
        row.server_id for row in UserServerSelection.query.filter_by(user_id=user.id).all()
    }
    for s in servers:
        access = "allow" if permission_map.get(s.id, True) else "deny"
        included = "selected" if s.id in selected_ids else "-"
        click.echo(f"{s.name}\t{access}\t{included}")


@user_server_cli.command("allow")
@click.argument("username")
@click.argument("server_name")
def user_server_allow(username, server_name):
    """Allow a user to use one server, leaving their other server access unchanged."""
    user = _get_user_or_fail(username)
    server = _get_server_or_fail(server_name)
    available_servers = McpServer.query.filter_by(enabled=True, parent_id=None).all()
    permission_map = admin.get_effective_permission_map(user, available_servers)
    permission_map[server.id] = True
    admin.set_user_server_permissions(user, available_servers, permission_map)
    db.session.commit()
    click.echo(f"'{server_name}' allowed for user '{username}'.")


@user_server_cli.command("deny")
@click.argument("username")
@click.argument("server_name")
def user_server_deny(username, server_name):
    """Deny a user access to one server, leaving their other server access unchanged.
    Also drops it from their config selection, if present."""
    user = _get_user_or_fail(username)
    server = _get_server_or_fail(server_name)
    available_servers = McpServer.query.filter_by(enabled=True, parent_id=None).all()
    permission_map = admin.get_effective_permission_map(user, available_servers)
    permission_map[server.id] = False
    admin.set_user_server_permissions(user, available_servers, permission_map)
    UserServerSelection.query.filter_by(user_id=user.id, server_id=server.id).delete()
    db.session.commit()
    click.echo(f"'{server_name}' denied for user '{username}'.")


@user_server_cli.command("select")
@click.argument("username")
@click.option(
    "--server",
    "server_names",
    multiple=True,
    metavar="NAME",
    help="Server to include in the generated config (repeatable). Replaces the "
    "entire current selection; omit to clear it. Servers the user isn't "
    "allowed to use are silently skipped.",
)
def user_server_select(username, server_names):
    """Replace which servers are included in a user's generated config."""
    user = _get_user_or_fail(username)
    requested_ids = [_get_server_or_fail(name).id for name in server_names]
    final_ids = catalog.set_user_selection(user.id, requested_ids)
    db.session.commit()
    if not final_ids:
        click.echo(f"Selection for '{username}' cleared.")
        return
    names = sorted(
        s.name for s in McpServer.query.filter(McpServer.id.in_(final_ids)).all()
    )
    click.echo(f"Selection for '{username}': {', '.join(names)}")


def _get_preset_or_fail(user, name):
    preset = ChatPreset.query.filter_by(owner_id=user.id, name=name).first()
    if not preset:
        raise click.ClickException(f"User '{user.username}' has no preset '{name}'.")
    return preset


def _preset_line(user, preset):
    names = sorted(entry.server.name for entry in preset.entries if entry.server)
    selected = {row.server_id for row in UserServerSelection.query.filter_by(user_id=user.id).all()}
    missing = sorted(entry.server.name for entry in preset.entries if entry.server and entry.server_id not in selected)
    url = _with_public_request(lambda: catalog._aggregate_relay_url(user, bearer=True, preset_id=preset.id))
    line = f"{preset.id}\t{preset.name}\t{preset.scope}\t{','.join(names)}\t{url}"
    if missing:
        line += f"\t(not selected, left out: {','.join(missing)})"
    return line


@user_preset_cli.command("list")
@click.argument("username")
def user_preset_list(username):
    """List a user's own presets: id, name, scope, servers, aggregate URL (Bearer)."""
    user = _get_user_or_fail(username)
    presets = ChatPreset.query.filter_by(owner_id=user.id).order_by(ChatPreset.name).all()
    if not presets:
        click.echo(f"User '{username}' has no presets.")
        return
    for preset in presets:
        click.echo(_preset_line(user, preset))


@user_preset_cli.command("set")
@click.argument("username")
@click.argument("name")
@click.option("--server", "server_names", multiple=True, required=True, metavar="NAME",
              help="Server in the preset (repeatable); replaces the preset's servers.")
def user_preset_set(username, name, server_names):
    """Create or replace a private preset NAME of USERNAME.

    Its aggregate (/proxy/mcp/aggregate/p/<id>) serves only those servers that
    the user has also selected; the selection itself is not changed."""
    from .chat import MAX_PRESET_SERVERS, MAX_PRESETS_PER_USER

    user = _get_user_or_fail(username)
    name = name.strip()
    if not name or len(name) > 100:
        raise click.ClickException("A preset needs a name of 1 to 100 characters.")
    servers = {_get_server_or_fail(server_name) for server_name in server_names}
    if len(servers) > MAX_PRESET_SERVERS:
        raise click.ClickException(f"A preset holds at most {MAX_PRESET_SERVERS} servers.")
    allowed = catalog._allowed_enabled_server_ids(user.id)
    refused = sorted(server.name for server in servers if server.id not in allowed)
    if refused:
        raise click.ClickException(f"User '{username}' may not use: {', '.join(refused)}.")
    preset = ChatPreset.query.filter_by(owner_id=user.id, name=name).first()
    if preset is None:
        if ChatPreset.query.filter_by(owner_id=user.id).count() >= MAX_PRESETS_PER_USER:
            raise click.ClickException(f"A user keeps at most {MAX_PRESETS_PER_USER} presets.")
        preset = ChatPreset(owner_id=user.id, name=name, scope="private")
        db.session.add(preset)
    wanted = {server.id for server in servers}
    for entry in [e for e in preset.entries if e.server_id not in wanted]:
        preset.entries.remove(entry)
    for server_id in sorted(wanted - {e.server_id for e in preset.entries}):
        preset.entries.append(ChatPresetServer(server_id=server_id))
    db.session.commit()
    click.echo(_preset_line(user, preset))


@user_preset_cli.command("delete")
@click.argument("username")
@click.argument("name")
def user_preset_delete(username, name):
    """Delete one of USERNAME's presets (and stop its aggregate process)."""
    from . import composition_proxy

    user = _get_user_or_fail(username)
    preset = _get_preset_or_fail(user, name)
    preset_id = preset.id
    db.session.delete(preset)
    db.session.commit()
    try:
        composition_proxy.stop_preset_composition(user.id, preset_id)
    except composition_proxy.CompositionProxyError:
        pass
    click.echo(f"Preset '{name}' of '{username}' deleted.")


@user_override_cli.command("set")
@click.argument("username")
@click.argument("server_name")
@click.argument("pairs", nargs=-1, required=True, metavar="KEY=VALUE...")
def user_override_set(username, server_name, pairs):
    """Set one or more individual credential values for a user on a server,
    on top of any already saved (use 'override list' to check first)."""
    user = _get_user_or_fail(username)
    server = _get_server_or_fail(server_name)
    try:
        non_secret, existing_secret = secret_store.load_user_override(server, user)
        values = {**non_secret, **existing_secret}
        for raw_pair in pairs:
            key, value = _parse_key_value_pair(raw_pair, "KEY=VALUE")
            values[key] = value
        problems = env_policy.validate_override(server, values)
        if problems:
            raise click.ClickException(" ".join(problems))
        non_secret, secret = secret_store.split_override_values(
            server, values, secret_keys=existing_secret.keys()
        )
        secret_store.save_user_override(server, user, non_secret, secret)
    except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
        raise click.ClickException(str(exc))
    db.session.commit()
    click.echo(f"Set {len(pairs)} individual value(s) for '{username}' on '{server_name}'.")


@user_override_cli.command("list")
@click.argument("username")
@click.argument("server_name")
def user_override_list(username, server_name):
    """List which keys have an individual value set for a user on a server."""
    user = _get_user_or_fail(username)
    server = _get_server_or_fail(server_name)
    try:
        non_secret, secret = secret_store.load_user_override(server, user)
    except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
        raise click.ClickException(str(exc))
    if not non_secret and not secret:
        click.echo(f"No individual credentials set for '{username}' on '{server_name}'.")
        return
    for key in sorted({**non_secret, **secret}):
        click.echo(f"{key}\tset")


@user_override_cli.command("reset")
@click.argument("username")
@click.argument("server_name")
def user_override_reset(username, server_name):
    """Revert a user to the server's default credentials."""
    user = _get_user_or_fail(username)
    server = _get_server_or_fail(server_name)
    try:
        secret_store.delete_user_override(server, user)
    except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
        raise click.ClickException(str(exc))
    db.session.commit()
    click.echo(f"Reverted '{username}' to the default credentials on '{server_name}'.")


@user_config_cli.command("show")
@click.argument("username")
@click.argument("client")
@click.option("--per-server", is_flag=True, help="One URL per selected server (this is the default).")
def user_config_show(username, client, per_server):
    """Print a user's generated MCP client config (claude/copilot) to stdout."""
    user = _get_user_or_fail(username)
    config_json, _filename, error_message = _build_user_config_or_fail(user, client, "servers" if per_server else "aggregate")
    if config_json is None:
        raise click.ClickException(error_message)
    click.echo(catalog.client_config_text(client, config_json)[0])


@user_config_cli.command("verify")
@click.argument("username")
@click.argument("client", default="claude-code")
@click.option(
    "--base-url",
    default=None,
    help="Probe this origin instead of the one in the configuration - e.g. http://127.0.0.1:8912 to test "
    "mcprack itself without the reverse proxy in front of it.",
)
@click.option("--server", "only", multiple=True, metavar="NAME", help="Verify only this server (repeatable).")
@click.option("--timeout", type=float, default=60.0, show_default=True, help="Seconds allowed per server (a cold start takes a while).")
@click.option(
    "--insecure",
    is_flag=True,
    help="Allow sending the credential - the token header, or the token inside the URL of the older formats - "
    "over plain http to a non-loopback host (trusted private network only).",
)
def user_config_verify(username, client, base_url, only, timeout, insecure):
    """Check that a user's generated client config actually works.

    Does what the client will do - initialize, then tools/list - against every
    URL in the configuration, through the reverse proxy and TLS, the relay and
    the MCP server behind it. For a URL that carries no credential (the
    claude-code format, and every format when OAuth is on) a short-lived token
    (15 minutes, scope proxy:access) is created for the check and removed again.
    Exit status 0 only if every server answered with tools."""
    from datetime import datetime, timedelta, timezone
    from urllib.parse import urlsplit, urlunsplit

    from . import audit, config_formats, probe
    from .models import ApiToken

    user = _get_user_or_fail(username)
    config_json, _filename, error_message = _build_user_config_or_fail(user, client)
    if config_json is None:
        raise click.ClickException(error_message)
    document = json.loads(config_json)
    servers = next((document[key] for key in ("mcpServers", "servers", "mcp_servers") if isinstance(document.get(key), dict)), {})
    if only:
        aggregate_entries = {name: entry for name, entry in servers.items() if name in only}
        requested_backends = set(only) - set(aggregate_entries)
        selected = catalog._selected_enabled_allowed_servers(user)
        selected_by_name = {server.name: server for server in selected}
        unknown = requested_backends - set(selected_by_name)
        if unknown:
            servers = {}
        else:
            servers = aggregate_entries
            for name in sorted(requested_backends):
                server = selected_by_name[name]
                servers[name] = {
                    "url": _with_public_request(lambda server=server: catalog._signed_proxy_relay_url(user, server))
                }
    if not servers:
        raise click.ClickException("Nothing to verify: no server in that configuration" + (" matches --server." if only else "."))

    placeholder = "${" + config_formats.CLAUDE_CODE_TOKEN_VARIABLE + "}"
    temporary = None
    failures = 0
    try:
        for name, entry in sorted(servers.items()):
            url = entry.get("url") if isinstance(entry, dict) else None
            if not url:
                click.echo(f"SKIP  {name}: no URL in the configuration (a local command - nothing to probe)")
                continue
            if base_url:
                target = urlsplit(base_url)
                parts = urlsplit(url)
                url = urlunsplit((target.scheme, target.netloc, parts.path, parts.query, parts.fragment))
            bearer = None
            # The token header of the claude-code format - or a URL without a
            # credential and without that header, which is what every format
            # gets when OAuth is on: the client would log in, the check cannot.
            needs_token = placeholder in json.dumps(entry.get("headers") or {}) or bool(
                _TOKENLESS_RELAY_PATH.search(urlsplit(url).path)
            )
            if needs_token:
                if temporary is None:
                    raw, temporary = ApiToken.generate(
                        "cli-verify", user.id,
                        expires_at=datetime.now(timezone.utc) + timedelta(minutes=15), scopes=["proxy:access"],
                    )
                    db.session.add(temporary)
                    db.session.commit()
                    audit.log_audit_event(
                        "credential_access", "success", user=user,
                        error_message="temporary verification token created by `user config verify`",
                    )
                    bearer = raw
                else:
                    bearer = raw
            result = probe.probe(url, bearer=bearer, timeout=timeout, allow_insecure=insecure)
            if result.ok:
                click.echo(f"OK    {name}: {result.tools} tool(s), protocol {result.protocol or '?'}, {result.seconds:.1f}s")
            else:
                failures += 1
                click.echo(f"FAIL  {name}: {result.step}: {result.detail}")
    finally:
        if temporary is not None:
            db.session.delete(temporary)
            db.session.commit()
    if failures:
        click.echo(f"{failures} of {len(servers)} server(s) failed.")
        raise SystemExit(1)
    click.echo(f"All {len(servers)} server(s) verified.")


@user_config_cli.command("download")
@click.argument("username")
@click.argument("client")
@click.option(
    "--out",
    "out_path",
    type=click.Path(dir_okay=False),
    help="Write to this path instead of the client's default filename in the current directory.",
)
@click.option("--per-server", is_flag=True, help="One URL per selected server (this is the default).")
def user_config_download(username, client, out_path, per_server):
    """Write a user's generated MCP client config (claude/copilot) to a file."""
    user = _get_user_or_fail(username)
    config_json, filename, error_message = _build_user_config_or_fail(user, client, "servers" if per_server else "aggregate")
    if config_json is None:
        raise click.ClickException(error_message)
    target = Path(out_path) if out_path else Path(filename)
    # The file holds the user's proxy URLs, i.e. their credentials: create it
    # 0600 and tighten a pre-existing one, regardless of the umask.
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:  # closes fd, even if the next line fails
        os.fchmod(handle.fileno(), 0o600)
        handle.write(catalog.client_config_text(client, config_json)[0])
    click.echo(f"Wrote {target}")


@template_cli.command("create")
@click.argument("name")
@click.option("--label", help="Display label (defaults to name).")
@click.option("--description", default="")
def template_create(name, label, description):
    """Create an empty template (use 'template set-servers' to configure it)."""
    if ConfigTemplate.query.filter_by(name=name).first():
        raise click.ClickException(f"A template named '{name}' already exists.")
    template = ConfigTemplate(name=name, label=label or name, description=description or None)
    db.session.add(template)
    db.session.commit()
    click.echo(f"Template '{name}' created.")


@template_cli.command("list")
def template_list():
    """List all configuration templates."""
    templates = ConfigTemplate.query.order_by(ConfigTemplate.name).all()
    if not templates:
        click.echo("No templates.")
        return
    for t in templates:
        allowed = sum(1 for e in t.entries if e.is_allowed)
        selected = sum(1 for e in t.entries if e.is_selected)
        click.echo(f"{t.id}\t{t.name}\t{t.label}\t{allowed} allowed, {selected} pre-selected")


@template_cli.command("show")
@click.argument("name")
def template_show(name):
    """Show a template's label/description and per-server allow/pre-select state."""
    t = _get_template_or_fail(name)
    click.echo(f"name:        {t.name}")
    click.echo(f"label:       {t.label}")
    click.echo(f"description: {t.description or '-'}")
    if not t.entries:
        click.echo("servers:     (none configured — use 'template set-servers')")
        return
    click.echo("servers:")
    for e in sorted(t.entries, key=lambda e: e.server.name if e.server else ""):
        server_name = e.server.name if e.server else f"server#{e.server_id}"
        access = "allow" if e.is_allowed else "deny"
        selected = "selected" if e.is_selected else "-"
        click.echo(f"  {server_name}\t{access}\t{selected}")


@template_cli.command("set-servers")
@click.argument("name")
@click.option("--allow", "allow_names", multiple=True, metavar="NAME", help="Server to mark allowed (repeatable).")
@click.option("--deny", "deny_names", multiple=True, metavar="NAME", help="Server to mark denied and un-select (repeatable).")
@click.option("--select", "select_names", multiple=True, metavar="NAME", help="Server to pre-select; implies --allow (repeatable).")
@click.option("--deselect", "deselect_names", multiple=True, metavar="NAME", help="Server to stop pre-selecting, without denying it (repeatable).")
def template_set_servers(name, allow_names, deny_names, select_names, deselect_names):
    """Incrementally edit which servers a template allows/pre-selects.
    Servers not mentioned keep their current state (new servers default to
    allowed, not pre-selected)."""
    template = _get_template_or_fail(name)
    entries = {e.server_id: e for e in template.entries}

    def _entry_for(server_name):
        server = _get_server_or_fail(server_name)
        entry = entries.get(server.id)
        if entry is None:
            entry = ConfigTemplateServer(
                template_id=template.id, server_id=server.id, is_allowed=True, is_selected=False
            )
            db.session.add(entry)
            entries[server.id] = entry
        return entry

    for n in allow_names:
        _entry_for(n).is_allowed = True
    for n in select_names:
        entry = _entry_for(n)
        entry.is_allowed = True
        entry.is_selected = True
    for n in deselect_names:
        _entry_for(n).is_selected = False
    for n in deny_names:
        entry = _entry_for(n)
        entry.is_allowed = False
        entry.is_selected = False

    db.session.commit()
    click.echo(f"Template '{name}' updated.")


@template_cli.command("delete")
@click.argument("name")
@click.confirmation_option(prompt="This permanently deletes the template. Continue?")
def template_delete_cmd(name):
    """Delete a template. Users it was previously applied to are unaffected."""
    template = _get_template_or_fail(name)
    db.session.delete(template)
    db.session.commit()
    click.echo(f"Template '{name}' deleted.")


@template_cli.command("apply")
@click.argument("name")
@click.argument("username")
def template_apply(name, username):
    """Apply a template's server ACL + selection to a user. Individual
    credentials the user already has keep working unchanged."""
    template = _get_template_or_fail(name)
    user = _get_user_or_fail(username)
    admin.apply_template_to_user(user, template)
    db.session.commit()
    click.echo(f"Applied template '{name}' to user '{username}'.")


@server_cli.command("list")
def server_list():
    """List all MCP catalog servers."""
    servers = McpServer.query.order_by(McpServer.name).all()
    if not servers:
        click.echo("No servers.")
        return
    for s in servers:
        state = "enabled" if s.enabled else "disabled"
        click.echo(f"{s.id}\t{s.name}\t{s.transport}\t{state}\t{s.category or '-'}")


@server_cli.command("show")
@click.argument("name")
def server_show(name):
    """Show a server's non-secret configuration."""
    s = _get_server_or_fail(name)
    click.echo(f"name:        {s.name}")
    click.echo(f"label:       {s.label}")
    click.echo(f"transport:   {s.transport}")
    click.echo(f"request timeout: {s.request_timeout:g}s" if s.request_timeout is not None else "request timeout: deployment default")
    click.echo(f"enabled:     {s.enabled}")
    click.echo(f"category:    {s.category or '-'}")
    if s.transport == "stdio":
        click.echo(f"command:     {s.command}")
        click.echo(f"args:        {s.args}")
    else:
        click.echo(f"url:         {s.url}")
        click.echo(f"auth header: {s.auth_header_name or '-'}")
    click.echo(f"env config:  {s.env_config}")
    click.echo(f"secret keys: {s.env_var_names or '-'}")
    if s.install_method:
        click.echo(f"installed:   {s.install_method} ({s.installed_version or 'unknown version'})")


@server_cli.command("create")
@click.argument("name")
@click.option("--label", required=True, help="Display label.")
@click.option("--transport", type=click.Choice(["stdio", "http", "sse"]), required=True)
@click.option("--command", help="Stdio command (stdio transport).")
@click.option("--arg", "args_values", multiple=True, help="Stdio arg (repeatable).")
@click.option("--url", help="URL (http/sse transport).")
@click.option("--request-timeout", type=float, help="Per-server MCP request timeout in seconds.")
@click.option("--category", help="Catalog category.")
@click.option("--enabled/--disabled", default=True, help="Initial enabled state.")
@click.option(
    "--set-env",
    "set_env_pairs",
    multiple=True,
    metavar="KEY=VALUE",
    help="Set a non-secret env var in server config (repeatable).",
)
@click.option(
    "--default-env",
    "default_env_pairs",
    multiple=True,
    metavar="KEY=VALUE",
    help="Preset non-secret env vars without overriding an administrator's (repeatable). "
    "Applied only when the FIRST key is not configured; then only missing keys are added.",
)
def server_create(
    name, label, transport, command, args_values, url, request_timeout,
    category, enabled, set_env_pairs, default_env_pairs,
):
    """Create an MCP server, or update it in place if it already exists (idempotent)."""
    s = McpServer.query.filter_by(name=name).first()
    created = s is None
    if created:
        s = McpServer(name=name, transport=transport)
        db.session.add(s)
    else:
        s.transport = transport

    s.label = label
    s.enabled = enabled
    if category is not None:
        s.category = category
    if request_timeout is not None:
        try:
            s.request_timeout = admin.parse_request_timeout(request_timeout)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    if transport == "stdio":
        if command is not None:
            s.command = command
        if args_values:
            s.args = list(args_values)
    elif url is not None:
        s.url = url

    if set_env_pairs:
        env_config = dict(s.env_config or {})
        for raw_pair in set_env_pairs:
            key, value = _parse_key_value_pair(raw_pair, "--set-env")
            env_config[key] = value
        s.env_config = env_config

    if default_env_pairs:
        pairs = [_parse_key_value_pair(raw, "--default-env") for raw in default_env_pairs]
        env_config = dict(s.env_config or {})
        # A key kept in the secret store counts as configured too.
        configured = set(env_config) | set(s.env_var_names or [])
        if pairs[0][0] not in configured:
            for key, value in pairs:
                if key not in configured:
                    env_config[key] = value
            s.env_config = env_config

    if created:
        admin.grant_new_server(s)
    db.session.commit()
    click.echo(f"Server '{name}' {'created' if created else 'updated'}.")


@server_cli.command("edit")
@click.argument("name")
@click.option("--label", help="Set display label.")
@click.option("--description", help="Set description text.")
@click.option("--clear-description", is_flag=True, help="Clear description.")
@click.option("--category", help="Set category.")
@click.option("--clear-category", is_flag=True, help="Clear category.")
@click.option("--enabled/--disabled", "enabled", default=None, help="Enable/disable this server.")
@click.option(
    "--allow-user-override/--disallow-user-override",
    "allow_user_override",
    default=None,
    help="Allow or block user-level credential overrides.",
)
@click.option("--command", help="Set stdio command (stdio transport only).")
@click.option("--arg", "args_values", multiple=True, help="Set stdio args list (repeatable).")
@click.option("--clear-args", is_flag=True, help="Clear stdio args list.")
@click.option("--url", help="Set URL (http/sse transports only).")
@click.option("--request-timeout", type=float, help="Set MCP request timeout in seconds.")
@click.option("--clear-request-timeout", is_flag=True, help="Inherit the deployment request timeout.")
@click.option("--auth-header-name", help="Set auth header name (http/sse transports only).")
@click.option("--auth-env-key", help="Set env var name used for auth header value.")
@click.option("--vault-item-name", help="Set Vaultwarden item name used for secret storage.")
@click.option(
    "--set-env",
    "set_env_pairs",
    multiple=True,
    metavar="KEY=VALUE",
    help="Set a non-secret env var in server config (repeatable).",
)
@click.option(
    "--unset-env",
    "unset_env_keys",
    multiple=True,
    metavar="KEY",
    help="Remove a non-secret env var from server config (repeatable).",
)
@click.option(
    "--add-secret-key",
    "add_secret_keys",
    multiple=True,
    metavar="KEY",
    help="Declare an env var key as secret (repeatable).",
)
@click.option(
    "--remove-secret-key",
    "remove_secret_keys",
    multiple=True,
    metavar="KEY",
    help="Undeclare an env var key as secret and delete its stored value (repeatable).",
)
@click.option(
    "--add-required-key",
    "add_required_keys",
    multiple=True,
    metavar="KEY",
    help="Mark env var key as required before proxy spawn (repeatable).",
)
@click.option(
    "--remove-required-key",
    "remove_required_keys",
    multiple=True,
    metavar="KEY",
    help="Unmark env var key as required (repeatable).",
)
def server_edit(
    name,
    label,
    description,
    clear_description,
    category,
    clear_category,
    enabled,
    allow_user_override,
    command,
    args_values,
    clear_args,
    url,
    request_timeout,
    clear_request_timeout,
    auth_header_name,
    auth_env_key,
    vault_item_name,
    set_env_pairs,
    unset_env_keys,
    add_secret_keys,
    remove_secret_keys,
    add_required_keys,
    remove_required_keys,
):
    """Edit an existing MCP server's non-secret and secret-key metadata."""
    s = _get_catalog_server_or_fail(name)

    if clear_description and description is not None:
        raise click.ClickException("Use either --description or --clear-description, not both.")
    if clear_category and category is not None:
        raise click.ClickException("Use either --category or --clear-category, not both.")
    if clear_args and args_values:
        raise click.ClickException("Use either --arg or --clear-args, not both.")
    if request_timeout is not None and clear_request_timeout:
        raise click.ClickException("Use either --request-timeout or --clear-request-timeout, not both.")

    if s.transport != "stdio" and (command is not None or args_values or clear_args):
        raise click.ClickException(
            f"Server '{name}' uses transport '{s.transport}', so --command/--arg are not applicable."
        )
    if s.transport == "stdio" and (url is not None or auth_header_name is not None or auth_env_key is not None):
        raise click.ClickException(
            f"Server '{name}' uses transport 'stdio', so --url/--auth-* are not applicable."
        )

    changed = []

    if request_timeout is not None:
        try:
            parsed_timeout = admin.parse_request_timeout(request_timeout)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        if parsed_timeout != s.request_timeout:
            s.request_timeout = parsed_timeout
            changed.append("request timeout")
    if clear_request_timeout and s.request_timeout is not None:
        s.request_timeout = None
        changed.append("request timeout")

    if label is not None and label != s.label:
        s.label = label
        changed.append("label")

    if description is not None and description != s.description:
        s.description = description
        changed.append("description")
    elif clear_description and s.description is not None:
        s.description = None
        changed.append("description")

    if category is not None and category != s.category:
        s.category = category
        changed.append("category")
    elif clear_category and s.category is not None:
        s.category = None
        changed.append("category")

    if enabled is not None and enabled != s.enabled:
        s.enabled = enabled
        changed.append("enabled")

    if allow_user_override is not None and allow_user_override != s.allow_user_override:
        s.allow_user_override = allow_user_override
        changed.append("allow_user_override")

    if command is not None and command != s.command:
        s.command = command
        changed.append("command")

    if args_values:
        new_args = list(args_values)
        if new_args != s.args:
            s.args = new_args
            changed.append("args")
    elif clear_args and s.args:
        s.args = []
        changed.append("args")

    if url is not None and url != s.url:
        s.url = url
        changed.append("url")

    if auth_header_name is not None and auth_header_name != s.auth_header_name:
        s.auth_header_name = auth_header_name
        changed.append("auth_header_name")

    if auth_env_key is not None and auth_env_key != s.auth_env_key:
        s.auth_env_key = auth_env_key
        changed.append("auth_env_key")

    if vault_item_name is not None and vault_item_name != s.vaultwarden_item_name:
        s.vaultwarden_item_name = vault_item_name
        s.vault_item_id = None  # cached id belonged to the old item
        changed.append("vaultwarden_item_name")

    env_config = dict(s.env_config or {})
    for raw_pair in set_env_pairs:
        key, value = _parse_key_value_pair(raw_pair, "--set-env")
        if env_config.get(key) != value:
            env_config[key] = value
            changed.append(f"env_config:{key}")

    for key in unset_env_keys:
        if key in env_config:
            del env_config[key]
            changed.append(f"env_config:{key}")

    secret_keys = set(s.env_var_names or [])
    had_secret_mutation = False
    secret_values = secret_store.load_server_secrets(s) if secret_keys else {}

    for key in add_secret_keys:
        if key not in secret_keys:
            secret_keys.add(key)
            env_config.pop(key, None)
            had_secret_mutation = True
            changed.append(f"secret_keys:{key}")

    for key in remove_secret_keys:
        if key in secret_keys:
            secret_keys.remove(key)
            if key in secret_values:
                del secret_values[key]
            had_secret_mutation = True
            changed.append(f"secret_keys:{key}")

    required_keys = set(s.required_env_keys or [])
    for key in add_required_keys:
        if key not in required_keys:
            required_keys.add(key)
            changed.append(f"required_keys:{key}")

    for key in remove_required_keys:
        if key in required_keys:
            required_keys.remove(key)
            changed.append(f"required_keys:{key}")

    if env_config != (s.env_config or {}):
        s.env_config = env_config

    normalized_secret_keys = sorted(secret_keys)
    if normalized_secret_keys != (s.env_var_names or []):
        s.env_var_names = normalized_secret_keys

    normalized_required_keys = sorted(required_keys)
    if normalized_required_keys != (s.required_env_keys or []):
        s.required_env_keys = normalized_required_keys

    if had_secret_mutation:
        if not s.vaultwarden_item_name:
            s.vaultwarden_item_name = f"MCP-{s.name}"
        secret_store.save_server_secrets(s, secret_values)

    if not changed:
        click.echo(f"No changes for server '{name}'.")
        return

    db.session.commit()
    click.echo(f"Server '{name}' updated: {', '.join(sorted(set(changed)))}")


@server_cli.command("enable")
@click.argument("name")
def server_enable(name):
    """Enable a server so users can select it."""
    s = _get_server_or_fail(name)
    s.enabled = True
    db.session.commit()
    click.echo(f"Server '{name}' enabled.")


@server_cli.command("disable")
@click.argument("name")
def server_disable(name):
    """Disable a server, hiding it from the catalog."""
    s = _get_server_or_fail(name)
    s.enabled = False
    db.session.commit()
    click.echo(f"Server '{name}' disabled.")


@server_cli.command("delete")
@click.argument("name")
@click.confirmation_option(prompt="This permanently deletes the server and any stored credentials. Continue?")
def server_delete(name):
    """Delete a server and its stored secrets."""
    s = _get_server_or_fail(name)
    if s.is_instance:
        # only the owner's secrets: the defaults belong to the parent
        server_instances.delete(s)
        click.echo(f"Server '{name}' deleted.")
        return
    server_instances.teardown_for_deletion(s)
    if secret_store.server_needs_secrets(s):
        secret_store.save_server_secrets(s, {})
    # Stop still-running per-user proxies *before* the row goes away, so
    # their proxy_stop audit entries keep a valid server_id.
    admin.user_proxy.stop_server_proxies(s.id)
    db.session.delete(s)
    db.session.commit()
    click.echo(f"Server '{name}' deleted.")


def _echo_probe_result(label, ok, result, as_json):
    """Print a probe_stdio/probe_http result; returns the process exit code
    (0 only when the server answered)."""
    if as_json:
        payload = {"ok": ok, "server": label}
        if ok:
            payload.update(result)
        else:
            payload["error"] = result
        click.echo(json.dumps(payload, indent=2, default=str))
        return 0 if ok else 1
    if not ok:
        click.echo(f"FAIL {label}: {result}", err=True)
        return 1
    info = result.get("serverInfo") or {}
    click.echo(
        f"server:  {info.get('name', '?')} {info.get('version', '?')} "
        f"(protocol {result.get('protocolVersion') or '?'})"
    )
    for key, title, name_field in (
        ("tools", "tools", "name"),
        ("resources", "resources", "uri"),
        ("prompts", "prompts", "name"),
    ):
        items = result.get(key) or []
        click.echo(f"{title} ({len(items)}):")
        for item in items:
            description = item.get("description") or ""
            first_line = description.splitlines()[0] if description else ""
            suffix = f": {first_line}" if first_line else ""
            click.echo(f"  - {item.get(name_field)}{suffix}")
    click.echo("OK")
    return 0


@server_cli.command("test")
@click.argument("name")
@click.option("--timeout", type=float, default=15.0, show_default=True, help="Overall probe timeout in seconds (a cold start can take a while).")
@click.option("--json", "as_json", is_flag=True, help="Print the probe result as JSON (for scripts and autopkgtest).")
def server_test(name, timeout, as_json):
    """Test one registered MCP server: connect to it, perform the MCP
    handshake, and print the tools, resources and prompts it provides.

    For stdio servers the registered command is spawned with its resolved
    environment (the CLI counterpart of the Admin -> Servers test button,
    but it goes all the way to listing what the server offers). For
    http/sse servers the URL is probed directly. Exits 0 only when the
    server answers - a broken runtime dependency (e.g. python3-fastmcp)
    makes the spawned process crash on import and fails the probe.
    """
    s = _get_server_or_fail(name)
    try:
        env = secret_store.resolve_server_env(s)
    except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
        raise click.ClickException(f"Could not resolve credentials to test '{name}': {exc}")

    if s.command:
        ok, result = health.probe_stdio_capabilities(s.command, s.args, env, timeout=timeout)
        label = f"{name} (stdio: {' '.join([s.command, *(s.args or [])])})"
    elif s.url:
        extra_headers = None
        if s.auth_header_name and s.auth_env_key and env.get(s.auth_env_key):
            extra_headers = {s.auth_header_name: env[s.auth_env_key]}
        ok, result = health.probe_http_capabilities(s.url, timeout=timeout, extra_headers=extra_headers)
        label = f"{name} ({s.url})"
    else:
        raise click.ClickException(f"Server '{name}' has neither command nor url configured.")
    raise SystemExit(_echo_probe_result(label, ok, result, as_json))


@server_cli.command("probe", context_settings={"ignore_unknown_options": True})
@click.argument("command")
@click.argument("command_args", nargs=-1)
@click.option("--set-env", "set_env_pairs", multiple=True, metavar="KEY=VALUE", help="Env var passed to the spawned server (repeatable).")
@click.option("--timeout", type=float, default=15.0, show_default=True, help="Overall probe timeout in seconds (a cold start can take a while).")
@click.option("--json", "as_json", is_flag=True, help="Print the probe result as JSON (for scripts and autopkgtest).")
def server_probe(command, command_args, set_env_pairs, timeout, as_json):
    """Probe a stdio MCP command directly - no catalog entry needed - and
    print the tools, resources and prompts it serves.

    This is the form used by autopkgtest (DEP-8) smoke tests of
    mcp-server-* Debian packages, where the installed binary is exercised
    right after package install, before any mcprack catalog registration:

    mcprack server probe /usr/bin/mcp-server-<name> --set-env <PREFIX>_READ_ONLY=true

    Exits 0 only when the server completes the MCP handshake and answers
    the list calls - which also proves its runtime dependencies (e.g.
    python3-fastmcp) are intact, because the server process itself has to
    import them in order to answer at all.
    """
    env = {}
    for raw_pair in set_env_pairs:
        key, value = _parse_key_value_pair(raw_pair, "--set-env")
        env[key] = value
    ok, result = health.probe_stdio_capabilities(command, list(command_args), env, timeout=timeout)
    label = " ".join([command, *command_args])
    raise SystemExit(_echo_probe_result(label, ok, result, as_json))


@server_cli.command("import-env")
@click.argument("server_name")
@click.argument("dotenv_path", type=click.Path(exists=True, dir_okay=False))
@click.option(
    "--overwrite/--no-overwrite",
    default=True,
    help="Overwrite keys that already have a value (default: overwrite).",
)
def server_import_env(server_name, dotenv_path, overwrite):
    """Import KEY=VALUE pairs from a .env file into a server's config.

    Keys matching common credential-name patterns (KEY, SECRET, TOKEN,
    PASSWORD, PASSWD, CREDENTIAL, APIKEY) are stored as secrets via the
    configured secret store; everything else is stored as plain config.
    Review the result with `server show` / `secret list` and fix
    misclassifications with `secret set`/`secret unset`.
    """
    s = _get_catalog_server_or_fail(server_name)
    parsed = {k: v for k, v in dotenv_values(dotenv_path).items() if v is not None}
    if not parsed:
        click.echo("No KEY=VALUE pairs found in the file.")
        return

    non_secret = dict(s.env_config or {})
    secret_values = secret_store.load_server_secrets(s) if s.env_var_names else {}
    secret_keys = set(s.env_var_names or [])

    added_plain, added_secret, skipped = [], [], []
    for key, value in parsed.items():
        already_set = key in non_secret or key in secret_keys
        if already_set and not overwrite:
            skipped.append(key)
            continue
        if looks_sensitive_name(key):
            secret_values[key] = value
            secret_keys.add(key)
            non_secret.pop(key, None)
            added_secret.append(key)
        else:
            non_secret[key] = value
            secret_keys.discard(key)
            secret_values.pop(key, None)
            added_plain.append(key)

    s.env_config = non_secret
    s.env_var_names = sorted(secret_keys)
    if not s.vaultwarden_item_name:
        s.vaultwarden_item_name = f"MCP-{s.name}"
    if secret_values or secret_keys:
        secret_store.save_server_secrets(s, secret_values)
    db.session.commit()

    if added_plain:
        click.echo(f"Plain:  {', '.join(sorted(added_plain))}")
    if added_secret:
        click.echo(f"Secret: {', '.join(sorted(added_secret))}")
    if skipped:
        click.echo(f"Skipped (already set, use --overwrite): {', '.join(sorted(skipped))}")
    if not added_plain and not added_secret:
        click.echo("Nothing imported.")


@secret_cli.command("backend")
def secret_backend():
    """Show which secret store backend is currently active."""
    if secret_store.is_vaultwarden_configured():
        click.echo("Vaultwarden (BW_SERVER is set).")
    else:
        click.echo("Local encrypted fallback (BW_SERVER is unset).")


@secret_cli.command("list")
@click.argument("server_name")
def secret_list(server_name):
    """List which of a server's declared secret keys currently have a value."""
    s = _get_server_or_fail(server_name)
    if not s.env_var_names:
        click.echo(f"'{server_name}' declares no secret env vars.")
        return
    values = secret_store.load_server_secrets(s)
    for key in s.env_var_names:
        click.echo(f"{key}\t{'set' if values.get(key) else 'unset'}")


@secret_cli.command("set")
@click.argument("server_name")
@click.argument("key")
@click.option("--value", prompt=True, hide_input=True, help="Omit to be prompted (hidden input).")
def secret_set(server_name, key, value):
    """Set (or overwrite) one credential value for a server. The key has to be
    one of the server's declared secret keys (`server edit --add-secret-key`):
    only those are read back when the server starts."""
    s = _get_catalog_server_or_fail(server_name)
    if key not in s.env_var_names:
        declared = ", ".join(s.env_var_names) or "none"
        raise click.ClickException(
            f"'{key}' is not a declared secret of server '{server_name}' (declared: {declared}), "
            "so the value would never reach the server. Declare it first: "
            f"mcprack server edit {server_name} --add-secret-key {key}"
        )
    values = secret_store.load_server_secrets(s)
    values[key] = value
    secret_store.save_server_secrets(s, values)
    db.session.commit()
    click.echo(f"'{key}' set for server '{server_name}'.")


@secret_cli.command("unset")
@click.argument("server_name")
@click.argument("key")
def secret_unset(server_name, key):
    """Remove one credential value from a server."""
    s = _get_catalog_server_or_fail(server_name)
    values = secret_store.load_server_secrets(s)
    if key not in values:
        raise click.ClickException(f"'{key}' is not set for server '{server_name}'.")
    del values[key]
    secret_store.save_server_secrets(s, values)
    db.session.commit()
    click.echo(f"'{key}' unset for server '{server_name}'.")


@click.command("init-config")
@click.option(
    "--force",
    is_flag=True,
    help="Regenerate SECRET_KEY even if one already exists.",
)
def init_config(force):
    """Initialize or repair mcprack configuration (SECRET_KEY, permissions).
    
    This command:
    • Generates a secure SECRET_KEY if missing
    • Updates /etc/mcprack/env with proper permissions (0640)
    • Ensures mcprack user can read the configuration
    • Optionally restarts the mcprack service
    
    Use 'sudo mcprack-init-config' or 'sudo flask --app mcprack.app:create_app init-config'
    """
    import os
    import secrets
    import subprocess
    from pathlib import Path
    
    ENV_FILE = Path("/etc/mcprack/env")
    
    # Check if we're running as root
    if os.geteuid() != 0:
        raise click.ClickException(
            "This command must run as root. Use: sudo mcprack-init-config"
        )
    
    # Read current env file
    env_content = {}
    if ENV_FILE.exists():
        with open(ENV_FILE) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    env_content[key] = value
    
    # Check if SECRET_KEY needs generation
    has_key = "SECRET_KEY" in env_content and env_content["SECRET_KEY"] != "dev-insecure-secret-change-me"
    
    if has_key and not force:
        click.echo("✅ SECRET_KEY is already configured in /etc/mcprack/env")
        return
    
    # Generate new SECRET_KEY
    new_key = secrets.token_urlsafe(32)
    env_content["SECRET_KEY"] = new_key
    
    # Write updated env file
    ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(ENV_FILE, "w") as f:
        for key, value in env_content.items():
            f.write(f"{key}={value}\n")
    
    # Set correct permissions
    os.chmod(ENV_FILE, 0o640)
    os.chown(ENV_FILE, 0, os.getgrp("mcprack").gr_gid)  # root:mcprack
    
    click.echo("✅ Configuration initialized:")
    click.echo(f"   • SECRET_KEY generated and stored in {ENV_FILE}")
    click.echo(f"   • File permissions set to 0640 (root:mcprack)")
    click.echo("")
    
    # Try to restart service
    try:
        result = subprocess.run(
            ["systemctl", "restart", "mcprack"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            click.echo("✅ mcprack service restarted successfully")
            click.echo("")
            click.echo("Run 'systemctl status mcprack' to verify.")
        else:
            click.echo("⚠️  Failed to restart mcprack service:")
            click.echo(result.stderr)
            click.echo("   Run manually: systemctl restart mcprack")
    except subprocess.TimeoutExpired:
        click.echo("⚠️  Restart timed out. Run manually: systemctl restart mcprack")
    except FileNotFoundError:
        click.echo("⚠️  systemctl not found. Restart the service manually.")


def register_management_cli(app):
    app.cli.add_command(user_cli)
    app.cli.add_command(server_cli)
    app.cli.add_command(secret_cli)
    app.cli.add_command(template_cli)
    app.cli.add_command(init_config)
    from .llm_cli import llm_cli

    app.cli.add_command(llm_cli)
    app.cli.add_command(training_cli)
    app.cli.add_command(billing_cli)


@server_cli.command("manifest-validate")
@click.argument("files", nargs=-1, required=True, type=click.Path(exists=True, dir_okay=False))
def server_manifest_validate(files):
    """Validate server.json file(s) against the MCP server manifest schema
    (mcprack/schemas/mcp-server.schema.json). Exit status 1 if any fails.
    Projects without an mcprack configuration use
    `python3 -m mcprack.manifest validate FILE` instead."""
    from . import manifest

    failed = False
    for path in files:
        problems = manifest.validate_file(path)
        click.echo(("FAIL  " if problems else "OK    ") + path)
        for problem in problems:
            click.echo("      " + problem)
        failed = failed or bool(problems)
    if failed:
        raise click.exceptions.Exit(1)


training_cli = AppGroup("training", help="Training mode (pay with data).")


billing_cli = AppGroup("billing", help="Billing of image and video generation.")


@billing_cli.command("settle")
def billing_settle():
    """Bill the finished generations whose result nobody collected."""
    from . import mcp_billing

    counts = mcp_billing.settle()
    if any(counts.values()):
        click.echo("billed {billed}, pending {pending}, expired {expired}".format(**counts))


@training_cli.command("grant")
@click.argument("username")
def training_grant(username):
    """Allow a user to pay with data (training mode)."""
    from . import training
    user = _get_user_or_fail(username)
    training.set_allowed(user, True, actor=None)
    db.session.commit()
    click.echo(f"Training mode granted to '{username}'.")


@training_cli.command("revoke")
@click.argument("username")
def training_revoke(username):
    """Take away the training mode option from a user (withdraws consent)."""
    from . import training
    user = _get_user_or_fail(username)
    training.set_allowed(user, False, actor=None)
    db.session.commit()
    click.echo(f"Training mode revoked from '{username}'.")


@training_cli.command("export")
@click.option("--since", help="Only samples on/after YYYY-MM-DD.")
@click.option("--output", type=click.Path(dir_okay=False), help="Write JSONL to this file instead of stdout.")
def training_export(since, output):
    """Export collected training samples as JSON lines (pseudonymous)."""
    from datetime import datetime, timezone
    from . import training
    since_dt = None
    if since:
        try:
            since_dt = datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError as exc:
            raise click.ClickException("since must be YYYY-MM-DD") from exc
    lines = training.export_samples(since=since_dt, actor=None)
    if output:
        with open(output, "w", encoding="utf-8") as fh:
            for line in lines:
                fh.write(line)
        click.echo(f"Wrote {output}")
    else:
        for line in lines:
            click.echo(line, nl=False)


@training_cli.command("link-sessions")
def training_link_sessions():
    """Group samples collected without a session into sessions."""
    from . import training
    click.echo(f"Linked {training.link_sessions()} sample(s).")


@training_cli.command("replay-run")
def training_replay_run():
    """Work off the queued replays of training samples (run by a systemd timer)."""
    from . import training_replay
    click.echo(f"Replayed {training_replay.run_pending()} step(s).")


@server_cli.command("manifest-convert")
@click.argument("plugin_file", type=click.Path(exists=True, dir_okay=False))
@click.option("--package", "package_name", help="Package / binary name, e.g. mcp-server-netbox.")
@click.option("--new-uuid", is_flag=True, help="Assign a uuid when there is none. Only for a server that never had one - it is the identity of the server kind and must never change afterwards.")
@click.option("--output", "-o", type=click.Path(dir_okay=False), help="Write to this file instead of stdout.")
def server_manifest_convert(plugin_file, package_name, new_uuid, output):
    """Convert a legacy lhm.plugin.json to the unified server.json (also
    available as `python3 -m mcprack.manifest convert`)."""
    import json as _json

    from . import manifest

    data, todo = manifest.convert_file(plugin_file, package_name, new_uuid)
    text = _json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if output:
        with open(output, "w", encoding="utf-8") as fh:
            fh.write(text)
    else:
        click.echo(text, nl=False)
    for problem in todo:
        click.echo(f"TODO  {problem}", err=True)
