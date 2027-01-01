from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, url_for, Response
from flask_babel import gettext as _
from datetime import datetime, timezone
import logging
import math
import shlex
import ssl
import time
from urllib.parse import urlsplit

import ldap3
from ldap3.core.exceptions import LDAPException
from ldap3.utils.conv import escape_filter_chars

from sqlalchemy import func

from . import accounts
from . import audit
from . import catalog
from . import chat_artifacts
from . import command_policy
from . import demo
from . import detection
from . import endpoint_policy
from . import env_detection
from . import health
from . import installer
from . import management_mcp
from . import mfa
from . import server_changes
from . import passwords
from . import appstream_icons
from . import secret_store
from . import server_info
from . import server_instances
from . import chat_skills
from . import skills_catalog
from . import training
from . import tool_prefix as tool_prefix_rules
from . import user_icons
from . import user_proxy
from . import vaultwarden
from .auth import admin_required
from .extensions import db
from flask_login import current_user
from .models import (
    AuditLogEntry,
    ConfigTemplate,
    ChatHistory,
    ConfigTemplateServer,
    McpServer,
    User,
    UserServerAccessRequest,
    UserServerOverride,
    UserServerPermission,
    UserServerSelection,
)

bp = Blueprint("admin", __name__, url_prefix="/admin")
logger = logging.getLogger(__name__)

# Cache for server health checks (expires after 5 minutes)
_health_cache = {}
_health_cache_time = None
_health_cache_key = None
HEALTH_CACHE_TTL = 300  # seconds
# Vaultwarden lookups are expensive; for bigger inventories prioritize fast
# page render and skip per-row credential checks on the listing page.
FULL_HEALTH_MAX_SERVERS = 8


def _invalidate_health_cache():
    global _health_cache, _health_cache_time, _health_cache_key
    _health_cache = {}
    _health_cache_time = None
    _health_cache_key = None


def _demo_mode_blocked():
    """Call at the top of any route that adds/edits/deletes an MCP server
    registration. Returns a redirect response if DEMO_MODE is on (nothing
    else is restricted), or None to let the route proceed."""
    # The central guard (demo.guard, a before_request hook) already refuses
    # these requests; the explicit calls in the routes stay as a second line.
    if not current_app.config.get("DEMO_MODE"):
        return None
    flash(demo.MESSAGE, "error")
    return redirect(url_for("admin.servers_list"))


def _vaultwarden_ready_for_listing():
    """Cheap pre-check before running expensive `bw` subprocesses.

    If required BW config is missing or the BW endpoint cannot be reached
    quickly, the servers listing should still render immediately (without
    per-row missing-credentials checks).
    """
    cfg = current_app.config
    if cfg.get("TESTING"):
        return True
    required = ("BW_SERVER", "BW_CLIENTID", "BW_CLIENTSECRET", "BW_PASSWORD")
    if not all(cfg.get(key) for key in required):
        return False
    return health.check_http_reachable(cfg.get("BW_SERVER"), timeout=0.25)


def _compute_server_health(servers):
    """One Vaultwarden session for the whole list, instead of one per row —
    and servers that declare no secret keys at all never touch Vaultwarden
    (or the local encrypted store) here, see secret_store.server_needs_secrets.
    Falls back to 'credentials unknown' (never flagged as missing) if
    Vaultwarden itself can't be reached, so a vault outage doesn't turn the
    entire servers list red.

    Caches results for 5 minutes to avoid repeated Vaultwarden/bw calls."""
    global _health_cache, _health_cache_time, _health_cache_key

    now = datetime.now()
    current_key = tuple(server.id for server in servers)
    if (
        _health_cache_time
        and _health_cache_key == current_key
        and (now - _health_cache_time).total_seconds() < HEALTH_CACHE_TTL
    ):
        return _health_cache

    def _missing_required(server, secret_values):
        """Admin-default view only (no per-user overrides) — an admin
        default gap doesn't necessarily mean the server is unusable if
        allow_user_override lets each user supply their own value, but it's
        still worth flagging as incomplete."""
        if not server.required_env_keys:
            return []
        effective = dict(server.env_config or {})
        keys = server.required_env_keys
        if secret_values is None:
            # Secrets were not loaded (vault skipped/unreachable/list too
            # large): their state is unknown, so never flag secret keys as
            # missing — only judge the plain env_config ones.
            secret_keys = set(server.env_var_names or [])
            if server.url and server.auth_env_key:
                secret_keys.add(server.auth_env_key)
            keys = [k for k in keys if k not in secret_keys]
        else:
            effective.update(secret_values)
        return sorted(key for key in keys if not effective.get(key))

    health_by_id = {
        server.id: {
            "missing_credentials": [],
            "missing_required": _missing_required(server, None),
            "reachable": health.check_reachable(server),
        }
        for server in servers
    }
    needing_secrets = [s for s in servers if secret_store.server_needs_secrets(s)]

    if needing_secrets and not secret_store.is_vaultwarden_configured():
        for server in needing_secrets:
            try:
                values = secret_store.load_server_secrets(server)
            except secret_store.SecretStoreError:
                values = {}
            health_by_id[server.id]["missing_credentials"] = vaultwarden.missing_credential_keys(
                server, values
            )
            health_by_id[server.id]["missing_required"] = _missing_required(server, values)
    elif (
        needing_secrets
        and len(needing_secrets) <= FULL_HEALTH_MAX_SERVERS
        and _vaultwarden_ready_for_listing()
    ):
        # Vaultwarden configured and the list is small enough to afford one
        # batched session; otherwise skip credential checks and just show
        # reachability, so a large inventory or a slow vault doesn't stall
        # the page.
        try:
            with vaultwarden.read_session() as sess:
                # One `bw list items` round trip for every server, instead of a
                # `bw get notes` (several seconds each) per server: with six or
                # more secret-bearing servers the per-server loop outlasted the
                # 30 s gunicorn worker timeout and the page returned HTTP 500.
                vault_notes = vaultwarden.list_notes(sess)
                for server in needing_secrets:
                    entry = vault_notes.get(server.vault_item)
                    vault_values = vaultwarden.parse_notes(entry[1]) if entry else {}
                    health_by_id[server.id]["missing_credentials"] = vaultwarden.missing_credential_keys(
                        server, vault_values
                    )
                    health_by_id[server.id]["missing_required"] = _missing_required(server, vault_values)
        except vaultwarden.VaultwardenError:
            pass

    _health_cache = health_by_id
    _health_cache_time = now
    _health_cache_key = current_key
    return health_by_id


@bp.route("/servers")
@admin_required
def servers_list():
    everything = McpServer.query.order_by(McpServer.name).all()
    # instances right under the server they were created from
    names = {server.id: server.name for server in everything}
    servers = sorted(
        everything, key=lambda s: (names.get(s.parent_id, s.name), s.parent_id is not None, s.name)
    )
    server_health = _compute_server_health(servers)
    usage_counts = dict(
        db.session.query(UserServerSelection.server_id, func.count(UserServerSelection.user_id))
        .group_by(UserServerSelection.server_id)
        .all()
    )
    return render_template(
        "admin/servers_list.html",
        servers=servers,
        server_health=server_health,
        usage_counts=usage_counts,
    )


@bp.route("/access-requests")
@admin_required
def access_requests():
    requests = (
        UserServerAccessRequest.query.filter_by(status="pending")
        .order_by(UserServerAccessRequest.requested_at.asc())
        .all()
    )
    return render_template("admin/access_requests.html", requests=requests)


@bp.route("/access-requests/<int:user_id>/<int:server_id>/<decision>", methods=["POST"])
@admin_required
def access_request_resolve(user_id, server_id, decision):
    if decision not in ("approve", "deny"):
        abort(404)

    access_request = db.session.get(UserServerAccessRequest, (user_id, server_id))
    if access_request is None:
        abort(404)
    try:
        resolve_access_request(access_request, decision, current_user)
    except ValueError as exc:
        flash(str(exc), "warning" if access_request.status != "pending" else "error")
        return redirect(url_for("admin.access_requests"))

    db.session.commit()
    audit.log_audit_event(
        "admin_change",
        "success",
        user=current_user,
        server=access_request.server,
        error_message=f"{decision} server access request for user '{access_request.user.username}'",
    )
    flash(_("Access request updated."), "success")
    return redirect(url_for("admin.access_requests"))


def resolve_access_request(access_request, decision, resolver):
    """Resolve a pending access request and update the matching ACL row.
    Callers own transaction commit and audit logging."""
    if decision not in ("approve", "deny"):
        raise ValueError(_("Unknown access request decision."))
    if access_request.status != "pending":
        raise ValueError(_("This access request has already been resolved."))

    if decision == "approve":
        if not access_request.user.is_active or not access_request.server.enabled:
            raise ValueError(_("Enable the account and server before granting access."))
        permission = db.session.get(
            UserServerPermission, (access_request.user_id, access_request.server_id)
        )
        if permission is None:
            permission = UserServerPermission(
                user_id=access_request.user_id,
                server_id=access_request.server_id,
                is_allowed=True,
            )
            db.session.add(permission)
        else:
            permission.is_allowed = True
        access_request.status = "approved"
    else:
        access_request.status = "denied"

    access_request.resolved_at = datetime.now(timezone.utc)
    access_request.resolved_by_id = resolver.id
    return access_request


def _flash_endpoint_validation(form):
    """Run validate_server_endpoint on a Werkzeug form; flash messages.
    Returns True when save must be blocked."""
    errors, warnings = validate_server_endpoint(
        form.get("transport", "stdio"),
        form.get("command", ""),
        form.get("url", ""),
    )
    for message in errors:
        flash(message, "error")
    for message in warnings:
        flash(message, "warning")
    try:
        parse_request_timeout(form.get("request_timeout"))
        parse_price_gpu_second(form.get("price_gpu_second"))
    except ValueError as exc:
        flash(str(exc), "error")
        errors.append(str(exc))
    return bool(errors)


@bp.route("/servers/check-name")
@admin_required
def server_check_name():
    """Live uniqueness probe for the server form's name field (the unique
    slug). GET ?name=...&exclude=<id> → {"available": bool}. The POST
    handler re-checks on save — this is a UX hint, not the enforcement."""
    name = (request.args.get("name") or "").strip()
    if not name:
        return jsonify({"available": True})
    query = McpServer.query.filter(McpServer.name == name)
    exclude_id = request.args.get("exclude", type=int)
    if exclude_id:
        query = query.filter(McpServer.id != exclude_id)
    return jsonify({"available": query.first() is None})


@bp.route("/servers/new", methods=["GET", "POST"])
@admin_required
def server_new():
    blocked = _demo_mode_blocked()
    if blocked:
        return blocked
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        if not name:
            flash("Name is required.", "error")
            return render_template(
                "admin/server_form.html",
                server=None,
                env_rows=_env_rows_from_form(request.form),
                form_values=request.form,
                active_step=2,
                demo_mode=current_app.config.get("DEMO_MODE", False),
            )
        if McpServer.query.filter_by(name=name).first() is not None:
            flash(f"A server named '{name}' is already registered.", "error")
            return render_template(
                "admin/server_form.html",
                server=None,
                env_rows=_env_rows_from_form(request.form),
                form_values=request.form,
                active_step=2,
                demo_mode=current_app.config.get("DEMO_MODE", False),
            )
        if _flash_endpoint_validation(request.form):
            return render_template(
                "admin/server_form.html",
                server=None,
                env_rows=_env_rows_from_form(request.form),
                form_values=request.form,
                active_step=3,
                demo_mode=current_app.config.get("DEMO_MODE", False),
            )
        server = McpServer(name=request.form["name"])
        _apply_server_form(server, request.form)
        db.session.add(server)
        grant_new_server(server)
        db.session.commit()
        _invalidate_health_cache()
        audit.log_audit_event(
            "admin_change", "success", user=current_user, server=server,
            error_message=server_changes.describe(None, server_changes.snapshot(server)),
        )
        flash(f"Server '{server.name}' created.", "success")
        return redirect(url_for("admin.servers_list"))
    return render_template("admin/server_form.html", server=None, env_rows=[])


@bp.route("/servers/<int:server_id>/edit", methods=["GET", "POST"])
@admin_required
def server_edit(server_id):
    t_start = time.time()
    server = db.get_or_404(McpServer, server_id)
    if server.is_instance:
        flash(_("A private instance inherits its configuration; edit the server it was created from."), "error")
        return redirect(url_for("admin.server_edit", server_id=server.parent_id))

    if request.method == "POST":
        blocked = _demo_mode_blocked()
        if blocked:
            return blocked
        if _flash_endpoint_validation(request.form):
            # Keep the in-memory object in sync with the rejected POST so the
            # re-rendered form shows what the admin just typed.
            _apply_server_fields(
                server,
                {
                    "label": request.form.get("label", server.name),
                    "description": request.form.get("description", ""),
                    "transport": request.form["transport"],
                    "category": request.form.get("category", ""),
                    "enabled": request.form.get("enabled") == "on",
                    "allow_user_override": request.form.get("allow_user_override") == "on",
                    "command": request.form.get("command", ""),
                    "args": request.form.get("args", ""),
                    "url": request.form.get("url", ""),
                    "auth_header_name": request.form.get("auth_header_name", ""),
                    "auth_env_key": request.form.get("auth_env_key", ""),
                },
            )
            return render_template(
                "admin/server_form.html",
                server=server,
                env_rows=_env_rows_from_form(request.form),
                form_values=request.form,
                icon_url=None,
                active_step=3,
                demo_mode=current_app.config.get("DEMO_MODE", False),
            )
        before = server_changes.snapshot(server)
        _apply_server_form(server, request.form)
        db.session.commit()
        _invalidate_health_cache()
        audit.log_audit_event(
            "admin_change", "success", user=current_user, server=server,
            error_message=server_changes.describe(before, server_changes.snapshot(server)),
        )
        flash(f"Server '{server.name}' updated.", "success")
        return redirect(url_for("admin.servers_list"))

    t_db = time.time()
    required_keys = set(server.required_env_keys)
    env_rows = [
        {"key": k, "value": v, "sensitive": False, "required": k in required_keys}
        for k, v in (server.env_config or {}).items()
    ]
    
    t_secrets_start = time.time()
    t_secrets_end = t_secrets_start
    secrets_loaded = False
    try:
        secret_values = secret_store.load_server_secrets(server)
        t_secrets_end = time.time()
        logger.info(f"load_server_secrets({server.name}): {t_secrets_end - t_secrets_start:.2f}s")

        env_rows += [
            {"key": k, "value": v, "sensitive": True, "required": k in required_keys}
            for k, v in secret_values.items()
        ]
        if secret_values:
            audit.log_audit_event(
                "credential_access", "success", user=current_user, server=server,
                error_message="server secrets shown in the edit form",
            )
        secrets_loaded = True
    except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
        t_secrets_end = time.time()
        logger.warning(f"Failed to load secrets for {server.name}: {exc}")
        flash(f"Could not load current secret values: {exc}", "error")

    # Detected-but-not-yet-configured suggestions get folded in as
    # additional, pre-filled-but-empty rows so the admin sees them directly
    # in the editable list — never applied/saved unless the admin actually
    # submits the form. Only registry/manifest sources ever carry
    # required=True (see env_detection.py); a heuristic source-scan/
    # docker-inspect guess is still shown, just not pre-checked required.
    # `source` / `description` are display-only hints for the row editor.
    configured_keys = set(server.env_config or {}) | set(server.env_var_names)
    # A manifest shipped with the installed package is authoritative and cheap
    # (local file), so it is re-read on every render — an upgraded package's
    # new keys/defaults show up without re-running install detection, and it
    # also covers servers that were never installed through mcprack.
    for suggestion in env_detection.from_system_manifest(server) or server.detected_env_vars:
        if suggestion.get("name") not in configured_keys:
            description = suggestion.get("description") or ""
            if suggestion.get("choices"):
                choices = "one of: " + ", ".join(suggestion["choices"])
                description = f"{description} ({choices})" if description else choices
            env_rows.append(
                {
                    "key": suggestion["name"],
                    "value": suggestion.get("default") or "",
                    "sensitive": bool(suggestion.get("secret")),
                    "required": bool(suggestion.get("required")),
                    "source": suggestion.get("source"),
                    "description": description or None,
                }
            )

    # A declared secret key (env_var_names) or required key with no stored
    # value has no row from the sources above — secrets are only listed when
    # they already hold a value. Without a row the admin can't see that the
    # server is missing e.g. its password. Add an empty row for each so the
    # editor can flag it. Skipped when the secret backend failed to load:
    # empty placeholders there would be misleading, and saving them would
    # overwrite values we simply couldn't read.
    if secrets_loaded:
        present_keys = {row["key"] for row in env_rows}
        declared_secret_keys = set(server.env_var_names)
        for key in sorted((declared_secret_keys | required_keys) - present_keys):
            env_rows.append(
                {
                    "key": key,
                    "value": "",
                    "sensitive": key in declared_secret_keys,
                    "required": key in required_keys,
                }
            )

    has_package_icon = appstream_icons.is_safe_icon_path(appstream_icons.resolve_server_icon_path(server))
    service_icon = server_info.service_icon_path(server)
    has_service_icon = bool(service_icon) and appstream_icons.is_safe_icon_path(service_icon)
    icon_url = user_icons.url(server) if has_package_icon or has_service_icon else None
    package_icon_url = user_icons.url(server, "package") if has_package_icon and has_service_icon else None

    t_render = time.time()
    logger.info(f"server_edit({server.name}): total {t_render - t_start:.2f}s (db {t_db - t_start:.2f}s, secrets {t_secrets_end - t_secrets_start:.2f}s if fetched)")
    # Required rows first so the admin sees what blocks the server from
    # starting before the optional noise; stable within each group.
    env_rows = sorted(env_rows, key=lambda row: not row.get("required"))

    return render_template(
        "admin/server_form.html",
        server=server,
        env_rows=env_rows,
        icon_url=icon_url,
        package_icon_url=package_icon_url,
        demo_mode=current_app.config.get("DEMO_MODE", False),
    )


def _parse_env_rows(form):
    """Parse the Key/Value/Sensitive/Required row editor, submitted as
    env_key__<id>, env_value__<id>, env_sensitive__<id>, env_required__<id>
    — <id> is an opaque client-assigned token, not necessarily contiguous,
    so rows can be added/removed freely in the browser without renumbering.
    Returns (non_secret, secret, required_keys)."""
    row_ids = {name[len("env_key__"):] for name in form if name.startswith("env_key__")}

    non_secret, secret, required_keys = {}, {}, set()
    for row_id in row_ids:
        key = form.get(f"env_key__{row_id}", "").strip()
        if not key:
            continue
        value = form.get(f"env_value__{row_id}", "")
        is_sensitive = form.get(f"env_sensitive__{row_id}") is not None
        is_required = form.get(f"env_required__{row_id}") is not None
        if is_sensitive:
            secret[key] = value
        else:
            non_secret[key] = value
        if is_required:
            required_keys.add(key)
    return non_secret, secret, required_keys


def _env_rows_from_form(form):
    """Rebuild env_rows for re-rendering the form after a validation error."""
    non_secret, secret, required_keys = _parse_env_rows(form)
    rows = [
        {"key": k, "value": v, "sensitive": False, "required": k in required_keys}
        for k, v in non_secret.items()
    ]
    rows += [
        {"key": k, "value": v, "sensitive": True, "required": k in required_keys}
        for k, v in secret.items()
    ]
    # Required rows first (stable within each group), matching server_edit.
    return sorted(rows, key=lambda row: not row.get("required"))


def _nullable_text(value):
    value = (value or "").strip()
    if not value or value.lower() == "none":
        return None
    return value


def parse_artifact_quota_mb(value):
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise ValueError("Chat artifact quota must be a whole number of MB.")
    try:
        quota = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Chat artifact quota must be a whole number of MB.") from exc
    if quota < 0 or quota > 1_048_576:
        raise ValueError("Chat artifact quota must be between 0 and 1048576 MB.")
    return quota


def parse_history_retention_days(value):
    if isinstance(value, bool):
        raise ValueError("Chat history retention must be a whole number of days.")
    try:
        days = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Chat history retention must be a whole number of days.") from exc
    if days < 0 or days > 3650:
        raise ValueError("Chat history retention must be between 0 and 3650 days.")
    return days


def parse_request_timeout(value):
    """Normalize an optional per-server MCP request timeout in seconds."""
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise ValueError("Request timeout must be a number of seconds.")
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Request timeout must be a number of seconds.") from exc
    if not math.isfinite(timeout) or timeout <= 0 or timeout > 86400:
        raise ValueError("Request timeout must be greater than 0 and no more than 86400 seconds.")
    return timeout


def parse_price_gpu_second(value):
    """Normalize the optional price of one second of generation time (USD)."""
    if value in (None, ""):
        return None
    try:
        price = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Price per GPU second must be a number.") from exc
    if isinstance(value, bool) or not math.isfinite(price) or price < 0 or price > 1000:
        raise ValueError("Price per GPU second must be between 0 and 1000 USD.")
    return price or None


def validate_server_endpoint(transport, command, url):
    """Validate command/url consistency for a catalog server.

    Returns ``(errors, warnings)`` — errors must block save; warnings are
    advisory (historically, setting a dead URL on a stdio+command row made
    client configs point at a non-existent proxy; today clients always get
    ``/proxy/mcp/`` URLs, but a leftover URL is still confusing because the
    spawn path ignores it when ``command`` is set — see catalog.user_proxy_mcp).
    """
    command = _nullable_text(command)
    url = _nullable_text(url)
    errors = []
    warnings = []

    if not command and not url:
        errors.append("Provide either a local command or a network URL.")

    errors.extend(endpoint_policy.url_errors(url))
    errors.extend(command_policy.command_errors(command))

    if transport == "stdio" and not command and url:
        warnings.append(
            "transport is stdio but only a URL is set — mcprack will relay to "
            "that URL (no local process). Prefer transport http/sse for clarity, "
            "or add a command to spawn."
        )

    if transport == "stdio" and command and url:
        warnings.append(
            "URL is set on a stdio server that also has a command — mcprack will "
            "spawn the command via the per-user proxy and ignore the URL. Clear "
            "the URL unless you intend to relay to an external endpoint instead "
            "(in which case remove the command)."
        )

    if transport in ("http", "sse") and not url:
        errors.append(f"{transport} transport requires a network URL.")

    if transport in ("http", "sse") and command and url:
        warnings.append(
            "Both command and URL are set — mcprack prefers the command and will "
            "spawn a local process. Clear the command to relay to the network URL."
        )

    return errors, warnings


def _apply_server_fields(server, data):
    """Plain-dict field assignment shared by the HTML form and the JSON API
    — no Werkzeug form dependency, so it works the same from either caller."""
    server.label = data.get("label") or server.name
    server.description = data.get("description", "") or ""
    server.transport = data["transport"]
    server.category = data.get("category", "") or ""
    server.enabled = bool(data.get("enabled"))
    server.allow_user_override = bool(data.get("allow_user_override"))

    # Command wins over url at proxy time (catalog.user_proxy_mcp): if both
    # are set, mcprack spawns the command; url is only used when command is
    # empty. Clients always receive a /proxy/mcp/ relay URL either way.
    server.command = _nullable_text(data.get("command", ""))
    args = data.get("args", [])
    if isinstance(args, str):
        args = [a for a in args.split() if a]
    server.args = list(args or [])
    server.url = _nullable_text(data.get("url", ""))
    server.auth_header_name = _nullable_text(data.get("auth_header_name", ""))
    server.auth_env_key = _nullable_text(data.get("auth_env_key", ""))
    if "request_timeout" in data:
        server.request_timeout = parse_request_timeout(data.get("request_timeout"))
    if "price_gpu_second" in data:
        server.price_gpu_second = parse_price_gpu_second(data.get("price_gpu_second"))


def _apply_server_secrets(server, non_secret, secret, required_keys=None):
    """Persists non-secret env config directly and secret values via
    secret_store, shared by the HTML form and the JSON API. Returns an error
    message string on failure (caller decides how to surface it), or None
    on success."""
    had_secrets_before = secret_store.server_needs_secrets(server)
    non_secret = dict(non_secret or {})
    secret_values = dict(secret or {})

    # The auth token key always carries a credential — force it into the
    # secret set even if the caller left it in the non-secret map.
    if server.auth_env_key and server.auth_env_key in non_secret:
        secret_values[server.auth_env_key] = non_secret.pop(server.auth_env_key)

    server.env_config = non_secret
    server.env_var_names = list(secret_values.keys())
    server.required_env_keys = list(required_keys or [])
    if not server.vaultwarden_item_name:
        server.vaultwarden_item_name = f"MCP-{server.name}"

    # Nothing to save and nothing to clear — skip Vaultwarden/local storage
    # entirely rather than touching either backend for an empty write.
    if not secret_values and not had_secrets_before:
        return None

    try:
        secret_store.save_server_secrets(server, secret_values)
    except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
        return f"Could not save credentials: {exc} (see Vaultwarden diagnostics in the nav bar to find out why)."
    return None


def _apply_server_form(server, form):
    """HTML form entry point: builds plain dicts from the Werkzeug form and
    delegates to the JSON-friendly helpers above, so the two views share all
    business logic and HTML behavior is unchanged."""
    _apply_server_fields(
        server,
        {
            "label": form.get("label", server.name),
            "description": form.get("description", ""),
            "transport": form["transport"],
            "category": form.get("category", ""),
            "enabled": form.get("enabled") == "on",
            "allow_user_override": form.get("allow_user_override") == "on",
            "command": form.get("command", ""),
            "args": form.get("args", ""),
            "url": form.get("url", ""),
            "auth_header_name": form.get("auth_header_name", ""),
            "auth_env_key": form.get("auth_env_key", ""),
            "request_timeout": form.get("request_timeout", ""),
            "price_gpu_second": form.get("price_gpu_second", ""),
        },
    )

    non_secret, secret_values, required_keys = _parse_env_rows(form)
    error_message = _apply_server_secrets(server, non_secret, secret_values, required_keys)
    if error_message:
        flash(error_message, "error")


@bp.route("/servers/autodetect", methods=["POST"])
@admin_required
def servers_autodetect():
    blocked = _demo_mode_blocked()
    if blocked:
        return blocked
    detected = detection.detect_local_mcp_servers()
    existing_servers = McpServer.query.all()
    existing_names = {s.name for s in existing_servers}
    taken_prefixes = {s.tool_prefix for s in existing_servers if s.tool_prefix}

    created = []
    for entry in detected:
        if entry["name"] in existing_names:
            continue

        server = McpServer(name=entry["name"])
        server.tool_prefix = tool_prefix_rules.unique(server.name, taken_prefixes)
        taken_prefixes.add(server.tool_prefix)
        server.label = entry["label"]
        server.transport = entry["transport"]
        server.category = entry.get("category", "auto-detected")
        server.enabled = True
        server.allow_user_override = True
        server.vaultwarden_item_name = f"MCP-{server.name}"

        # command/args and url/auth are independent (see config_formats.py) —
        # a detected entry may carry either or both, depending on its source.
        server.command = entry.get("command")
        server.args = entry.get("args", [])
        server.url = entry.get("url")
        server.auth_header_name = entry.get("auth_header_name")
        server.auth_env_key = entry.get("auth_env_key")
        # Structure only — never actual credential values, see detection.py.
        # These are just hints shown on the admin credentials form; nothing
        # is written to Vaultwarden here.
        server.env_var_names = entry.get("env_var_names", [])

        db.session.add(server)
        grant_new_server(server)
        created.append(server.name)
        existing_names.add(server.name)

    db.session.commit()
    _invalidate_health_cache()

    if created:
        flash(
            f"Autodetected and registered {len(created)} server(s): {', '.join(created)}. "
            "All users may use them now; set default credentials for each.",
            "success",
        )
    else:
        flash("No new MCP servers detected on this machine (or they're already registered).", "success")

    return redirect(url_for("admin.servers_list"))


@bp.route("/servers/<int:server_id>/delete", methods=["POST"])
@admin_required
def server_delete(server_id):
    blocked = _demo_mode_blocked()
    if blocked:
        return blocked
    server = db.get_or_404(McpServer, server_id)
    server_name = server.name
    # Stop still-running per-user proxies *before* the row goes away, so
    # their proxy_stop audit entries keep a valid server_id.
    user_proxy.stop_server_proxies(server.id)
    server_instances.teardown_for_deletion(server)
    db.session.delete(server)
    db.session.commit()
    _invalidate_health_cache()
    audit.log_audit_event(
        "admin_change",
        "success",
        user=current_user,
        server_name=server_name,
        error_message="server deleted",
    )
    flash(f"Server '{server_name}' deleted.", "success")
    return redirect(url_for("admin.servers_list"))


@bp.route("/servers/<int:server_id>/test", methods=["POST"])
@admin_required
def server_test_stdio(server_id):
    """On-demand only (never automatic on page load — it really spawns the
    registered command). Catches registrations that look fine by
    `check_stdio_command` (file exists, executable) but are actually broken
    at runtime — e.g. a missing dependency that crashes on import."""
    server = db.get_or_404(McpServer, server_id)
    if server.url:
        flash(f"'{server.name}' is a network endpoint, not a local stdio command — nothing to test here.", "error")
        return redirect(url_for("admin.servers_list"))

    try:
        env = secret_store.resolve_server_env(server)
    except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
        flash(f"Could not resolve credentials to test '{server.name}': {exc}", "error")
        return redirect(url_for("admin.servers_list"))

    ok, detail = health.check_stdio_startup(server.command, server.args, env)
    if ok:
        flash(f"✓ '{server.name}' started successfully. {detail}", "success")
    else:
        flash(f"✗ '{server.name}' failed to start: {detail}", "error")
    return redirect(url_for("admin.servers_list"))


@bp.route("/servers/<int:server_id>/capabilities", methods=["GET"])
@admin_required
def server_capabilities(server_id):
    """Query a running MCP server for its tools and resources.
    
    This spawns/connects to the server and asks it what operations it provides.
    Returns JSON with {tools: [], resources: []}.
    """
    import json
    
    server = db.get_or_404(McpServer, server_id)
    
    # For network servers, query the URL directly
    if server.url:
        from urllib.parse import urlsplit
        parts = urlsplit(server.url)
        host = parts.hostname or "127.0.0.1"
        port = parts.port or (443 if parts.scheme == "https" else 80)
    else:
        # For stdio servers, spawn via user_proxy for admin user
        from . import user_proxy as up
        try:
            env = secret_store.resolve_server_env(server)
        except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
            return jsonify(error=str(exc)), 500
        
        # Spawn the server via user_proxy if not already running
        try:
            # Use a reserved admin user for probing
            admin_user_id = current_user.id
            
            # Ensure server is running (spawns if needed)
            port = up.ensure_user_server_proxy(
                admin_user_id,
                server_id,
                server.name,
                server.command,
                server.args or [],
                env,
                server=server,
            )
            host = "127.0.0.1"
        except up.UserProxyError as exc:
            return jsonify(error=str(exc)), 500
    
    # Query the capabilities
    caps = health.get_server_capabilities(host, port, timeout=8.0)
    if caps is None:
        return jsonify(
            error="Could not query server capabilities",
            hint="The server may not be running, unreachable, or not respond to MCP queries"
        ), 503
    
    return jsonify(caps)


def _installable_name_taken(name):
    return McpServer.query.filter_by(name=name).first() is not None


@bp.route("/install")
@admin_required
def install_wizard():
    """Status/diagnose page for the pip/npm/docker installer subsystem —
    same shape as the Vaultwarden/OTel wizards: a GET status page, with
    separate POST action routes below that each perform one step and
    redirect back here with a flash message."""
    import shutil as _shutil

    servers = (
        McpServer.query.filter(McpServer.install_method.isnot(None))
        .order_by(McpServer.name)
        .all()
    )
    capabilities = {
        "pip": _shutil.which("python3") is not None,
        "npm": _shutil.which("npm") is not None,
        "docker": installer.docker_available(),
    }
    return render_template(
        "admin/install_wizard.html",
        servers=servers,
        capabilities=capabilities,
        demo_mode=current_app.config.get("DEMO_MODE", False),
    )


def _create_install_server(form, install_method):
    name = (form.get("name") or "").strip()
    if not name:
        raise ValueError("Server name is required.")
    try:
        installer.validate_name(name)
    except installer.InstallError as exc:
        raise ValueError(str(exc))
    if _installable_name_taken(name):
        raise ValueError(f"A server named '{name}' is already registered.")

    server = McpServer(name=name)
    server.label = form.get("label") or name
    server.description = form.get("description", "")
    server.category = form.get("category") or f"{install_method}-installed"
    server.transport = "stdio"
    server.enabled = True
    server.allow_user_override = True
    server.vaultwarden_item_name = f"MCP-{server.name}"
    server.install_method = install_method
    server.install_status = "queued"

    non_secret, secret_values, required_keys = _parse_env_rows(form)
    server.env_config = non_secret
    server.env_var_names = list(secret_values.keys())
    server.required_env_keys = list(required_keys)

    db.session.add(server)
    grant_new_server(server)
    db.session.commit()

    if secret_values:
        try:
            secret_store.save_server_secrets(server, secret_values)
        except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
            flash(f"Server registered, but credentials could not be saved: {exc}", "error")

    return server


@bp.route("/install/pip", methods=["POST"])
@admin_required
def install_pip():
    blocked = _demo_mode_blocked()
    if blocked:
        return blocked

    package_spec = (request.form.get("package_spec") or "").strip()
    expected_binary = (request.form.get("expected_binary") or "").strip()
    if not package_spec or not expected_binary:
        flash("Package spec and expected binary name are both required.", "error")
        return redirect(url_for("admin.install_wizard"))
    try:
        installer.validate_pip_spec(package_spec)
        installer.validate_binary_name(expected_binary)
    except installer.InstallError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.install_wizard"))

    try:
        server = _create_install_server(request.form, "pip")
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.install_wizard"))

    server.package_spec = package_spec
    server.expected_binary = expected_binary
    db.session.commit()

    try:
        install_path = installer.start_pip_install(server.name, package_spec, expected_binary)
        server.install_path = install_path
        db.session.commit()
    except installer.InstallError as exc:
        server.install_status = "failed"
        server.install_error = str(exc)[:500]
        db.session.commit()
        flash(f"Could not start pip install: {exc}", "error")
        return redirect(url_for("admin.install_wizard"))

    audit.log_audit_event(
        "admin_change", "success", user=current_user, server=server,
        error_message=f"pip install started for '{server.name}' ({package_spec})",
    )
    flash(f"Installing '{server.name}' via pip — refresh this page to check progress.", "success")
    return redirect(url_for("admin.install_wizard"))


@bp.route("/install/npm", methods=["POST"])
@admin_required
def install_npm():
    blocked = _demo_mode_blocked()
    if blocked:
        return blocked

    package_spec = (request.form.get("package_spec") or "").strip()
    expected_binary = (request.form.get("expected_binary") or "").strip()
    if not package_spec or not expected_binary:
        flash("Package spec and expected binary name are both required.", "error")
        return redirect(url_for("admin.install_wizard"))
    try:
        installer.validate_npm_spec(package_spec)
        installer.validate_binary_name(expected_binary)
    except installer.InstallError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.install_wizard"))

    try:
        server = _create_install_server(request.form, "npm")
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.install_wizard"))

    server.package_spec = package_spec
    server.expected_binary = expected_binary
    db.session.commit()

    try:
        install_path = installer.start_npm_install(server.name, package_spec, expected_binary)
        server.install_path = install_path
        db.session.commit()
    except installer.InstallError as exc:
        server.install_status = "failed"
        server.install_error = str(exc)[:500]
        db.session.commit()
        flash(f"Could not start npm install: {exc}", "error")
        return redirect(url_for("admin.install_wizard"))

    audit.log_audit_event(
        "admin_change", "success", user=current_user, server=server,
        error_message=f"npm install started for '{server.name}' ({package_spec})",
    )
    flash(f"Installing '{server.name}' via npm — refresh this page to check progress.", "success")
    return redirect(url_for("admin.install_wizard"))


@bp.route("/install/docker", methods=["POST"])
@admin_required
def install_docker():
    blocked = _demo_mode_blocked()
    if blocked:
        return blocked

    image_ref = (request.form.get("image_ref") or "").strip()
    if not image_ref:
        flash("Docker image reference is required.", "error")
        return redirect(url_for("admin.install_wizard"))
    try:
        installer.validate_image_ref(image_ref)
    except installer.InstallError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.install_wizard"))

    if not installer.docker_available():
        flash(
            "Docker CLI is not usable by the mcprack service account — this requires adding "
            "it to the 'docker' group (equivalent to root access), a deliberate manual step: "
            "sudo usermod -aG docker mcprack && systemctl restart mcprack. "
            "See README § Installing new MCP servers for the security tradeoff.",
            "error",
        )
        return redirect(url_for("admin.install_wizard"))

    try:
        server = _create_install_server(request.form, "docker")
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.install_wizard"))

    server.package_spec = image_ref
    server.command = "docker"
    server.args = ["run", "--rm", "-i", image_ref]
    db.session.commit()

    installer.start_docker_pull(server.name, image_ref)

    audit.log_audit_event(
        "admin_change", "success", user=current_user, server=server,
        error_message=f"docker pull started for '{server.name}' ({image_ref})",
    )
    flash(f"Pulling image for '{server.name}' — refresh this page to check progress.", "success")
    return redirect(url_for("admin.install_wizard"))


@bp.route("/install/<int:server_id>/status")
@admin_required
def install_status(server_id):
    """JSON polling endpoint. Finalizes install_status/install_error/
    installed_version/installed_at on the McpServer row the first time a
    terminal state (success/failed) is observed — safe to call repeatedly,
    since re-finalizing an already-terminal row is a harmless no-op."""
    server = db.get_or_404(McpServer, server_id)
    if not server.install_method:
        return jsonify({"error": "not an installer-managed server"}), 400

    result = installer.get_install_status(server.name)

    if server.install_status not in ("success", "failed") and result["status"] in ("success", "failed"):
        if result["status"] == "success":
            binary_path = None
            if server.install_method == "pip":
                binary_path = installer.verify_pip_binary(server.install_path, server.expected_binary)
            elif server.install_method == "npm":
                binary_path = installer.verify_npm_binary(server.install_path, server.expected_binary)
            elif server.install_method == "docker":
                binary_path = "docker" if installer.verify_docker_image(server.package_spec) else None

            if binary_path:
                if server.install_method != "docker":
                    server.command = binary_path
                server.install_status = "success"
                server.install_error = None
                server.installed_version = installer.resolve_installed_version(
                    server.install_method, server.install_path, server.package_spec
                )
                server.installed_at = datetime.now(timezone.utc)
                server.detected_env_vars = env_detection.detect_env_vars(server)
            else:
                server.install_status = "failed"
                server.install_error = (
                    f"Install succeeded but expected binary '{server.expected_binary}' was not "
                    "found — check the log for the actual installed script name."
                )[:500]
        else:
            server.install_status = "failed"
            server.install_error = (result["error"] or "")[:500]
        db.session.commit()
        _invalidate_health_cache()

    return jsonify(
        {
            "status": server.install_status,
            "error": server.install_error,
            "log_tail": result["log_tail"],
            "installed_version": server.installed_version,
        }
    )


@bp.route("/install/<int:server_id>/uninstall", methods=["POST"])
@admin_required
def install_uninstall(server_id):
    blocked = _demo_mode_blocked()
    if blocked:
        return blocked

    server = db.get_or_404(McpServer, server_id)
    server_name = server.name

    # every user's process, not only the subscribers': the web chat runs
    # permitted servers that are not selected, too
    user_proxy.stop_server_proxies(server.id)

    installer.uninstall(server)

    db.session.delete(server)
    db.session.commit()
    _invalidate_health_cache()
    audit.log_audit_event(
        "admin_change", "success", user=current_user, server_name=server_name,
        error_message="installer-managed server uninstalled",
    )
    flash(f"Uninstalled '{server_name}'.", "success")
    return redirect(url_for("admin.install_wizard"))


@bp.route("/vaultwarden/wizard")
@admin_required
def vaultwarden_wizard():
    steps = vaultwarden.diagnose()
    return render_template(
        "admin/vaultwarden_wizard.html",
        steps=steps,
        vaultwarden_configured=secret_store.is_vaultwarden_configured(),
    )


@bp.route("/otel/wizard")
@admin_required
def otel_wizard():
    """Read-only status page + on-demand connectivity test — same pattern
    as the Vaultwarden wizard above, but for OpenTelemetry export."""
    from . import telemetry

    state = telemetry.status()
    return render_template("admin/otel_wizard.html", state=state)


@bp.route("/oauth/wizard")
@admin_required
def oauth_wizard():
    """Read-only status for the optional MCP OAuth Authorization Server."""
    from flask import current_app, request

    enabled = bool(current_app.config.get("OAUTH_ENABLED"))
    public_base = (current_app.config.get("PUBLIC_BASE_URL") or "").rstrip("/")
    issuer = public_base or request.url_root.rstrip("/")
    state = {
        "enabled": enabled,
        "public_base_url": public_base,
        "insecure_transport": bool(current_app.config.get("OAUTH_ALLOW_INSECURE_TRANSPORT")),
        "as_metadata_url": f"{issuer}/.well-known/oauth-authorization-server",
        "prm_url": f"{issuer}/.well-known/oauth-protected-resource",
    }
    return render_template("admin/oauth_wizard.html", state=state)


def _run_ldap_diagnostic(values):
    server_url = values["LDAP_SERVER"]
    parsed = urlsplit(server_url)
    if (
        parsed.scheme not in {"ldap", "ldaps"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("LDAP_SERVER must be an ldap:// or ldaps:// URL without credentials or a path.")
    parsed.port

    starttls = bool(current_app.config.get("LDAP_STARTTLS")) and parsed.scheme == "ldap"
    tls = None
    if parsed.scheme == "ldaps" or starttls:
        tls = ldap3.Tls(
            validate=ssl.CERT_REQUIRED if current_app.config.get("LDAP_TLS_VALIDATE", True) else ssl.CERT_NONE,
            ca_certs_file=current_app.config.get("LDAP_CA_FILE") or None,
        )
    server = ldap3.Server(server_url, get_info=None, connect_timeout=5, tls=tls)
    auto_bind = ldap3.AUTO_BIND_TLS_BEFORE_BIND if starttls else True
    try:
        user_filter = values["LDAP_USER_FILTER"] % {
            "user": escape_filter_chars("mcprack-diagnostic-nonexistent")
        }
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("LDAP_USER_FILTER has an invalid user placeholder or format.") from exc

    with ldap3.Connection(
        server,
        user=values["LDAP_BIND_DN"] or None,
        password=values["LDAP_BIND_PASSWORD"] or None,
        auto_bind=auto_bind,
        receive_timeout=5,
    ) as connection:
        for label, base_dn in (
            ("LDAP_BASE_DN", values["LDAP_BASE_DN"]),
            ("LDAP_USER_OU", values["LDAP_USER_OU"]),
        ):
            connection.search(
                search_base=base_dn,
                search_filter="(objectClass=*)",
                search_scope=ldap3.BASE,
                attributes=["objectClass"],
                time_limit=5,
            )
            result = connection.result or {}
            if result.get("result") != 0 or not connection.entries:
                message = result.get("message") or "distinguished name was not found"
                raise ValueError(f"{label} check failed: {message}")

        connection.search(
            search_base=values["LDAP_USER_OU"],
            search_filter=user_filter,
            search_scope=ldap3.SUBTREE,
            attributes=[],
            size_limit=1,
            time_limit=5,
        )
        result = connection.result or {}
        if result.get("result") not in (0, 4):
            message = result.get("message") or f"LDAP result code {result.get('result')}"
            raise ValueError(f"LDAP_USER_FILTER check failed: {message}")


@bp.route("/ldap/diagnostics", methods=["GET", "POST"])
@admin_required
def ldap_diagnostics():
    field_names = (
        "LDAP_SERVER",
        "LDAP_BASE_DN",
        "LDAP_USER_OU",
        "LDAP_USER_FILTER",
        "LDAP_BIND_DN",
        "LDAP_BIND_PASSWORD",
    )
    configured_password = current_app.config.get("LDAP_BIND_PASSWORD", "") or ""
    values = {name: current_app.config.get(name, "") or "" for name in field_names}
    error = None
    config_fragment = None

    if request.method == "POST":
        values = {name: request.form.get(name, "") for name in field_names}
        values.update({name: value.strip() for name, value in values.items() if name != "LDAP_BIND_PASSWORD"})
        # A blank password field means "the configured one" - the page never
        # shows that password, so an administrator who does not retype it
        # still tests (and gets the fragment for) the real configuration.
        if not values["LDAP_BIND_PASSWORD"]:
            values["LDAP_BIND_PASSWORD"] = configured_password
        if any("\n" in value or "\r" in value for value in values.values()):
            error = "LDAP settings must each be a single line."
        elif any(not values[name] for name in field_names[:4]):
            error = "LDAP_SERVER, LDAP_BASE_DN, LDAP_USER_OU and LDAP_USER_FILTER are required."
        else:
            try:
                _run_ldap_diagnostic(values)
            except (LDAPException, OSError, TypeError, ValueError) as exc:
                error = str(exc) or exc.__class__.__name__
            else:
                fragment_values = {"LDAP_ENABLED": "true", **values}
                if current_app.config.get("LDAP_STARTTLS"):
                    fragment_values["LDAP_STARTTLS"] = "true"
                if not current_app.config.get("LDAP_TLS_VALIDATE", True):
                    fragment_values["LDAP_TLS_VALIDATE"] = "false"
                if current_app.config.get("LDAP_CA_FILE"):
                    fragment_values["LDAP_CA_FILE"] = current_app.config["LDAP_CA_FILE"]
                config_fragment = "\n".join(
                    f"{name}={shlex.quote(str(value))}" for name, value in fragment_values.items()
                )

    # Never put a password into the page: not the configured one (a GET must
    # not reveal a secret to a session that has not just re-authenticated, nor
    # on the public demo), and not an echo of what was typed. Only the
    # confirmed fragment of a successful POST - gated by a fresh login and
    # blocked in demo mode - carries it, on purpose.
    password_configured = bool(configured_password)
    values["LDAP_BIND_PASSWORD"] = ""

    return render_template(
        "admin/ldap_diagnostics.html",
        values=values,
        error=error,
        config_fragment=config_fragment,
        password_configured=password_configured,
    )


@bp.route("/otel/wizard/test", methods=["POST"])
@admin_required
def otel_wizard_test():
    from . import telemetry

    ok, detail = telemetry.send_test_signal()
    flash(detail, "success" if ok else "error")
    return redirect(url_for("admin.otel_wizard"))


def _flash_migration_summary(summary, moved_key, verb):
    moved = summary.get(moved_key, [])
    failed = summary.get("failed", [])
    if moved:
        flash(f"{verb} {len(moved)} item(s): {', '.join(moved)}.", "success")
    if failed:
        detail = "; ".join(f"{label}: {err}" for label, err in failed)
        flash(f"{len(failed)} item(s) could not be {verb.lower()}: {detail}", "error")
    if not moved and not failed:
        flash("Nothing to do — no locally stored secrets found.", "success")


@bp.route("/vaultwarden/migrate-to-vaultwarden", methods=["POST"])
@admin_required
def vaultwarden_migrate_to_vaultwarden():
    """Move secrets accumulated locally (while Vaultwarden was unconfigured)
    into Vaultwarden, now that it's configured and reachable. Verifies each
    write before clearing the local copy."""
    try:
        summary = secret_store.migrate_local_to_vaultwarden()
    except secret_store.SecretStoreError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.vaultwarden_wizard"))

    _flash_migration_summary(summary, "moved", "Moved to Vaultwarden")
    _invalidate_health_cache()
    return redirect(url_for("admin.vaultwarden_wizard"))


@bp.route("/vaultwarden/snapshot-to-local", methods=["POST"])
@admin_required
def vaultwarden_snapshot_to_local():
    """Copy everything currently in Vaultwarden into the local encrypted
    store, without touching Vaultwarden's copy — run this before a planned
    Vaultwarden outage so mcprack can be switched to local-only mode
    (unset BW_SERVER) for the duration without losing access to secrets."""
    try:
        summary = secret_store.snapshot_vaultwarden_to_local()
    except secret_store.SecretStoreError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.vaultwarden_wizard"))

    _flash_migration_summary(summary, "copied", "Copied to local storage")
    return redirect(url_for("admin.vaultwarden_wizard"))


def _database_info():
    """Which database the app is running on, for the admin System
    information card. The connection string is rendered through
    SQLAlchemy's hide_password=True, so the credential from the URI never
    reaches the browser."""
    from sqlalchemy import text
    from sqlalchemy.engine import make_url

    url = make_url(current_app.config["SQLALCHEMY_DATABASE_URI"])
    dialect = url.get_dialect().name

    engine_labels = {
        "postgresql": "PostgreSQL",
        "mysql": "MySQL/MariaDB",
        "sqlite": "SQLite",
    }

    version = None
    try:
        if dialect == "postgresql":
            raw = db.session.execute(text("SELECT version()")).scalar() or ""
            # "PostgreSQL 17.11 (Debian ...) on x86_64 ..." → "PostgreSQL 17.11"
            version = " ".join(raw.split()[:2])
        elif dialect == "mysql":
            version = db.session.execute(text("SELECT VERSION()")).scalar()
        elif dialect == "sqlite":
            version = db.session.execute(text("SELECT sqlite_version()")).scalar()
    except Exception:
        # A probe failure must not take the whole admin page down.
        logger.warning("Could not determine database version (dialect=%s)", dialect, exc_info=True)

    if dialect == "sqlite":
        database = url.database or ":memory:"
    else:
        database = url.database or "—"

    return {
        "engine": engine_labels.get(dialect, dialect),
        "version": version,
        "host": url.host or "—",
        "port": url.port or "—",
        "database": database,
        "uri": url.render_as_string(hide_password=True),
    }


@bp.route("/proxy-instances")
@admin_required
def proxy_instances():
    user_proxy.cleanup_idle_proxies()
    rows = user_proxy.list_proxy_instances()

    selections = (
        UserServerSelection.query.join(User, User.id == UserServerSelection.user_id)
        .join(McpServer, McpServer.id == UserServerSelection.server_id)
        .order_by(User.username, McpServer.name)
        .all()
    )

    user_ids = {row["user_id"] for row in rows} | {s.user_id for s in selections}
    server_ids = {row["server_id"] for row in rows} | {s.server_id for s in selections}
    users = {u.id: u for u in User.query.filter(User.id.in_(user_ids)).all()} if user_ids else {}
    servers = {s.id: s for s in McpServer.query.filter(McpServer.id.in_(server_ids)).all()} if server_ids else {}

    running_pairs = {(row["user_id"], row["server_id"]) for row in rows if row["running"]}

    for row in rows:
        user = users.get(row["user_id"])
        server = servers.get(row["server_id"])
        row["username"] = user.username if user else f"user#{row['user_id']}"
        row["server_name"] = server.name if server else f"server#{row['server_id']}"

    subscription_rows = [
        {
            "user_id": sel.user_id,
            "server_id": sel.server_id,
            "username": (users.get(sel.user_id).username if users.get(sel.user_id) else f"user#{sel.user_id}"),
            "server_name": (servers.get(sel.server_id).name if servers.get(sel.server_id) else f"server#{sel.server_id}"),
            "selected_at": sel.selected_at,
            "proxy_running": (sel.user_id, sel.server_id) in running_pairs,
            "is_stdio_proxy_candidate": bool(servers.get(sel.server_id) and servers[sel.server_id].command and not servers[sel.server_id].url),
        }
        for sel in selections
    ]

    return render_template(
        "admin/proxy_instances.html",
        rows=rows,
        subscription_rows=subscription_rows,
        db_info=_database_info(),
    )


@bp.route("/skills", methods=["GET", "POST"])
@admin_required
def skills():
    """Which installed Agent Skills users may choose."""
    if request.method == "POST":
        skills_catalog.set_enabled_skills([
            key.removeprefix("skill_state_")
            for key, value in request.form.items()
            if key.startswith("skill_state_") and value == "on"
        ])
        db.session.commit()
        audit.log_audit_event(
            "admin_change",
            "success",
            user=current_user,
            error_message="enabled skills: " + ", ".join(sorted(skills_catalog.enabled_slugs())),
        )
        flash(_("Skills saved."), "success")
        return redirect(url_for("admin.skills"))

    rows = []
    enabled = skills_catalog.enabled_slugs()
    for skill in skills_catalog.installed_skills():
        bundle = chat_skills.read_skill_bundle(skills_catalog.skills_dir(), skill["id"])
        rows.append({
            **skill,
            "enabled": skill["id"] in enabled,
            "has_scripts": bool(bundle and bundle["has_scripts"]),
            "distributable": bundle is not None,
        })
    return render_template("admin/skills.html", skills=rows, skills_dir=skills_catalog.skills_dir())


@bp.route("/llm")
@admin_required
def llm_models():
    from . import llm_backends, llm_gateway

    return render_template(
        "admin/llm_models.html",
        models=llm_gateway.all_models(include_disabled=True),
        upstreams=llm_gateway.upstreams(),
        offering=llm_backends.backends_offering(),
        backends=llm_backends.targets(),
        chat_windows=_chat_windows(),
    )


def _chat_windows():
    """One /chat window per model the signed-in administrator can pick in the
    chat: enabled, available, configured and granted to them."""
    if not current_app.config.get("CHAT_ENABLED", True) or not current_user.chat_allowed:
        return []
    from .chat import _chat_models

    return [{"id": view["id"], "url": url_for("chat.index", model=view["id"], new=1)}
            for view in _chat_models()]


@bp.route("/llm/sync", methods=["POST"])
@admin_required
def llm_models_sync():
    from . import llm_gateway

    provider = (request.form.get("provider") or "").strip() or None
    backend = (request.form.get("backend") or "").strip() or None
    try:
        result = llm_gateway.sync_upstream_models(provider=provider, backend=backend)
    except RuntimeError as exc:
        flash(str(exc), "error")
    else:
        flash(
            f"Upstream lists {result['total']} model(s): {len(result['created'])} added (disabled), "
            f"{len(result['missing'])} hidden, {len(result['restored'])} available again, "
            f"{len(result['repriced'])} repriced.",
            "success",
        )
        for name, message in result["errors"].items():
            flash(f"{name}: {message}", "error")
    return redirect(url_for("admin.llm_backends" if backend else "admin.llm_models"))


@bp.route("/llm/diagnostics", methods=["GET", "POST"])
@admin_required
def llm_diagnostics():
    """Status and on-demand connectivity test of the LLM gateway's upstream
    ("source") LLMs - the page behind System → Source LLM Diagnostics. The POST
    only asks each upstream for its model list; nothing is changed."""
    from . import capacity, llm_backends, llm_gateway
    from .models import LlmModel

    checks = llm_gateway.diagnose() if request.method == "POST" else None
    inventory = {}
    for model in LlmModel.query.all():
        counts = inventory.setdefault(model.provider or "local", {"total": 0, "available": 0, "enabled": 0})
        counts["total"] += 1
        counts["available"] += 1 if model.available else 0
        counts["enabled"] += 1 if model.enabled and model.available else 0
    backends = llm_backends.targets()
    return render_template(
        "admin/llm_diagnostics.html",
        upstreams=llm_gateway.upstreams(),
        backends=backends,
        threads=capacity.thread_report(sum(b.max_parallel for b in backends)),
        checks=checks,
        inventory=inventory,
    )


def _llm_backend_form(row):
    """Save the backend form; True on success, else flashes why not."""
    from . import llm_backends

    data = {key: request.form[key].strip() for key in ("name", "base_url", "max_parallel", "priority", "timeout")
            if key in request.form}
    for key in ("max_parallel", "priority"):
        if data.get(key) == "":
            del data[key]
    data["enabled"] = "enabled" in request.form
    key = (request.form.get("api_key") or "").strip()
    if key:
        data["api_key"] = key
    elif "remove_api_key" in request.form:
        data["api_key"] = ""
    new = row is None
    try:
        row = llm_backends.save_backend(row, data)
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "error")
        return False
    view = llm_backends.backend_view(row)
    audit.log_audit_event("admin_change", "success", user=current_user,
                          error_message=f"LLM backend '{row.name}' {'created' if new else 'updated'} "
                                        f"({view['base_url']})")
    flash(_("Backend %(name)s saved. Load its models to start using it.", name=row.name), "success")
    return True


@bp.route("/llm/backends")
@admin_required
def llm_backends():
    """The llama.cpp machines behind the local models of the LLM gateway."""
    from . import llm_backends as backends

    return render_template("admin/llm_backends.html", backends=backends.list_views())


@bp.route("/llm/backends/new", methods=["GET", "POST"])
@admin_required
def llm_backend_add():
    if request.method == "POST":
        if _llm_backend_form(None):
            return redirect(url_for("admin.llm_backends"))
        return render_template("admin/llm_backend_edit.html", backend=None, form=request.form), 400
    return render_template("admin/llm_backend_edit.html", backend=None, form={})


@bp.route("/llm/backends/<int:backend_id>/edit", methods=["GET", "POST"])
@admin_required
def llm_backend_edit(backend_id):
    from . import llm_backends as backends
    from .models import LlmBackend

    row = db.get_or_404(LlmBackend, backend_id)
    status = 200
    if request.method == "POST":
        if _llm_backend_form(row):
            return redirect(url_for("admin.llm_backends"))
        status = 400
    return render_template("admin/llm_backend_edit.html", backend=backends.backend_view(row),
                           form=request.form), status


@bp.route("/llm/backends/<int:backend_id>/delete", methods=["POST"])
@admin_required
def llm_backend_delete(backend_id):
    from . import llm_backends as backends
    from .models import LlmBackend

    row = db.get_or_404(LlmBackend, backend_id)
    name = row.name
    try:
        backends.delete_backend(row)
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        audit.log_audit_event("admin_change", "success", user=current_user,
                              error_message=f"LLM backend '{name}' removed")
        flash(_("Backend %(name)s removed.", name=name), "success")
    return redirect(url_for("admin.llm_backends"))


@bp.route("/llm/backends/<int:backend_id>/test", methods=["POST"])
@admin_required
def llm_backend_test(backend_id):
    from . import llm_backends as backends
    from .models import LlmBackend

    check = backends.check_backend(db.get_or_404(LlmBackend, backend_id))
    if check["ok"]:
        flash(_("%(name)s answered in %(ms)s ms. Models: %(models)s", name=check["name"], ms=check["latency_ms"],
                models=", ".join(check["models"]) or "—"), "success")
    else:
        flash(f"{check['name']}: {check['error']}", "error")
    return redirect(url_for("admin.llm_backends"))


def _form_number(name, cast, errors, label, minimum=0):
    """A numeric form field: None when blank, else cast(value); errors collects messages."""
    raw = (request.form.get(name) or "").strip().replace(",", ".")
    if not raw:
        return None
    try:
        value = cast(raw)
    except ValueError:
        errors.append(_("%(field)s must be a number.", field=label))
        return None
    if value < minimum:
        errors.append(_("%(field)s must not be negative.", field=label))
        return None
    return value


@bp.route("/llm/<int:model_id>/edit", methods=["GET", "POST"])
@admin_required
def llm_model_edit(model_id):
    """Enable, price and describe a model of the LLM gateway (what
    `mcprack llm model set` does on the command line)."""
    from .llm_cli import _apply
    from .models import LlmModel

    model = db.get_or_404(LlmModel, model_id)
    if request.method == "POST":
        errors = []
        values = {
            "name": (request.form.get("display_name") or "").strip() or None,
            "context_window": _form_number("context_window", int, errors, _("Context window")),
            "max_input_tokens": _form_number("max_input_tokens", int, errors, _("Max input tokens")),
            "max_output_tokens": _form_number("max_output_tokens", int, errors, _("Max output tokens")),
            "sort": _form_number("sort", int, errors, _("Sort"), minimum=-10**6),
            "vision": "supports_vision" in request.form,
            "thinking_toggle": "thinking_toggle" in request.form,
            "reasoning_efforts": request.form.get("reasoning_efforts") or "",
            "enabled": "enabled" in request.form,
            "make_default": "is_default" in request.form,
        }
        prices_changed = False
        for key, label in (("price_input", _("Input price")), ("price_output", _("Output price")),
                           ("price_cache_read", _("Cache-read price"))):
            price = _form_number(key, float, errors, label)
            if price is not None and price != getattr(model, key):
                values[key] = price
                prices_changed = True
        # A manual price takes the model off automatic pricing (llm sync).
        values["price_auto"] = "price_auto" in request.form and not prices_changed
        if values["enabled"] and not model.available:
            errors.append(_("The upstream no longer lists this model; it cannot be enabled."))
        if errors:
            for message in errors:
                flash(message, "error")
            return render_template("admin/llm_model_edit.html", model=model), 400
        was_enabled = model.enabled
        _apply(model, values)
        db.session.commit()
        audit.log_audit_event(
            "admin_change",
            "success",
            user=current_user,
            error_message=f"updated LLM model '{model.alias}'"
            + (" (enabled)" if model.enabled and not was_enabled else "")
            + (" (disabled)" if was_enabled and not model.enabled else "")
            + (" (prices changed)" if prices_changed else ""),
        )
        flash(_("Model %(alias)s saved.", alias=model.alias), "success")
        return redirect(url_for("admin.llm_models"))
    return render_template("admin/llm_model_edit.html", model=model)


@bp.route("/llm/<int:model_id>/state", methods=["POST"])
@admin_required
def llm_model_state(model_id):
    """The ON/OFF switch of the model list."""
    from .models import LlmModel

    model = db.get_or_404(LlmModel, model_id)
    state = request.form.get("state")
    if state not in ("on", "off"):
        abort(400)
    enabled = state == "on"
    if enabled and not model.available:
        abort(409)
    if enabled != model.enabled:
        model.enabled = enabled
        db.session.commit()
        audit.log_audit_event(
            "admin_change",
            "success",
            user=current_user,
            error_message=f"updated LLM model '{model.alias}' ({'enabled' if enabled else 'disabled'})",
        )
    return jsonify({"enabled": model.enabled, "chat_windows": _chat_windows()})


@bp.route("/proxy-instances/stop/<int:user_id>/<int:server_id>", methods=["POST"])
@admin_required
def proxy_instance_stop(user_id, server_id):
    user_proxy.stop_user_server_proxy(user_id, server_id)
    flash(f"Stopped per-user proxy for user #{user_id}, server #{server_id}.", "success")
    return redirect(url_for("admin.proxy_instances"))


@bp.route("/users")
@admin_required
def users_list():
    users = User.query.order_by(User.username).all()
    return render_template("admin/users_list.html", users=users)


@bp.route("/users/new", methods=["GET", "POST"])
@admin_required
def user_new():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password", "")
        problem = None
        if not username:
            problem = "A username is required."
        elif User.query.filter_by(username=username).first() is not None:
            problem = f"A user named '{username}' already exists."
        else:
            problem = passwords.check_strength(password, username)
        if problem:
            flash(problem, "error")
            return render_template("admin/user_form.html", user=None), 400
        try:
            artifact_quota_mb = parse_artifact_quota_mb(request.form.get("chat_artifact_quota_mb"))
        except ValueError as exc:
            flash(str(exc), "error")
            return render_template("admin/user_form.html", user=None), 400
        user = User(
            username=username,
            email=request.form.get("email", ""),
            auth_type="local",
            is_admin=request.form.get("is_admin") == "on",
            chat_allowed=request.form.get("chat_allowed") == "on",
            chat_artifact_quota_mb=artifact_quota_mb,
        )
        user.set_password(password)
        db.session.add(user)
        accounts.provision_starter_group(user)
        db.session.commit()
        if training.enabled() and request.form.get("training_mode_allowed") == "on":
            training.set_allowed(user, True, current_user)
        audit.log_audit_event(
            "admin_change",
            "success",
            user=current_user,
            error_message=f"user '{user.username}' created",
        )
        flash(f"Local user '{user.username}' created.", "success")
        return redirect(url_for("admin.users_list"))
    return render_template("admin/user_form.html", user=None)


def get_permission_map(user):
    """user_id's explicit per-server ACL as {server_id: is_allowed}. Shared
    by the user_edit view and the `mcprack user server allow/deny` CLI
    commands so both mutate a single-server entry without clobbering the
    rest of the user's ACL."""
    rows = UserServerPermission.query.filter_by(user_id=user.id).all()
    return {row.server_id: bool(row.is_allowed) for row in rows}


def get_effective_permission_map(user, servers):
    """Whether `user` may use each of `servers` right now, as {server_id:
    bool} - the same answer the catalog, the relay and the aggregate give
    (catalog._allowed_enabled_server_ids), including the servers without an
    explicit ACL row. That is the state to show and to start from when
    changing one entry: get_permission_map() alone knows only the explicit
    rows, and treating a missing row as "allowed" grants every server under
    STRICT_SERVER_PERMISSIONS the moment the ACL is written back."""
    allowed = catalog._allowed_enabled_server_ids(user.id)
    return {server.id: server.id in allowed for server in servers}


def set_user_server_permissions(user, available_servers, permission_overrides):
    """Replace user's explicit per-server ACL for available_servers.
    permission_overrides maps server_id -> is_allowed (bool); servers not
    present in the map default to allowed. Caller commits."""
    UserServerPermission.query.filter_by(user_id=user.id).delete()
    for server in available_servers:
        is_allowed = permission_overrides.get(server.id, True)
        db.session.add(
            UserServerPermission(
                user_id=user.id,
                server_id=server.id,
                is_allowed=bool(is_allowed),
            )
        )


def grant_new_server(server):
    """A newly registered server is usable by everybody who has an account at
    that moment (vitex#427); accounts created later are granted as before, and
    nobody is subscribed. Call once, for a new row only, so that a later
    update never overrides a deny. Caller commits."""
    db.session.flush()
    strict = current_app.config["STRICT_SERVER_PERMISSIONS"]
    with_acl = {row[0] for row in db.session.query(UserServerPermission.user_id).distinct()}
    for user in User.query.all():
        # Without STRICT_SERVER_PERMISSIONS a user with no rows already sees
        # every server, and a first row would hide all the others.
        if strict or user.id in with_acl:
            db.session.add(
                UserServerPermission(user_id=user.id, server_id=server.id, is_allowed=True)
            )


def _selected_instance_ids(user):
    """The user's subscribed private instances: the permission forms and
    templates do not list them, so saving must not drop them."""
    selected = {row.server_id for row in UserServerSelection.query.filter_by(user_id=user.id).all()}
    return selected & {server.id for server in server_instances.owned(user)}


def apply_template_to_user(user, template):
    """Replace user's server ACL + selection with what `template` defines.
    Never touches UserServerOverride rows — any per-user credentials the
    admin already set survive template application untouched, and can
    still be edited/reset afterwards. Caller commits. Shared by the
    Admin → Users "Apply template" action and the `mcprack template apply`
    CLI command."""
    available_servers = McpServer.query.filter_by(enabled=True, parent_id=None).all()
    entries = {e.server_id: e for e in template.entries}
    # A template must not cut the user's agent off from mcprack by merely not
    # pre-selecting the management server (the form stores a row for every
    # server); only an explicit deny does (vitex#440).
    kept = {
        row.server_id
        for row in UserServerSelection.query.join(McpServer, McpServer.id == UserServerSelection.server_id)
        .filter(UserServerSelection.user_id == user.id, McpServer.name == management_mcp.CATALOG_NAME)
        .all()
        if row.server_id not in entries or entries[row.server_id].is_allowed
    }

    permission_overrides = {server_id: e.is_allowed for server_id, e in entries.items()}
    set_user_server_permissions(user, available_servers, permission_overrides)

    selected_ids = {
        server_id for server_id, e in entries.items() if e.is_allowed and e.is_selected
    }
    catalog.set_user_selection(user.id, selected_ids | kept | _selected_instance_ids(user))
    user.config_template_id = template.id


@bp.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
@admin_required
def user_edit(user_id):
    user = db.get_or_404(User, user_id)
    available_servers = McpServer.query.filter_by(enabled=True, parent_id=None).order_by(McpServer.name).all()
    permission_map = get_effective_permission_map(user, available_servers)

    if request.method == "POST":
        new_password = request.form.get("password", "")
        if user.auth_type == "local" and new_password:
            problem = passwords.check_strength(new_password, user.username)
            if problem:
                flash(problem, "error")
                return redirect(url_for("admin.user_edit", user_id=user_id))
        user.is_admin = request.form.get("is_admin") == "on"
        user.is_active_flag = request.form.get("is_active") == "on"
        user.chat_allowed = request.form.get("chat_allowed") == "on"
        try:
            user.chat_artifact_quota_mb = parse_artifact_quota_mb(
                request.form.get("chat_artifact_quota_mb")
            )
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("admin.user_edit", user_id=user_id))
        if not user.is_active_flag:
            # a disabled account must not keep running MCP servers
            accounts.stop_processes(user)
        if user.auth_type == "local" and new_password:
            user.set_password(new_password)
            accounts.invalidate_sessions(user)

        # Persist explicit per-server ACL for currently available servers.
        permission_overrides = {
            server.id: request.form.get(f"server_access_{server.id}", "allow") != "deny"
            for server in available_servers
        }
        set_user_server_permissions(user, available_servers, permission_overrides)

        # Which servers should actually be included in this user's
        # generated config — catalog.set_user_selection restricts this to
        # servers allowed by the ACL just written above, so a
        # simultaneously-denied-and-checked server is silently dropped
        # rather than saved inconsistently.
        submitted_selected_ids = {
            int(sid) for sid in request.form.getlist("selected_server_id")
        }
        catalog.set_user_selection(user.id, submitted_selected_ids | _selected_instance_ids(user))

        db.session.commit()
        # the checkbox is only on the form while the feature is switched on
        if training.enabled():
            training.set_allowed(user, request.form.get("training_mode_allowed") == "on", current_user)
        audit.log_audit_event(
            "admin_change",
            "success",
            user=current_user,
            error_message=f"user '{user.username}' updated",
        )
        flash(f"User '{user.username}' updated.", "success")
        return redirect(url_for("admin.users_list"))

    selected_ids = {
        row.server_id for row in UserServerSelection.query.filter_by(user_id=user.id).all()
    }
    override_ids = {
        row.server_id for row in UserServerOverride.query.filter_by(user_id=user.id).all()
    }
    templates = ConfigTemplate.query.order_by(ConfigTemplate.name).all()
    server_topics = {server.id: catalog.server_info.topics(server) for server in available_servers}
    saved_chats_total = ChatHistory.query.filter_by(user_id=user.id).count()
    saved_chats = (
        ChatHistory.query.filter_by(user_id=user.id)
        .order_by(ChatHistory.updated_at.desc())
        .limit(20)
        .all()
    )

    return render_template(
        "admin/user_form.html",
        training_state=training.status(user),
        user=user,
        available_servers=available_servers,
        servers=available_servers,
        server_topics=server_topics,
        available_topics=sorted({t for topics in server_topics.values() for t in topics}),
        permission_map=permission_map,
        selected_ids=selected_ids,
        override_ids=override_ids,
        templates=templates,
        clients=list(catalog.RENDERERS.keys()),
        saved_chats=saved_chats,
        saved_chats_total=saved_chats_total,
    )


@bp.route("/users/<int:user_id>/chats/<chat_id>/delete", methods=["POST"])
@admin_required
def user_delete_chat(user_id, chat_id):
    user = db.get_or_404(User, user_id)
    try:
        chat_id = chat_artifacts.validate_chat_id(chat_id)
    except chat_artifacts.ChatArtifactError as exc:
        return jsonify(error={"code": "invalid_chat_id", "message": str(exc)}), 400
    history = ChatHistory.query.filter_by(user_id=user.id, chat_id=chat_id).one_or_none()
    if history is None:
        return jsonify(error={"code": "not_found", "message": "saved chat not found"}), 404
    chat_artifacts.remove_chat(user.id, chat_id)
    db.session.delete(history)
    if user.chat_active_id == chat_id:
        user.chat_active_id = None
    db.session.commit()
    audit.log_audit_event(
        "admin_change",
        "success",
        user=current_user,
        error_message=f"saved chat '{chat_id}' of user '{user.username}' deleted",
    )
    return jsonify(deleted=True)


@bp.route("/chat-storage")
@admin_required
def chat_storage():
    """Per-user chat history and file storage, so an administrator can see
    and free what the chat keeps."""
    rows = chat_artifacts.storage_overview()
    return render_template(
        "admin/chat_storage.html",
        rows=rows,
        total_bytes=sum(row["usage_bytes"] for row in rows),
        total_chats=sum(row["chat_count"] for row in rows),
    )


@bp.route("/chat-storage/purge", methods=["POST"])
@admin_required
def chat_storage_purge():
    user = db.get_or_404(User, request.form.get("user_id", type=int))
    scope = request.form.get("scope", "expired")
    if scope not in ("expired", "all"):
        flash("Unknown cleanup scope.", "error")
        return redirect(url_for("admin.chat_storage"))
    before = chat_artifacts.storage_usage(user.id)
    if scope == "all":
        rows = ChatHistory.query.filter_by(user_id=user.id).all()
        for row in rows:
            chat_artifacts.remove_chat(user.id, row.chat_id)
            db.session.delete(row)
        user.chat_active_id = None
        db.session.commit()
        count = len(rows)
    else:
        from .chat import expire_saved_history

        count = expire_saved_history(user)
    freed = max(0, before - chat_artifacts.storage_usage(user.id))
    audit.log_audit_event(
        "admin_change",
        "success",
        user=current_user,
        error_message=f"chat storage of '{user.username}' cleaned ({scope}): {count} chats",
    )
    flash(f"Removed {count} chat(s) of '{user.username}', {freed} bytes freed.", "success")
    return redirect(url_for("admin.chat_storage"))


@bp.route("/users/<int:user_id>/revoke-tokens", methods=["POST"])
@admin_required
def user_revoke_tokens(user_id):
    """Revoke everything the user holds for programmatic access (MCP proxy
    URLs, API tokens, OAuth tokens) and stop their running MCP servers. The
    user keeps their account and can download a fresh configuration."""
    user = db.get_or_404(User, user_id)
    accounts.revoke_tokens(user)
    db.session.commit()
    accounts.stop_processes(user)
    audit.log_audit_event(
        "admin_change", "success", user=current_user, error_message=f"tokens of '{user.username}' revoked"
    )
    flash(
        f"All tokens of '{user.username}' were revoked. They must download a new configuration.",
        "success",
    )
    return redirect(url_for("admin.user_edit", user_id=user_id))


@bp.route("/users/<int:user_id>/training-delete", methods=["POST"])
@admin_required
def user_training_delete(user_id):
    """Delete everything collected from a user in training mode."""
    user = db.get_or_404(User, user_id)
    removed = training.delete_samples(user, actor=current_user)
    flash(_("%(count)s collected samples deleted.", count=removed), "success")
    return redirect(url_for("admin.user_edit", user_id=user_id))


@bp.route("/users/<int:user_id>/mfa-reset", methods=["POST"])
@admin_required
def user_mfa_reset(user_id):
    """Switch a user's second factor off - for somebody who has lost both their
    device and their recovery codes. Their sessions end, so the change cannot
    be preceded by one the previous holder of a stolen device still has open."""
    user = db.get_or_404(User, user_id)
    mfa.disable(user)
    accounts.invalidate_sessions(user)
    db.session.commit()
    audit.log_audit_event(
        "mfa_change", "success", user=current_user, error_message=f"two-factor authentication of '{user.username}' reset by an administrator"
    )
    flash(f"Two-factor authentication of '{user.username}' was reset.", "success")
    return redirect(url_for("admin.user_edit", user_id=user_id))


@bp.route("/users/<int:user_id>/apply-template", methods=["POST"])
@admin_required
def user_apply_template(user_id):
    user = db.get_or_404(User, user_id)
    template_id = request.form.get("template_id", type=int)
    template = db.get_or_404(ConfigTemplate, template_id) if template_id else None
    if template is None:
        flash("Choose a template to apply first.", "error")
        return redirect(url_for("admin.user_edit", user_id=user_id))

    apply_template_to_user(user, template)
    db.session.commit()
    audit.log_audit_event(
        "admin_change",
        "success",
        user=current_user,
        error_message=f"template '{template.name}' applied to user '{user.username}'",
    )
    flash(f"Applied template '{template.label}' to '{user.username}'.", "success")
    return redirect(url_for("admin.user_edit", user_id=user_id))


@bp.route("/users/<int:user_id>/override/<int:server_id>", methods=["GET", "POST"])
@admin_required
def user_override(user_id, server_id):
    """Admin-facing equivalent of catalog.override: set/reset this user's
    personal credentials for one server. Unlike the self-service version,
    this works even when server.allow_user_override is False — an admin
    preparing a non-technical user's config from scratch must be able to
    set individual values regardless of whether that user could ever do it
    themselves."""
    target_user = db.get_or_404(User, user_id)
    server = db.get_or_404(McpServer, server_id)

    if request.method == "POST":
        if request.form.get("action") == "reset":
            try:
                secret_store.delete_user_override(server, target_user)
            except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
                flash(f"Could not reach Vaultwarden: {exc}", "error")
                return redirect(url_for("admin.user_edit", user_id=user_id))
            db.session.commit()
            audit.log_audit_event(
                "admin_change",
                "success",
                user=current_user,
                server=server,
                error_message=f"reverted '{target_user.username}' override to default",
            )
            flash(f"Reverted '{target_user.username}' to the default credentials for '{server.label}'.", "success")
            return redirect(url_for("admin.user_edit", user_id=user_id))

        user_non_secret, user_secret, error = catalog.parse_user_override_form(server, request.form)
        if error:
            flash(error, "error")
            return render_template(
                "admin/user_override_form.html",
                target_user=target_user,
                server=server,
                env_rows=catalog.override_rows_from_form(server, request.form),
                known_keys=catalog.get_server_known_keys(server),
                env_text=request.form.get("env_text", ""),
                has_override=True,
            )

        try:
            secret_store.save_user_override(server, target_user, user_non_secret, user_secret)
        except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
            flash(f"Could not save credentials: {exc}", "error")
            return redirect(url_for("admin.user_edit", user_id=user_id))

        db.session.commit()
        audit.log_audit_event(
            "admin_change",
            "success",
            user=current_user,
            server=server,
            error_message=f"set individual credentials for '{target_user.username}'",
        )
        flash(f"Saved individual credentials for '{target_user.username}' on '{server.label}'.", "success")
        return redirect(url_for("admin.user_edit", user_id=user_id))

    env_rows, known_keys, has_override = catalog.get_user_override_context(server, target_user)
    env_text = "\n".join(f"{r['key']}={r['value']}" for r in env_rows if r["is_overridden"])

    return render_template(
        "admin/user_override_form.html",
        target_user=target_user,
        server=server,
        env_rows=env_rows,
        known_keys=known_keys,
        env_text=env_text,
        has_override=has_override,
    )


@bp.route("/templates")
@admin_required
def templates_list():
    templates = ConfigTemplate.query.order_by(ConfigTemplate.name).all()
    return render_template("admin/templates_list.html", templates=templates)


def set_template_servers(template, entries):
    """Replace template's full server list. `entries` is an iterable of
    dicts/mappings with at least 'server_id', and optionally 'is_allowed'
    (default True) and 'is_selected' (default False, forced False whenever
    is_allowed is False). Shared by the admin web form and the JSON API's
    template create/update endpoints so both stay consistent. Caller
    commits. Raises KeyError if an entry is missing 'server_id'."""
    ConfigTemplateServer.query.filter_by(template_id=template.id).delete()
    for entry in entries:
        server_id = entry["server_id"]
        is_allowed = bool(entry.get("is_allowed", True))
        is_selected = is_allowed and bool(entry.get("is_selected", False))
        db.session.add(
            ConfigTemplateServer(
                template_id=template.id,
                server_id=server_id,
                is_allowed=is_allowed,
                is_selected=is_selected,
            )
        )


def _apply_template_form(template, form, available_servers):
    """HTML form entry point: builds a plain entries list from the
    Werkzeug form and delegates to set_template_servers."""
    template.label = form.get("label") or template.name
    template.description = form.get("description", "") or ""

    entries = [
        {
            "server_id": server.id,
            "is_allowed": form.get(f"template_allow_{server.id}") is not None,
            "is_selected": form.get(f"template_select_{server.id}") is not None,
        }
        for server in available_servers
    ]
    set_template_servers(template, entries)


@bp.route("/templates/new", methods=["GET", "POST"])
@admin_required
def template_new():
    available_servers = McpServer.query.filter_by(enabled=True, parent_id=None).order_by(McpServer.name).all()
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if not name:
            flash("Template name is required.", "error")
            return render_template("admin/template_form.html", template=None, available_servers=available_servers, entry_map={})
        if ConfigTemplate.query.filter_by(name=name).first():
            flash(f"A template named '{name}' already exists.", "error")
            return render_template("admin/template_form.html", template=None, available_servers=available_servers, entry_map={})

        template = ConfigTemplate(name=name, label=request.form.get("label") or name)
        db.session.add(template)
        db.session.flush()
        _apply_template_form(template, request.form, available_servers)
        db.session.commit()
        audit.log_audit_event(
            "admin_change", "success", user=current_user, error_message=f"template '{name}' created"
        )
        flash(f"Template '{template.label}' created.", "success")
        return redirect(url_for("admin.templates_list"))

    return render_template(
        "admin/template_form.html", template=None, available_servers=available_servers, entry_map={}
    )


@bp.route("/templates/<int:template_id>/edit", methods=["GET", "POST"])
@admin_required
def template_edit(template_id):
    template = db.get_or_404(ConfigTemplate, template_id)
    available_servers = McpServer.query.filter_by(enabled=True, parent_id=None).order_by(McpServer.name).all()

    if request.method == "POST":
        _apply_template_form(template, request.form, available_servers)
        db.session.commit()
        audit.log_audit_event(
            "admin_change", "success", user=current_user, error_message=f"template '{template.name}' updated"
        )
        flash(f"Template '{template.label}' updated.", "success")
        return redirect(url_for("admin.templates_list"))

    entry_map = {e.server_id: e for e in template.entries}
    return render_template(
        "admin/template_form.html",
        template=template,
        available_servers=available_servers,
        entry_map=entry_map,
    )


@bp.route("/templates/<int:template_id>/delete", methods=["POST"])
@admin_required
def template_delete(template_id):
    template = db.get_or_404(ConfigTemplate, template_id)
    name = template.name
    db.session.delete(template)
    db.session.commit()
    audit.log_audit_event(
        "admin_change", "success", user=current_user, error_message=f"template '{name}' deleted"
    )
    flash(f"Template '{name}' deleted.", "success")
    return redirect(url_for("admin.templates_list"))


@bp.route("/users/<int:user_id>/config/<client>")
@admin_required
def user_config_view(user_id, client):
    target_user = db.get_or_404(User, user_id)
    config_json, filename, error_message = catalog._build_client_config_json(client, user=target_user, mode=request.args.get("mode"))
    if config_json is None:
        flash(error_message, "error")
        return redirect(url_for("admin.user_edit", user_id=user_id))

    return render_template(
        "admin/user_config_view.html",
        target_user=target_user,
        client=client,
        filename=filename,
        config_json=catalog.client_config_text(client, config_json)[0],
    )


@bp.route("/users/<int:user_id>/config/<client>/download")
@admin_required
def user_config_download(user_id, client):
    target_user = db.get_or_404(User, user_id)
    config_json, filename, error_message = catalog._build_client_config_json(client, user=target_user, mode=request.args.get("mode"))
    if config_json is None:
        flash(error_message, "error")
        audit.log_audit_event(
            "config_download",
            "error",
            user=target_user,
            error_message=(
                f"no config produced for client '{client}' "
                f"(requested by admin '{current_user.username}')"
            ),
        )
        return redirect(url_for("admin.user_edit", user_id=user_id))

    audit.log_audit_event(
        "config_download",
        "success",
        user=target_user,
        error_message=f"downloaded by admin '{current_user.username}'",
    )
    content, mimetype = catalog.client_config_text(client, config_json)
    return Response(
        content,
        mimetype=mimetype,
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


def build_audit_log_query(args):
    """Filtered (unordered) AuditLogEntry query from a request.args-like
    mapping, shared by the HTML view and the JSON API. Returns
    (query, filters_dict) — filters_dict echoes back the parsed filter
    values for display/serialization."""
    query = AuditLogEntry.query

    server_id = args.get("server_id", type=int)
    if server_id:
        query = query.filter(AuditLogEntry.server_id == server_id)

    user_id = args.get("user_id", type=int)
    if user_id:
        query = query.filter(AuditLogEntry.user_id == user_id)

    since = args.get("since", "").strip()
    if since:
        parsed = _parse_datetime_local(since)
        if parsed:
            query = query.filter(AuditLogEntry.timestamp >= parsed)

    until = args.get("until", "").strip()
    if until:
        parsed = _parse_datetime_local(until)
        if parsed:
            query = query.filter(AuditLogEntry.timestamp <= parsed)

    errors_only = args.get("errors_only") == "on"
    if errors_only:
        query = query.filter(AuditLogEntry.result == "error")

    filters = {
        "server_id": server_id,
        "user_id": user_id,
        "since": since,
        "until": until,
        "errors_only": errors_only,
    }
    return query, filters


@bp.route("/audit-log")
@admin_required
def audit_log():
    """Read-only, filterable view of the append-only audit trail. No route
    exists to edit or delete individual entries — see AuditLogEntry."""
    query, filters = build_audit_log_query(request.args)
    entries = query.order_by(AuditLogEntry.timestamp.desc()).limit(500).all()

    servers = McpServer.query.order_by(McpServer.name).all()
    users = User.query.order_by(User.username).all()

    return render_template(
        "admin/audit_log.html",
        entries=entries,
        servers=servers,
        users=users,
        filters=filters,
        retention_days=current_app.config.get("AUDIT_RETENTION_DAYS"),
    )


@bp.route("/audit-log/request/<request_id>")
@admin_required
def audit_log_request(request_id):
    """All entries sharing one request_id — the full proxy -> server ->
    response chain for a single incoming request, for troubleshooting."""
    entries = (
        AuditLogEntry.query.filter_by(request_id=request_id)
        .order_by(AuditLogEntry.timestamp.asc())
        .all()
    )
    trace_url_template = current_app.config.get("OTEL_TRACE_UI_URL_TEMPLATE")
    trace_url = None
    if trace_url_template:
        try:
            trace_url = trace_url_template.format(request_id=request_id, trace_id=request_id)
        except (KeyError, IndexError):
            trace_url = None
    return render_template(
        "admin/audit_log_detail.html",
        entries=entries,
        request_id=request_id,
        trace_url=trace_url,
    )


def _parse_datetime_local(value):
    """Parse an HTML <input type="datetime-local"> value ('YYYY-MM-DDTHH:MM')."""
    from datetime import datetime

    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None
