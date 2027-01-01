"""JSON REST API, mounted at /api/v1.

Authenticated the same way as the rest of the app (session cookie via
flask_login) plus a new bearer-token path (api_auth.py) for external
scripts/CI. Business logic is reused from admin.py/catalog.py wherever
possible rather than duplicated — this module is mostly serialization,
routing, and JSON request/response shaping.

CSRF is exempted for this whole blueprint at registration time in app.py:
bearer-token requests carry no ambient cookie for a forged cross-site
request to ride on, so CSRF protection has nothing to add for them, and no
browser JS calls into this API exist today either.
"""

import base64
import binascii
import copy
import functools
import json
import os
import re
from datetime import datetime, timedelta, timezone
from functools import wraps

import yaml
from flask import Blueprint, Response, abort, current_app, g, jsonify, request, stream_with_context
from flask_login import current_user

from . import accounts
from .config_formats import parse_efforts
from . import admin
from . import audit
from . import catalog
from . import chat_artifacts
from . import chat_skills
from . import env_detection
from . import env_policy
from . import mfa
from . import server_changes
from . import server_instances
from . import skills_catalog
from . import training
from . import user_icons
from . import passwords
from . import secret_store
from . import vaultwarden
from .extensions import csrf, db, limiter
from .models import (
    API_TOKEN_SCOPES,
    API_TOKEN_SCOPE_ALL,
    ApiToken,
    AuditLogEntry,
    ChatHistory,
    ChatPreset,
    ConfigTemplate,
    LlmModel,
    McpServer,
    User,
    UserServerAccessRequest,
    UserServerOverride,
    UserServerPermission,
    UserServerSelection,
)

bp = Blueprint("api", __name__, url_prefix="/api/v1")

_OPENAPI_PATH = os.path.join(os.path.dirname(__file__), "openapi", "openapi.yaml")


# --- response envelope + auth decorators -----------------------------------

def api_ok(data=None, status=200, **extra):
    body = {} if data is None else {"data": data}
    body.update(extra)
    return jsonify(body), status


def api_error(status, code, message):
    return jsonify(error={"code": code, "message": message}), status


def api_login_required(view):
    """Like flask_login's @login_required, but returns a 401 JSON envelope
    instead of redirecting to the HTML login page — the right behavior for
    a JSON API hit by curl/scripts with no valid cookie or bearer token."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated:
            return api_error(401, "unauthorized", "Authentication required")
        return view(*args, **kwargs)
    return wrapped


def api_admin_required(view):
    @wraps(view)
    @api_login_required
    def wrapped(*args, **kwargs):
        if not current_user.is_admin:
            return api_error(403, "forbidden", "Admin privileges required")
        # A browser session of an administrator without a second factor does
        # not reach the admin API either (MFA_REQUIRED_FOR_ADMINS). A bearer
        # token is not affected: it was created from an authenticated session.
        if getattr(g, "api_token", None) is None:
            from .auth import mfa_enrollment_required

            if mfa_enrollment_required():
                return api_error(
                    403,
                    "mfa_required",
                    "Administrators must set up two-factor authentication first (/account/mfa)",
                )
        # A bearer token must additionally carry an admin scope: admin:write
        # for mutating methods, admin:read (or admin:write) for GETs.
        # Session-cookie users are interactive and always pass.
        token = getattr(g, "api_token", None)
        if token is not None:
            required = ("admin:write",) if request.method != "GET" else ("admin:read", "admin:write")
            if not token.allows_any(required):
                return api_error(
                    403,
                    "insufficient_scope",
                    "This API token is not allowed to call this endpoint "
                    f"(required scope: {' or '.join(required)})",
                )
        return view(*args, **kwargs)
    return wrapped


def api_scope_required(*required_scopes):
    """Restrict a route to bearer tokens carrying one of `required_scopes`.
    Unrestricted tokens (no scope list — every token minted before scopes
    existed) pass too, and session-cookie users always pass: scopes are a
    property of API tokens, not of interactive browser sessions."""
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            token = getattr(g, "api_token", None)
            if token is not None and not token.allows_any(required_scopes):
                return api_error(
                    403,
                    "insufficient_scope",
                    "This API token is not allowed to call this endpoint "
                    f"(required scope: {' or '.join(required_scopes)})",
                )
            return view(*args, **kwargs)
        return wrapped
    return decorator


@bp.before_request
def _csrf_for_cookie_authentication():
    """The blueprint is exempt from Flask-WTF's global CSRF check because
    bearer-token requests carry no ambient credential. The session cookie *is*
    one, and this API accepts it - so a cookie-authenticated mutation has to
    carry a CSRF token (header X-CSRFToken) like any form post
    (docs/AUDIT-2026-11.md B-06). SameSite=Lax alone is the only thing that
    stood in the way before."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    if not current_app.config.get("WTF_CSRF_ENABLED", True):
        return None
    # resolving current_user loads the session user first and only then the
    # bearer token (which sets g.api_token)
    if current_user.is_authenticated and getattr(g, "api_token", None) is None:
        csrf.protect()
    return None


@bp.errorhandler(400)
@bp.errorhandler(403)
@bp.errorhandler(404)
def _json_http_error(e):
    """Catches abort()s raised inside reused helpers (e.g.
    _build_client_config_json's abort(404) for an unknown client, or
    db.get_or_404) so this blueprint never leaks Flask's default HTML error
    page to a JSON caller."""
    code = getattr(e, "code", 500) or 500
    name = getattr(e, "name", "Error") or "Error"
    description = getattr(e, "description", None) or name
    return api_error(code, name.lower().replace(" ", "_"), description)


def paginate(query, default_per_page=50, max_per_page=200):
    page = request.args.get("page", default=1, type=int) or 1
    per_page = request.args.get("per_page", default=default_per_page, type=int) or default_per_page
    per_page = max(1, min(per_page, max_per_page))
    result = query.paginate(page=page, per_page=per_page, error_out=False)
    return result.items, {
        "page": result.page,
        "per_page": result.per_page,
        "total": result.total,
        "pages": result.pages,
    }


# --- serializers -------------------------------------------------------

def _iso(value):
    return value.isoformat() if value else None


def _user_summary(user):
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "display_name": user.display_name,
        "auth_type": user.auth_type,
        "is_admin": user.is_admin,
        "chat_allowed": bool(user.chat_allowed),
        "training_mode_allowed": bool(user.training_mode_allowed),
        "training_active": training.active(user),
        "chat_artifact_quota_mb": user.chat_artifact_quota_mb,
        "chat_history_retention_days": user.chat_history_retention_days,
        "is_active": user.is_active,
        "mfa_enabled": mfa.is_enabled(user),
        "created_at": _iso(user.created_at),
        "config_template_id": user.config_template_id,
    }


def _user_detail(user):
    data = _user_summary(user)
    permission_rows = UserServerPermission.query.filter_by(user_id=user.id).all()
    data["permissions"] = {row.server_id: bool(row.is_allowed) for row in permission_rows}
    return data


def _server_summary(server):
    return {
        "id": server.id,
        "name": server.name,
        "tool_prefix": server.tool_prefix,
        "label": server.label,
        "description": server.description,
        "transport": server.transport,
        "request_timeout": server.request_timeout,
        "price_gpu_second": server.price_gpu_second,
        "category": server.category,
        "enabled": server.enabled,
        "allow_user_override": server.allow_user_override,
        "parent_id": server.parent_id,
        "is_instance": server.is_instance,
    }


def _server_detail(server, reveal_secrets=False):
    data = _server_summary(server)
    data.update(
        {
            "command": server.command,
            "args": server.args,
            "url": server.url,
            "auth_header_name": server.auth_header_name,
            "auth_env_key": server.auth_env_key,
            "env": server.env_config,
            "env_var_names": server.env_var_names,
            "has_secrets": secret_store.server_needs_secrets(server),
            "vaultwarden_item_name": server.vaultwarden_item_name,
            "install_method": server.install_method,
            "package_spec": server.package_spec,
            "expected_binary": server.expected_binary,
            "install_status": server.install_status,
            "installed_version": server.installed_version,
            "created_at": _iso(server.created_at),
            "updated_at": _iso(server.updated_at),
        }
    )
    if reveal_secrets:
        try:
            data["secrets"] = secret_store.load_server_secrets(server)
        except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
            data["secrets_error"] = secret_store.public_error(exc)
    return data


def _catalog_server_entry(server, user):
    selected = (
        UserServerSelection.query.filter_by(user_id=user.id, server_id=server.id).first()
        is not None
    )
    override = (
        UserServerOverride.query.filter_by(user_id=user.id, server_id=server.id).first()
        is not None
    )
    access_request = db.session.get(UserServerAccessRequest, (user.id, server.id))
    return {
        **_server_summary(server),
        "permitted": catalog._server_permission_allowed(user.id, server.id),
        "selected": selected,
        "has_user_override": override,
        "access_request_status": access_request.status if access_request else None,
    }


def _access_request_entry(access_request):
    return {
        "user_id": access_request.user_id,
        "username": access_request.user.username,
        "server_id": access_request.server_id,
        "server_name": access_request.server.name,
        "status": access_request.status,
        "requested_at": _iso(access_request.requested_at),
        "resolved_at": _iso(access_request.resolved_at),
        "resolved_by_id": access_request.resolved_by_id,
    }


def _token_summary(token):
    return {
        "id": token.id,
        "name": token.name,
        "prefix": token.prefix,
        "created_at": _iso(token.created_at),
        "last_used_at": _iso(token.last_used_at),
        "revoked_at": _iso(token.revoked_at),
        "expires_at": _iso(token.expires_at),
        "is_expired": token.is_expired,
        "scopes": token.scope_list if token.scope_list is not None else [API_TOKEN_SCOPE_ALL],
    }


def _parse_token_expiry(data):
    """Optional token expiry from a create payload: either `expires_in_days`
    (positive int) or `expires_at` (ISO 8601), never both. Returns
    (expires_at, error_response); both None when no expiry was requested."""
    expires_in_days = data.get("expires_in_days")
    expires_at_raw = data.get("expires_at")
    if expires_in_days is not None and expires_at_raw is not None:
        return None, api_error(
            400, "invalid_request", "pass either expires_in_days or expires_at, not both"
        )
    if expires_in_days is not None:
        if isinstance(expires_in_days, bool) or not isinstance(expires_in_days, int) or expires_in_days <= 0:
            return None, api_error(400, "invalid_request", "expires_in_days must be a positive integer")
        return datetime.now(timezone.utc) + timedelta(days=expires_in_days), None
    if expires_at_raw is not None:
        try:
            expires_at = datetime.fromisoformat(str(expires_at_raw).replace("Z", "+00:00"))
        except ValueError:
            return None, api_error(400, "invalid_request", "expires_at must be an ISO 8601 timestamp")
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= datetime.now(timezone.utc):
            return None, api_error(400, "invalid_request", "expires_at must be in the future")
        return expires_at, None
    return None, None


def _reaches_admin_api(scopes):
    """Whether a token created with `scopes` could call the admin API. There are
    two spellings of "unrestricted" - no scope list (None) and a list containing
    "*" - and the model treats both alike, so both are named here, in one place;
    otherwise any scope starting with "admin:"."""
    return scopes is None or API_TOKEN_SCOPE_ALL in scopes or any(scope.startswith("admin:") for scope in scopes)


def _parse_token_scopes(data):
    """Optional scope list from a create payload, validated against
    API_TOKEN_SCOPES. Returns (scopes, error_response); scopes is None for
    an unrestricted token (omitted, empty, or "*"), else a de-duplicated
    list of known scope names."""
    raw = data.get("scopes")
    if raw is None:
        return None, None
    if not isinstance(raw, list) or not all(isinstance(scope, str) for scope in raw):
        return None, api_error(400, "invalid_request", "scopes must be a list of strings")
    scopes = list(dict.fromkeys(scope.strip() for scope in raw if scope.strip()))
    if not scopes:
        return None, None
    if API_TOKEN_SCOPE_ALL in scopes:
        return [API_TOKEN_SCOPE_ALL], None
    unknown = [scope for scope in scopes if scope not in API_TOKEN_SCOPES]
    if unknown:
        return None, api_error(
            400,
            "invalid_request",
            f"unknown scopes: {', '.join(unknown)} (known: {', '.join(API_TOKEN_SCOPES)})",
        )
    return scopes, None


def _selection_entry(row, names):
    return {
        "server_id": row.server_id,
        "server_name": names.get(row.server_id),
        "selected_at": _iso(row.selected_at),
    }


def _override_response(server, target_user, reveal):
    """Shared by /me/overrides and /admin/users/{id}/overrides. Returns
    (data, None) on success, or (None, error_response) on a Vaultwarden
    failure — caller returns error_response directly in that case."""
    override_row = UserServerOverride.query.filter_by(user_id=target_user.id, server_id=server.id).first()
    data = {"server_id": server.id, "has_override": bool(override_row)}
    if override_row:
        try:
            non_secret, secret = secret_store.load_user_override(server, target_user)
        except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
            return None, api_error(502, "vaultwarden_unreachable", secret_store.public_error(exc))
        values = {**non_secret, **secret}
        # Which half a key lives in is sticky on a PUT, so a client that
        # cannot see the classification cannot reason about what it is
        # about to write back. Key names are already in env_keys.
        data["secret_keys"] = sorted(secret)
        if reveal:
            data["env"] = values
        else:
            data["env_keys"] = list(values.keys())
    return data, None


def _scalar_env_values(values):
    """An agent sends READ_ONLY: true or ABRAFLEXI_TIMEOUT: 300 as JSON - store
    them as the strings the server's environment gets. A null leaves the key
    out (the request replaces the whole override). Anything else is left for
    env_policy to reject."""
    result = {}
    for name, value in values.items():
        if value is None:
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        elif isinstance(value, (int, float)):
            value = str(value)
        result[name] = value
    return result


def _override_put_payload(server, target_user):
    """Validate a PUT body for the two override setters and work out which
    keys this write stores as secrets. Returns (values, secret_keys, None),
    or (None, None, error_response).

    An explicit `secret_keys` in the body wins: a full-replace PUT is
    otherwise the one path that cannot move a key the web editor marked
    sensitive back into plain storage. With no explicit list, keys already
    stored as secrets stay secret, so a client that echoes back a GET
    cannot silently demote a live credential to plaintext.

    May raise VaultwardenError - call it inside the caller's try."""
    data = request.get_json(silent=True) or {}
    values = data.get("env")
    if not isinstance(values, dict):
        return None, None, api_error(400, "invalid_request", "env must be an object of key/value pairs")
    values = _scalar_env_values(values)
    problems = env_policy.validate_override(server, values)
    if problems:
        return None, None, api_error(400, "invalid_env", " ".join(problems))

    explicit = data.get("secret_keys")
    if explicit is None:
        _non_secret, existing_secret = secret_store.load_user_override(server, target_user)
        return values, set(existing_secret), None
    if not isinstance(explicit, list) or not all(isinstance(key, str) for key in explicit):
        return None, None, api_error(400, "invalid_request", "secret_keys must be an array of key names")
    return values, set(explicit), None


def _template_summary(template):
    return {
        "id": template.id,
        "name": template.name,
        "label": template.label,
        "description": template.description,
        "created_at": _iso(template.created_at),
        "updated_at": _iso(template.updated_at),
    }


def _template_detail(template):
    data = _template_summary(template)
    data["servers"] = [
        {"server_id": e.server_id, "is_allowed": e.is_allowed, "is_selected": e.is_selected}
        for e in template.entries
    ]
    return data


def _audit_entry_summary(entry):
    return {
        "id": entry.id,
        "timestamp": _iso(entry.timestamp),
        "user_id": entry.user_id,
        "server_id": entry.server_id,
        "server_name": entry.server_name,
        "action": entry.action,
        "result": entry.result,
        "error_code": entry.error_code,
        "error_message": entry.error_message,
        "source_ip": entry.source_ip,
        "hostname": entry.hostname,
        "duration_ms": entry.duration_ms,
        "request_id": entry.request_id,
    }


def _server_update_data(server, data):
    """Merge a partial JSON body over the server's current field values, so
    PUT behaves as a partial update rather than requiring every field."""
    return {
        "label": data.get("label", server.label),
        "description": data.get("description", server.description),
        "transport": data.get("transport", server.transport),
        "category": data.get("category", server.category),
        "enabled": data.get("enabled", server.enabled),
        "allow_user_override": data.get("allow_user_override", server.allow_user_override),
        "command": data.get("command", server.command),
        "args": data.get("args", server.args),
        "url": data.get("url", server.url),
        "auth_header_name": data.get("auth_header_name", server.auth_header_name),
        "auth_env_key": data.get("auth_env_key", server.auth_env_key),
        "request_timeout": data.get("request_timeout", server.request_timeout),
        "price_gpu_second": data.get("price_gpu_second", server.price_gpu_second),
    }


# --- profile -------------------------------------------------------------

@bp.route("/me", methods=["GET"])
@api_login_required
@api_scope_required("profile:read")
def me():
    return api_ok(_user_summary(current_user))


# --- self-service API tokens ----------------------------------------------

@bp.route("/tokens", methods=["GET"])
@api_login_required
@api_scope_required("tokens:manage")
def tokens_list():
    tokens = ApiToken.query.filter_by(user_id=current_user.id).order_by(ApiToken.created_at.desc()).all()
    return api_ok([_token_summary(t) for t in tokens])


@bp.route("/tokens", methods=["POST"])
@api_login_required
@api_scope_required("tokens:manage")
@limiter.limit("5 per minute")
def tokens_create():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return api_error(400, "invalid_request", "name is required")

    expires_at, error = _parse_token_expiry(data)
    if error:
        return error
    # No expiry asked for -> the configured default (a token is as good as a
    # password). Remembered, because a default - unlike an explicit request -
    # is silently capped by the creating token's own expiry below.
    default_days = int(current_app.config.get("API_TOKEN_DEFAULT_EXPIRY_DAYS", 90))
    defaulted = expires_at is None and default_days > 0 and "expires_at" not in data and "expires_in_days" not in data
    if defaulted:
        expires_at = datetime.now(timezone.utc) + timedelta(days=default_days)
    scopes, error = _parse_token_scopes(data)
    if error:
        return error

    # An administrator who has still to enrol a second factor has proved the
    # password and nothing else. A token minted in that state would reach the
    # admin API without ever meeting MFA - and would outlive the enrolment that
    # is supposed to close that gap. So such a session may mint only tokens that
    # cannot reach the admin API (no unrestricted token, no admin:* scope).
    if getattr(g, "api_token", None) is None and _reaches_admin_api(scopes):
        # ... and one that has not freshly authenticated may not either: a token is
        # exempt from the fresh-login check, so minting one would be a way round it
        # (mcprack/reauth.py, CHECKED_IN_THE_VIEW).
        from . import reauth

        if reauth.needed():
            return reauth.api_refusal()

    if getattr(g, "api_token", None) is None:
        from .auth import mfa_enrollment_required

        if mfa_enrollment_required() and _reaches_admin_api(scopes):
            return api_error(
                403,
                "mfa_required",
                "Set up two-factor authentication (/account/mfa) before creating a token that can use the admin API",
            )

    # A scoped bearer token can only mint tokens no more powerful than
    # itself: no broader scopes, and no lifetime past its own expiry.
    # Without this, a config:read-only token could mint an unrestricted
    # one and the scope restriction would be decorative.
    creator = getattr(g, "api_token", None)
    if creator is not None and creator.scope_list is not None:
        if scopes is None:
            return api_error(
                403, "insufficient_scope", "A scoped token cannot create an unrestricted token"
            )
        not_held = [scope for scope in scopes if scope not in creator.scope_list]
        if not_held:
            return api_error(
                403,
                "insufficient_scope",
                f"Cannot grant scopes this token does not have: {', '.join(not_held)}",
            )
        creator_expires_at = creator.expires_at_utc
        if defaulted and creator_expires_at is not None and expires_at > creator_expires_at:
            expires_at = creator_expires_at  # the default never outlives the creator
        if creator_expires_at is not None and (expires_at is None or expires_at > creator_expires_at):
            return api_error(
                403, "insufficient_scope", "Cannot create a token that outlives this token"
            )

    raw, token = ApiToken.generate(name, current_user.id, expires_at=expires_at, scopes=scopes)
    db.session.add(token)
    db.session.commit()
    audit.log_audit_event(
        "credential_access", "success", user=current_user, error_message=f"API token '{name}' created"
    )

    body = _token_summary(token)
    body["token"] = raw
    return api_ok(body, status=201)


@bp.route("/tokens/<int:token_id>", methods=["DELETE"])
@api_login_required
@api_scope_required("tokens:manage")
def tokens_delete(token_id):
    token = ApiToken.query.filter_by(id=token_id, user_id=current_user.id).first()
    if token is None:
        return api_error(404, "not_found", "Token not found")

    token.revoked_at = datetime.now(timezone.utc)
    db.session.commit()
    audit.log_audit_event(
        "credential_access", "success", user=current_user, error_message=f"API token '{token.name}' revoked"
    )
    return "", 204


# --- servers (user-facing) -------------------------------------------------

@bp.route("/servers", methods=["GET"])
@api_login_required
@api_scope_required("servers:read")
def servers_list():
    allowed_ids = catalog._allowed_enabled_server_ids(current_user.id)
    servers = (
        McpServer.query.filter(McpServer.id.in_(allowed_ids))
        .order_by(McpServer.category, McpServer.name)
        .all()
        if allowed_ids
        else []
    )
    return api_ok([_server_summary(s) for s in servers])


@bp.route("/me/catalog", methods=["GET"])
@api_login_required
@api_scope_required("servers:read")
def me_catalog():
    """The server registry exactly as a logged-in user sees it in the web UI:
    permitted, denied and disabled entries remain visible with explicit state."""
    servers = catalog.visible_servers_query(current_user.id).order_by(McpServer.category, McpServer.name).all()
    return api_ok([_catalog_server_entry(server, current_user) for server in servers])


@bp.route("/servers/<int:server_id>/configuration-schema", methods=["GET"])
@api_login_required
@api_scope_required("servers:read")
def server_configuration_schema(server_id):
    server = db.get_or_404(McpServer, server_id)
    if server.id not in catalog._allowed_enabled_server_ids(current_user.id):
        abort(403)
    if not server.allow_user_override:
        abort(403)
    properties = catalog.get_server_known_keys(server)
    data = {
        "server_id": server.id,
        "server_name": server.name,
        "label": server.label,
        "description": server.description or env_detection.manifest_description(server),
        "properties": properties,
    }
    data.update(_configuration_status(server, current_user, properties))
    return api_ok(data)


def _configuration_status(server, user, properties):
    """Which keys `user` has set and which required ones still have no value
    anywhere (user override, administrator value or a default) - key names
    only, never values. With the secret store unreachable the status is
    unknown (None) rather than an error: the schema itself is still useful."""
    try:
        non_secret, secret = secret_store.load_user_override(server, user)
    except (vaultwarden.VaultwardenError, secret_store.SecretStoreError):
        return {"configured": None, "missing_required": None, "ready": None}
    configured = sorted(key for key, value in {**non_secret, **secret}.items() if value not in (None, ""))
    admin_values = {key for key, value in (server.env_config or {}).items() if value not in (None, "")}
    admin_values.update(server.env_var_names or [])
    missing = [
        item["key"]
        for item in properties
        if item.get("required")
        and item["key"] not in configured
        and item["key"] not in admin_values
        and not item.get("default")
    ]
    return {"configured": configured, "missing_required": missing, "ready": not missing}


@bp.route("/me/access-requests", methods=["GET"])
@api_login_required
@api_scope_required("servers:read")
def me_access_requests_list():
    requests = (
        UserServerAccessRequest.query.filter_by(user_id=current_user.id)
        .order_by(UserServerAccessRequest.requested_at.desc())
        .all()
    )
    return api_ok([_access_request_entry(item) for item in requests])


@bp.route("/me/access-requests/<int:server_id>", methods=["POST"])
@api_login_required
@api_scope_required("selections:manage")
def me_access_request(server_id):
    server = db.get_or_404(McpServer, server_id)
    if server.is_instance:
        abort(404)
    if not server.enabled:
        return api_error(409, "server_disabled", "The server is disabled")
    if catalog._server_permission_allowed(current_user.id, server.id):
        return api_error(409, "already_permitted", "You already have access to this server")

    access_request = db.session.get(UserServerAccessRequest, (current_user.id, server.id))
    if access_request is None:
        access_request = UserServerAccessRequest(
            user_id=current_user.id, server_id=server.id
        )
        db.session.add(access_request)
    elif access_request.status != "pending":
        access_request.status = "pending"
        access_request.requested_at = datetime.now(timezone.utc)
        access_request.resolved_at = None
        access_request.resolved_by_id = None
    db.session.commit()
    audit.log_audit_event(
        "admin_change",
        "success",
        user=current_user,
        server=server,
        error_message="server access requested via API",
    )
    return api_ok(_access_request_entry(access_request), status=201)


# --- servers (admin CRUD) --------------------------------------------------

@bp.route("/admin/servers", methods=["GET", "POST"])
@api_admin_required
def admin_servers():
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()
        if not name:
            return api_error(400, "invalid_request", "name is required")
        if McpServer.query.filter_by(name=name).first():
            return api_error(409, "conflict", f"server '{name}' already exists")

        server = McpServer(name=name)
        try:
            transport = data["transport"]
        except KeyError as exc:
            return api_error(400, "invalid_request", f"missing required field: {exc}")

        errors, warnings = admin.validate_server_endpoint(
            transport, data.get("command"), data.get("url")
        )
        if errors:
            return api_error(400, "invalid_request", "; ".join(errors))

        try:
            admin._apply_server_fields(server, data)
        except KeyError as exc:
            return api_error(400, "invalid_request", f"missing required field: {exc}")
        except ValueError as exc:
            return api_error(400, "invalid_request", str(exc))

        db.session.add(server)
        admin.grant_new_server(server)
        db.session.commit()
        secrets_error = admin._apply_server_secrets(server, data.get("env", {}), data.get("secrets", {}))
        db.session.commit()
        admin._invalidate_health_cache()
        audit.log_audit_event(
            "admin_change", "success", user=current_user, server=server,
            error_message=server_changes.describe(None, server_changes.snapshot(server)) + " (via API)",
        )

        response = _server_detail(server)
        if secrets_error:
            response["secrets_error"] = secrets_error
        if warnings:
            response["warnings"] = warnings
        return api_ok(response, status=201)

    include_health = request.args.get("include_health") == "1"
    items, pagination = paginate(McpServer.query.order_by(McpServer.name))
    health_by_id = admin._compute_server_health(items) if include_health else {}
    servers = []
    for server in items:
        entry = _server_detail(server)
        if include_health:
            entry["health"] = health_by_id.get(server.id)
        servers.append(entry)
    return api_ok(servers, pagination=pagination)


@bp.route("/admin/servers/<int:server_id>", methods=["GET"])
@api_admin_required
def admin_server_detail(server_id):
    server = db.get_or_404(McpServer, server_id)
    reveal = request.args.get("reveal_secrets") == "1"
    if reveal:
        # Reading every credential of a server back in clear text is the one
        # administrator action that must always leave a trace (B-10): who, which
        # server, when - never the values.
        audit.log_audit_event(
            "credential_access", "success", user=current_user, server=server,
            error_message="server secrets read by an administrator (reveal_secrets=1)",
        )
    return api_ok(_server_detail(server, reveal_secrets=reveal))


@bp.route("/admin/servers/<int:server_id>", methods=["PUT"])
@api_admin_required
def admin_server_update(server_id):
    server = db.get_or_404(McpServer, server_id)
    if server.is_instance:
        return api_error(
            409, "inherited", f"A private instance inherits its configuration; update server {server.parent_id}"
        )
    data = request.get_json(silent=True) or {}

    update = _server_update_data(server, data)
    try:
        update["request_timeout"] = admin.parse_request_timeout(update["request_timeout"])
        update["price_gpu_second"] = admin.parse_price_gpu_second(update["price_gpu_second"])
    except ValueError as exc:
        return api_error(400, "invalid_request", str(exc))
    errors, warnings = admin.validate_server_endpoint(
        update["transport"], update.get("command"), update.get("url")
    )
    if errors:
        return api_error(400, "invalid_request", "; ".join(errors))
    new_prefix = data.get("tool_prefix", server.tool_prefix)
    if new_prefix != server.tool_prefix:
        from . import tool_prefix as tool_prefix_rules

        problem = tool_prefix_rules.error(new_prefix)
        if problem:
            return api_error(400, "invalid_request", problem)
        if McpServer.query.filter(McpServer.tool_prefix == new_prefix, McpServer.id != server.id).first():
            return api_error(409, "conflict", f"tool_prefix '{new_prefix}' is used by another server")
        warnings = list(warnings) + [
            f"tool_prefix {server.tool_prefix} -> {new_prefix} renames every tool of this server in the "
            "aggregate; clients that stored the old names (permissions, workflows) must be updated"
        ]

    before = server_changes.snapshot(server)
    server.tool_prefix = new_prefix
    try:
        admin._apply_server_fields(server, update)
    except ValueError as exc:
        return api_error(400, "invalid_request", str(exc))
    secrets_error = None
    if "env" in data or "secrets" in data:
        secrets_error = admin._apply_server_secrets(
            server, data.get("env", server.env_config), data.get("secrets", {})
        )

    db.session.commit()
    admin._invalidate_health_cache()
    audit.log_audit_event(
        "admin_change", "success", user=current_user, server=server,
        error_message=server_changes.describe(before, server_changes.snapshot(server)) + " (via API)",
    )

    response = _server_detail(server)
    if secrets_error:
        response["secrets_error"] = secrets_error
    if warnings:
        response["warnings"] = warnings
    return api_ok(response)


@bp.route("/admin/servers/<int:server_id>", methods=["DELETE"])
@api_admin_required
def admin_server_delete(server_id):
    server = db.get_or_404(McpServer, server_id)
    name = server.name
    # Stop still-running per-user proxies *before* the row goes away, so
    # their proxy_stop audit entries keep a valid server_id.
    admin.user_proxy.stop_server_proxies(server.id)
    server_instances.teardown_for_deletion(server)
    db.session.delete(server)
    db.session.commit()
    admin._invalidate_health_cache()
    audit.log_audit_event(
        "admin_change", "success", user=current_user, server_name=name, error_message="server deleted via API"
    )
    return "", 204


@bp.route("/admin/access-requests", methods=["GET"])
@api_admin_required
def admin_access_requests_list():
    status = request.args.get("status", "pending")
    if status not in ("pending", "approved", "denied", "all"):
        return api_error(400, "invalid_request", "status must be pending, approved, denied, or all")
    query = UserServerAccessRequest.query
    if status != "all":
        query = query.filter_by(status=status)
    items, pagination = paginate(query.order_by(UserServerAccessRequest.requested_at.desc()))
    return api_ok([_access_request_entry(item) for item in items], pagination=pagination)


@bp.route(
    "/admin/access-requests/<int:user_id>/<int:server_id>/<decision>",
    methods=["POST"],
)
@api_admin_required
def admin_access_request_resolve(user_id, server_id, decision):
    access_request = db.session.get(UserServerAccessRequest, (user_id, server_id))
    if access_request is None:
        return api_error(404, "not_found", "Access request not found")
    try:
        admin.resolve_access_request(access_request, decision, current_user)
    except ValueError as exc:
        return api_error(409, "invalid_decision", str(exc))

    db.session.commit()
    audit.log_audit_event(
        "admin_change",
        "success",
        user=current_user,
        server=access_request.server,
        error_message=(
            f"{decision} server access request for user "
            f"'{access_request.user.username}' via API"
        ),
    )
    return api_ok(_access_request_entry(access_request))


# --- current user's selections ---------------------------------------------

@bp.route("/me/selections", methods=["GET"])
@api_login_required
@api_scope_required("selections:manage")
def me_selections_list():
    rows = UserServerSelection.query.filter_by(user_id=current_user.id).all()
    server_ids = [row.server_id for row in rows]
    names = {s.id: s.name for s in McpServer.query.filter(McpServer.id.in_(server_ids)).all()} if server_ids else {}
    return api_ok([_selection_entry(row, names) for row in rows])


@bp.route("/me/selections", methods=["PUT"])
@api_login_required
@api_scope_required("selections:manage")
def me_selections_set():
    data = request.get_json(silent=True) or {}
    try:
        submitted_ids = {int(sid) for sid in data.get("server_ids", [])}
    except (TypeError, ValueError):
        return api_error(400, "invalid_request", "server_ids must be a list of integers")

    final_ids = catalog.set_user_selection(current_user.id, submitted_ids)
    db.session.commit()
    return api_ok({"server_ids": sorted(final_ids)})


@bp.route("/me/selections/<int:server_id>", methods=["POST", "DELETE"])
@api_login_required
@api_scope_required("selections:manage")
def me_selection_change(server_id):
    server = db.get_or_404(McpServer, server_id)
    allowed_ids = catalog._allowed_enabled_server_ids(current_user.id)
    if server_id not in allowed_ids:
        return api_error(403, "forbidden", "This server is not permitted or enabled")

    selection = UserServerSelection.query.filter_by(
        user_id=current_user.id, server_id=server_id
    ).first()
    if request.method == "POST":
        if selection is None:
            db.session.add(
                UserServerSelection(user_id=current_user.id, server_id=server_id)
            )
        selected = True
    else:
        if selection is not None:
            db.session.delete(selection)
        selected = False
    db.session.commit()
    return api_ok({"server_id": server_id, "selected": selected})


# --- current user's private instances and icons ------------------------------

def _instance_entry(instance, owner=False):
    entry = {
        **_server_summary(instance),
        "parent_name": instance.parent.name,
        "selected": UserServerSelection.query.filter_by(
            user_id=instance.owner_user_id, server_id=instance.id
        ).first()
        is not None,
    }
    if owner:
        entry["owner_user_id"] = instance.owner_user_id
        entry["owner"] = instance.owner.username
    return entry


def _own_instance(instance_id):
    instance = db.session.get(McpServer, instance_id)
    if instance is None or not instance.is_instance or instance.owner_user_id != current_user.id:
        abort(404)
    return instance


@bp.route("/me/instances", methods=["GET"])
@api_login_required
@api_scope_required("servers:read")
def me_instances():
    parent_id = request.args.get("parent_id", type=int)
    return api_ok(
        [
            _instance_entry(instance)
            for instance in server_instances.owned(current_user)
            if parent_id is None or instance.parent_id == parent_id
        ]
    )


@bp.route("/me/servers/<int:server_id>/instances", methods=["POST"])
@api_login_required
@api_scope_required("selections:manage")
def me_instance_create(server_id):
    parent = db.get_or_404(McpServer, server_id)
    data = request.get_json(silent=True) or {}
    short_name, label = data.get("short_name"), data.get("label")
    subscribe = data.get("subscribe", True)
    if not isinstance(short_name, str) or not isinstance(label, (str, type(None))) or not isinstance(subscribe, bool):
        return api_error(400, "invalid_request", "short_name and label must be strings, subscribe a boolean")
    try:
        instance = server_instances.create(parent, current_user, short_name, label, subscribe=subscribe)
    except server_instances.InstanceError as exc:
        return api_error(exc.status, "instance_error", str(exc))
    db.session.commit()
    audit.log_audit_event(
        "admin_change", "success", user=current_user, server=instance, error_message="private instance created via API"
    )
    return api_ok(_instance_entry(instance), status=201)


@bp.route("/me/instances/<int:instance_id>", methods=["PATCH", "DELETE"])
@api_login_required
@api_scope_required("selections:manage")
def me_instance(instance_id):
    instance = _own_instance(instance_id)
    if request.method == "DELETE":
        name = instance.name
        server_instances.delete(instance)
        audit.log_audit_event(
            "admin_change", "success", user=current_user, server_name=name,
            error_message="private instance deleted via API",
        )
        return "", 204
    data = request.get_json(silent=True) or {}
    label = data.get("label")
    if not isinstance(label, str):
        return api_error(400, "invalid_request", "label must be a string")
    try:
        server_instances.rename(instance, label)
    except server_instances.InstanceError as exc:
        return api_error(exc.status, "instance_error", str(exc))
    db.session.commit()
    return api_ok(_instance_entry(instance))


@bp.route("/me/servers/<int:server_id>/icon", methods=["PUT", "DELETE"])
@api_login_required
@api_scope_required("selections:manage")
def me_server_icon(server_id):
    """The caller's own icon for a server they may use."""
    server = db.get_or_404(McpServer, server_id)
    if not catalog._server_permission_allowed(current_user.id, server.id):
        return api_error(403, "forbidden", "This server is not permitted")
    if request.method == "DELETE":
        user_icons.reset(current_user, server)
        db.session.commit()
        return "", 204
    encoded = (request.get_json(silent=True) or {}).get("data_base64")
    if not isinstance(encoded, str):
        return api_error(400, "invalid_request", "data_base64 must be a string")
    if len(encoded) > user_icons.MAX_BYTES * 2:
        return api_error(400, "invalid_request", f"The icon is larger than {user_icons.MAX_BYTES // 1024} KB")
    try:
        row = user_icons.save(current_user, server, base64.b64decode("".join(encoded.split()), validate=True))
    except user_icons.IconError as exc:
        return api_error(400, "invalid_request", str(exc))
    except (binascii.Error, ValueError):
        return api_error(400, "invalid_request", "data_base64 is not valid base64")
    db.session.commit()
    return api_ok({"server_id": server.id, "mimetype": row.mimetype, "size": len(row.data)})


@bp.route("/me/servers/<int:server_id>/request-timeout", methods=["GET", "PUT", "DELETE"])
@api_login_required
@api_scope_required("selections:manage")
def me_server_request_timeout(server_id):
    """How long the caller's requests to one server wait."""
    server = catalog._visible_or_404(db.session.get(McpServer, server_id))
    if not catalog._server_permission_allowed(current_user.id, server.id):
        return api_error(403, "forbidden", "This server is not permitted")
    if request.method in ("PUT", "DELETE"):
        value = None
        if request.method == "PUT":
            data = request.get_json(silent=True)
            try:
                value = catalog.parse_user_request_timeout(
                    data.get("request_timeout") if isinstance(data, dict) else None
                )
            except ValueError as exc:
                return api_error(400, "invalid_request", str(exc))
        catalog.set_user_request_timeout(current_user, server, value)
        db.session.commit()
    return api_ok(catalog.request_timeout_info(server, current_user))


@bp.route("/admin/instances", methods=["GET"])
@api_admin_required
def admin_instances():
    query = McpServer.query.filter(McpServer.parent_id.isnot(None))
    user_id = request.args.get("user_id", type=int)
    if user_id is not None:
        query = query.filter(McpServer.owner_user_id == user_id)
    return api_ok([_instance_entry(i, owner=True) for i in query.order_by(McpServer.name).all()])


@bp.route("/admin/instances/<int:instance_id>", methods=["DELETE"])
@api_admin_required
def admin_instance_delete(instance_id):
    instance = db.session.get(McpServer, instance_id)
    if instance is None or not instance.is_instance:
        abort(404)
    name = instance.name
    server_instances.delete(instance)
    admin._invalidate_health_cache()
    audit.log_audit_event(
        "admin_change", "success", user=current_user, server_name=name,
        error_message="private instance deleted by an administrator via API",
    )
    return "", 204


# --- admin: a user's selections ----------------------------------------------

@bp.route("/admin/users/<int:user_id>/selections", methods=["GET"])
@api_admin_required
def admin_user_selections_list(user_id):
    user = db.get_or_404(User, user_id)
    rows = UserServerSelection.query.filter_by(user_id=user.id).all()
    server_ids = [row.server_id for row in rows]
    names = {s.id: s.name for s in McpServer.query.filter(McpServer.id.in_(server_ids)).all()} if server_ids else {}
    return api_ok([_selection_entry(row, names) for row in rows])


@bp.route("/admin/users/<int:user_id>/selections", methods=["PUT"])
@api_admin_required
def admin_user_selections_set(user_id):
    user = db.get_or_404(User, user_id)
    data = request.get_json(silent=True) or {}
    try:
        submitted_ids = {int(sid) for sid in data.get("server_ids", [])}
    except (TypeError, ValueError):
        return api_error(400, "invalid_request", "server_ids must be a list of integers")

    final_ids = catalog.set_user_selection(user.id, submitted_ids)
    db.session.commit()
    audit.log_audit_event(
        "admin_change",
        "success",
        user=current_user,
        error_message=f"selection for '{user.username}' updated via API",
    )
    return api_ok({"server_ids": sorted(final_ids)})


# --- current user's per-server overrides ------------------------------------

def _override_target_server(server_id):
    """The server behind a /me/overrides call, or abort. Enforces both the
    caller's ACL and the server's allow_user_override flag - unlike the
    admin routes, which deliberately honour neither."""
    server = db.get_or_404(McpServer, server_id)
    if server.id not in catalog._allowed_enabled_server_ids(current_user.id):
        abort(403)
    if not server.allow_user_override:
        abort(403)
    return server


@bp.route("/me/overrides/<int:server_id>", methods=["GET"])
@api_login_required
@api_scope_required("overrides:manage")
def me_override_get(server_id):
    """The caller's override for one server. Key names only unless
    ?reveal=1 asks for the values, so a client listing what is configured
    need not pull the credentials through."""
    server = _override_target_server(server_id)
    reveal = request.args.get("reveal") == "1"
    data, error = _override_response(server, current_user, reveal)
    if error:
        return error
    return api_ok(data)


@bp.route("/me/overrides/<int:server_id>", methods=["PUT"])
@api_login_required
@api_scope_required("overrides:manage")
def me_override_set(server_id):
    """Replace the caller's whole override for one server. Full replace,
    not merge - a key left out is removed. See _override_put_payload() for
    how this decides which of the submitted keys are stored as secrets."""
    server = _override_target_server(server_id)
    try:
        values, secret_keys, error = _override_put_payload(server, current_user)
        if error:
            return error
        non_secret, secret = secret_store.split_override_values(server, values, secret_keys=secret_keys)
        secret_store.save_user_override(server, current_user, non_secret, secret)
    except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
        return api_error(502, "vaultwarden_unreachable", secret_store.public_error(exc))

    db.session.commit()
    return api_ok({"server_id": server.id, "env_keys": list(values.keys())})


@bp.route("/me/overrides/<int:server_id>", methods=["DELETE"])
@api_login_required
@api_scope_required("overrides:manage")
def me_override_delete(server_id):
    """Drop the caller's override for one server, putting them back on the
    admin's defaults for every key."""
    server = _override_target_server(server_id)
    try:
        secret_store.delete_user_override(server, current_user)
    except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
        return api_error(502, "vaultwarden_unreachable", secret_store.public_error(exc))

    db.session.commit()
    return "", 204


# --- admin: a user's per-server overrides ------------------------------------

@bp.route("/admin/users/<int:user_id>/overrides/<int:server_id>", methods=["GET"])
@api_admin_required
def admin_user_override_get(user_id, server_id):
    target_user = db.get_or_404(User, user_id)
    server = db.get_or_404(McpServer, server_id)
    reveal = request.args.get("reveal") == "1"
    data, error = _override_response(server, target_user, reveal)
    if error:
        return error
    if reveal and data.get("has_override"):
        audit.log_audit_event(
            "credential_access", "success", user=current_user, server=server,
            error_message=f"override values of user #{target_user.id} read by an administrator (reveal=1)",
        )
    return api_ok(data)


@bp.route("/admin/users/<int:user_id>/overrides/<int:server_id>", methods=["PUT"])
@api_admin_required
def admin_user_override_set(user_id, server_id):
    """Unlike /me/overrides, this never checks allow_user_override or the
    user's server ACL — an admin preparing a non-technical user's config
    from scratch must be able to set individual values regardless of
    whether that user could ever do it themselves (matches admin.py's HTML
    user_override route)."""
    target_user = db.get_or_404(User, user_id)
    server = db.get_or_404(McpServer, server_id)
    try:
        values, secret_keys, error = _override_put_payload(server, target_user)
        if error:
            return error
        non_secret, secret = secret_store.split_override_values(server, values, secret_keys=secret_keys)
        secret_store.save_user_override(server, target_user, non_secret, secret)
    except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
        return api_error(502, "vaultwarden_unreachable", secret_store.public_error(exc))

    db.session.commit()
    audit.log_audit_event(
        "admin_change",
        "success",
        user=current_user,
        server=server,
        error_message=f"set individual credentials for '{target_user.username}' via API",
    )
    return api_ok({"server_id": server.id, "env_keys": list(values.keys())})


@bp.route("/admin/users/<int:user_id>/overrides/<int:server_id>", methods=["DELETE"])
@api_admin_required
def admin_user_override_delete(user_id, server_id):
    """Revert one user's override for one server to the admin defaults.
    Audited, because an admin is changing somebody else's credentials."""
    target_user = db.get_or_404(User, user_id)
    server = db.get_or_404(McpServer, server_id)
    try:
        secret_store.delete_user_override(server, target_user)
    except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
        return api_error(502, "vaultwarden_unreachable", secret_store.public_error(exc))

    db.session.commit()
    audit.log_audit_event(
        "admin_change",
        "success",
        user=current_user,
        server=server,
        error_message=f"reverted '{target_user.username}' override to default via API",
    )
    return "", 204


# --- current user's Agent Skills ---------------------------------------------

def _include_scripts() -> bool:
    return request.args.get("scripts") == "1"


@bp.route("/me/skills", methods=["GET"])
@api_login_required
@api_scope_required("config:read")
def me_skills():
    """The skills the user's clients should have: selected and enabled."""
    result = []
    for skill in skills_catalog.user_skills(current_user.id):
        bundle = chat_skills.read_skill_bundle(skills_catalog.skills_dir(), skill["id"], _include_scripts())
        if bundle is None:
            current_app.logger.warning("Skill %s cannot be distributed (over the bundle limits?)", skill["id"])
            continue
        result.append({key: bundle[key] for key in ("id", "name", "description", "digest", "has_scripts")})
    return api_ok(result)


@bp.route("/me/skills/<skill_id>", methods=["GET"])
@api_login_required
@api_scope_required("config:read")
def me_skill(skill_id):
    """All files of one selected skill; scripts only with ?scripts=1."""
    bundle = None
    if skill_id in {skill["id"] for skill in skills_catalog.user_skills(current_user.id)}:
        bundle = chat_skills.read_skill_bundle(skills_catalog.skills_dir(), skill_id, _include_scripts())
    if bundle is None:
        return api_error(404, "not_found", "No such skill in your selection")
    audit.log_audit_event(
        "skills_download",
        "success",
        user=current_user,
        error_message=f"skill '{skill_id}'" + (" with scripts" if _include_scripts() else ""),
    )
    return api_ok(bundle)


def _skill_entries():
    selected = skills_catalog.selected_slugs(current_user.id)
    return [{**skill, "selected": skill["id"] in selected} for skill in skills_catalog.available_skills()]


@bp.route("/me/skill-selections", methods=["GET"])
@api_login_required
@api_scope_required("selections:manage")
def me_skill_selections_list():
    """Every skill the user may choose, with whether it is selected."""
    return api_ok(_skill_entries())


@bp.route("/me/skill-selections", methods=["PUT"])
@api_login_required
@api_scope_required("selections:manage")
def me_skill_selections_set():
    data = request.get_json(silent=True)
    submitted = data.get("skill_ids") if isinstance(data, dict) else None
    if not isinstance(submitted, list) or not all(isinstance(item, str) for item in submitted):
        return api_error(400, "invalid_request", "skill_ids must be a list of skill IDs")
    final = skills_catalog.set_user_skill_selection(current_user.id, submitted)
    db.session.commit()
    return api_ok({"skill_ids": sorted(final)})


@bp.route("/me/skill-selections/<skill_id>", methods=["POST", "DELETE"])
@api_login_required
@api_scope_required("selections:manage")
def me_skill_selection_change(skill_id):
    if skill_id not in {skill["id"] for skill in skills_catalog.available_skills()}:
        return api_error(403, "forbidden", "This skill is not installed or enabled")
    selected = {e["id"] for e in _skill_entries() if e["selected"]}
    if request.method == "POST":
        selected.add(skill_id)
    else:
        selected.discard(skill_id)
    skills_catalog.set_user_skill_selection(current_user.id, selected)
    db.session.commit()
    return api_ok({"skill_id": skill_id, "selected": request.method == "POST"})


def _client_config_payload(client, filename, config_json):
    """`config` is always JSON; `text` is added where the client's file is not."""
    payload = {"filename": filename, "config": json.loads(config_json)}
    text, mimetype = catalog.client_config_text(client, config_json)
    if mimetype != "application/json":
        payload["text"] = text
    return payload


# --- current user's client config -------------------------------------------

@bp.route("/me/config/<client>", methods=["GET"])
@api_login_required
@api_scope_required("config:read")
def me_config(client):
    config_json, filename, error_message = catalog._build_client_config_json(
        client, user=current_user, auth=request.args.get("auth"), mode=request.args.get("mode"),
        preset=request.args.get("preset"),
    )
    if config_json is None:
        audit.log_audit_event(
            "config_download",
            "error",
            user=current_user,
            error_message=f"no config produced for client '{client}' (API)",
        )
        return api_error(404, "no_config", error_message)

    audit.log_audit_event("config_download", "success", user=current_user)
    payload = _client_config_payload(client, filename, config_json)
    group = catalog._resolve_preset(current_user, request.args.get("preset"))
    if group is not None:
        # Tells mcprack-sync-* that the answer covers this group only.
        payload["group"] = group.id
    return api_ok(payload)


@bp.route("/me/agent", methods=["GET"])
@api_login_required
@api_scope_required("config:read")
def me_agent():
    """The agent setup this mcprack recommends: which client format to use and
    which LLM it should talk to (RECOMMENDED_AGENT / RECOMMENDED_LLM_*, or the
    LLM gateway with the models this user may use and their prices).
    `llm` is null when no LLM is advertised. `relay` tells a client whether the
    token it asks with may also be used on the MCP relay: `auth` is "bearer"
    when the relay URLs carry no credential (OAuth enabled), `token_ok` is null
    for a browser session."""
    from .config_formats import recommended_llm

    cfg = current_app.config
    client = cfg.get("RECOMMENDED_AGENT") or "cline"
    return api_ok(
        {
            "recommended_client": client,
            "config_path": f"/api/v1/me/config/{client}",
            "skills_path": "/api/v1/me/skills",
            "llm": recommended_llm(cfg, user=current_user),
            "relay": _relay_access(cfg),
        }
    )


def _relay_access(cfg):
    token = getattr(g, "api_token", None)
    return {
        "auth": "bearer" if cfg.get("OAUTH_ENABLED") else "url",
        "token_ok": None if token is None else token.allows_any(("proxy:access",)),
    }


# --- LLM gateway: personal key, models, usage --------------------------------

@bp.route("/me/llm-key", methods=["POST"])
@api_login_required
@api_scope_required("llm:access", "tokens:manage")
@limiter.limit("10 per minute")
def me_llm_key():
    """Mint a personal key for the LLM gateway (scope llm:access only) for
    one client installation (`client`, `host`); a previous key of the same
    name is revoked. The raw key is returned once."""
    from . import llm_gateway

    if not llm_gateway.enabled():
        return api_error(404, "llm_gateway_disabled", "This mcprack has no LLM gateway")
    data = request.get_json(silent=True) or {}
    raw, token = llm_gateway.mint_llm_key(
        current_user, data.get("client"), data.get("host"), creator=getattr(g, "api_token", None)
    )
    body = _token_summary(token)
    body["token"] = raw
    body["base_url"] = llm_gateway.public_base_url()
    return api_ok(body, status=201)


@bp.route("/me/llm/models", methods=["GET"])
@api_login_required
@api_scope_required("config:read", "llm:access")
def me_llm_models():
    from . import llm_gateway

    return api_ok([llm_gateway.model_view(m) for m in llm_gateway.allowed_models(current_user)])


# --- Server groups and chat with MCP tools -----------------------------------
# The browser chat at /chat/api/* is session-only; these /api/v1 routes expose
# the same engine to Bearer tokens carrying chat:access (e.g. mcprack-tui).

def _chat_error(data, status):
    codes = {400: "invalid_request", 401: "unauthorized", 403: "forbidden",
             404: "not_found", 409: "conflict", 413: "context_overflow", 502: "upstream_error"}
    return api_error(status, codes.get(status, "chat_error"), data["error"])


def _chat_group_scope(body, user):
    """Resolve an optional `group` id to the caller's visible preset server ids.

    Returns (server_ids_or_None, error_response). A group id is authorization:
    the chat and its tools may only reach servers of a preset the caller can
    see, even if the request also names other `servers`."""
    from . import chat

    raw = body.get("group")
    if raw is None or raw == "" or raw == 0 or raw == "0":
        # A token never reaches the whole selection: it names a group.
        if getattr(g, "api_token", None) is not None:
            return None, api_error(400, "invalid_request", "an API token must name a group")
        return None, None
    try:
        group_id = int(raw)
    except (TypeError, ValueError):
        return None, api_error(400, "invalid_request", "malformed group id")
    preset = next((p for p in chat._visible_presets(user) if p.id == group_id), None)
    if preset is None:
        return None, api_error(404, "not_found", "no such group")
    return list(preset.server_ids), None


def _group_view(view):
    """A group as the API returns it. `inactive_server_names` are servers of the
    group which its chat leaves out (not subscribed, or over the chat's server
    limit). Without the signed aggregate URL: that is
    a credential of the user which outlives, and reaches further than, the API
    token asking. Token clients send `aggregate_url` with a Bearer header."""
    from . import chat

    active = {server.id for server in chat._scope_servers(current_user, view["server_ids"])}
    result = {key: value for key, value in view.items() if key != "aggregate_url_signed"}
    result["inactive_server_names"] = [
        name for server_id, name in zip(view["server_ids"], view["server_names"]) if server_id not in active
    ]
    return result


def _may_change_group_for_everybody():
    """A group with scope "all" is an administrative object. A credential that
    only manages its user's own selection (selections:manage, e.g. the
    management MCP server of an administrator who still owes a second factor)
    does not reach it."""
    token = getattr(g, "api_token", None)
    return token is None or token.allows_any(("chat:access", "admin:write"))


_GROUP_FOR_EVERYBODY = "changing a group shared with everybody needs the chat:access or admin:write scope"


@bp.route("/groups", methods=["GET"])
@api_login_required
@api_scope_required("chat:access", "servers:read", "config:read")
def groups_list():
    from . import chat

    views = chat._presets_payload(current_user)
    token = getattr(g, "api_token", None)
    if token is not None and not token.allows_any(("chat:access", "servers:read")):
        # config:read alone: mcprack-sync-* only needs to offer the groups.
        return api_ok([{"id": view["id"], "name": view["name"]} for view in views])
    return api_ok([_group_view(view) for view in views])


@bp.route("/groups", methods=["POST"])
@api_login_required
@api_scope_required("chat:access", "selections:manage")
def groups_create():
    from . import chat

    if ChatPreset.query.filter_by(owner_id=current_user.id).count() >= chat.MAX_PRESETS_PER_USER:
        return api_error(400, "invalid_request", f"you can keep at most {chat.MAX_PRESETS_PER_USER} presets")
    try:
        data = chat._preset_from_body(request.get_json(silent=True) or {}, current_user)
    except chat.ChatError as exc:
        return api_error(400, "invalid_request", str(exc))
    if data["scope"] == "all" and not _may_change_group_for_everybody():
        return api_error(403, "insufficient_scope", _GROUP_FOR_EVERYBODY)
    if ChatPreset.query.filter_by(owner_id=current_user.id, name=data["name"]).first():
        return api_error(409, "conflict", "you already have a preset with this name")
    preset = ChatPreset(owner_id=current_user.id)
    chat._apply(preset, data)
    db.session.add(preset)
    db.session.commit()
    chat._audit_preset("created", preset)
    return api_ok({"group": _group_view(chat._one_preset_view(preset, current_user))}, status=201)


@bp.route("/groups/<int:group_id>", methods=["PUT"])
@api_login_required
@api_scope_required("chat:access", "selections:manage")
def groups_update(group_id):
    from . import chat

    item = db.session.get(ChatPreset, group_id)
    if item is None or not chat._can_edit(item, current_user):
        return api_error(404, "not_found", "no such group")
    try:
        data = chat._preset_from_body(request.get_json(silent=True) or {}, current_user, preset=item)
    except chat.ChatError as exc:
        return api_error(400, "invalid_request", str(exc))
    if "all" in (item.scope, data["scope"]) and not _may_change_group_for_everybody():
        return api_error(403, "insufficient_scope", _GROUP_FOR_EVERYBODY)
    clash = ChatPreset.query.filter(
        ChatPreset.owner_id == item.owner_id, ChatPreset.name == data["name"], ChatPreset.id != item.id
    ).first()
    if clash:
        return api_error(409, "conflict", "a preset with this name already exists")
    chat._apply(item, data)
    db.session.commit()
    chat._audit_preset("updated", item)
    return api_ok({"group": _group_view(chat._one_preset_view(item, current_user))})


@bp.route("/groups/<int:group_id>", methods=["DELETE"])
@api_login_required
@api_scope_required("chat:access", "selections:manage")
def groups_delete(group_id):
    from . import chat

    item = db.session.get(ChatPreset, group_id)
    if item is None or not chat._can_edit(item, current_user):
        return api_error(404, "not_found", "no such group")
    if item.scope == "all" and not _may_change_group_for_everybody():
        return api_error(403, "insufficient_scope", _GROUP_FOR_EVERYBODY)
    chat._audit_preset("deleted", item)
    db.session.delete(item)
    db.session.commit()
    return api_ok({"deleted": group_id})


@bp.route("/groups/<int:group_id>/prepare", methods=["POST"])
@api_login_required
@api_scope_required("chat:access")
@limiter.limit(lambda: current_app.config.get("CHAT_TOOL_RATE_LIMIT", "120 per minute"))
def groups_prepare(group_id):
    """Start the group's servers in the background and report where each is."""
    from . import chat, group_prepare

    preset = next((p for p in chat._visible_presets(current_user) if p.id == group_id), None)
    if preset is None:
        return api_error(404, "not_found", "no such group")
    servers = group_prepare.prepare(current_user, chat._scope_servers(current_user, list(preset.server_ids)))
    return api_ok({"servers": servers, "pending": any(s["state"] == "starting" for s in servers)})


@bp.route("/chat/complete", methods=["POST"])
@api_login_required
@api_scope_required("chat:access")
@api_scope_required("llm:access")  # and, not or: a chat step spends LLM tokens
@limiter.limit(lambda: current_app.config.get("CHAT_RATE_LIMIT", "60 per minute"))
def chat_complete():
    """One chat step with the tools of a group (a browser session may use its selection)."""
    from . import chat

    body = request.get_json(silent=True) or {}
    servers, failed = _chat_group_scope(body, current_user)
    if failed:
        return failed
    if servers is not None:
        body["servers"] = servers
    data, status = chat._complete_data(current_user, body, allow_api=True)
    if "error" in data:
        return _chat_error(data, status)
    return api_ok(data)


@bp.route("/chat/tool", methods=["POST"])
@api_login_required
@api_scope_required("chat:access")
@limiter.limit(lambda: current_app.config.get("CHAT_TOOL_RATE_LIMIT", "120 per minute"))
def chat_tool():
    """Run one tool returned by /api/v1/chat/complete, in the same group scope."""
    from . import chat

    body = request.get_json(silent=True) or {}
    # A persistent approval also lets the browser chat run the tool without
    # asking; only the user can give it, there.
    if body.get("always_approve", False) is not False:
        return api_error(403, "forbidden", "persistent tool approvals can only be given in the web chat")
    servers, failed = _chat_group_scope(body, current_user)
    if failed:
        return failed
    if servers is not None:
        body["servers"] = servers
    data, status = chat._tool_data(current_user, body, allow_api=True)
    if "error" in data:
        return _chat_error(data, status)
    return api_ok(data)


def _usage_query_args():
    from . import llm_usage

    group_by = request.args.get("group_by") or "model"
    if group_by not in llm_usage.GROUPS:
        return None, api_error(400, "invalid_request", f"group_by must be one of {', '.join(llm_usage.GROUPS)}")
    try:
        start, end = llm_usage.parse_range(request.args.get("from"), request.args.get("to"), request.args.get("month"))
    except ValueError:
        return None, api_error(400, "invalid_request", "from/to must be YYYY-MM-DD, month YYYY-MM")
    return (start, end, group_by), None


def _usage_body(rows, start, end, group_by, internal=True):
    from . import llm_usage

    total = llm_usage.totals(rows)
    if not internal:
        rows, total = llm_usage.without_upstream(rows, total)
    body = {
        "from": start.date().isoformat(),
        "to": end.date().isoformat(),
        "group_by": group_by,
        "currency": "USD",
        "rows": rows,
        "total": total,
    }
    rate = request.args.get("usd_czk", type=float)
    if rate:
        body["usd_czk"] = rate
        body["total"]["cost_czk"] = round(body["total"]["cost_usd"] * rate, 2)
        for row in rows:
            row["cost_czk"] = round(row["cost_usd"] * rate, 2)
    return body


@bp.route("/me/llm/usage", methods=["GET"])
@api_login_required
@api_scope_required("profile:read", "llm:access")
def me_llm_usage():
    """The caller's LLM usage: ?month=YYYY-MM or ?from=&to= (to exclusive),
    group_by=model|client|day|month, optional usd_czk=<rate>."""
    from . import llm_usage

    args, error = _usage_query_args()
    if error:
        return error
    start, end, group_by = args
    if group_by in llm_usage.ADMIN_GROUPS:
        group_by = "model"
    rows = llm_usage.summary(start, end, group_by=group_by, user_id=current_user.id)
    return api_ok(_usage_body(rows, start, end, group_by, internal=False))


@bp.route("/me/training", methods=["GET"])
@api_login_required
@api_scope_required("profile:read")
def me_training():
    """Training mode ("pay with data"): whether it is offered and active."""
    return api_ok(training.status(current_user))


@bp.route("/me/training", methods=["PUT"])
@api_login_required
def me_training_consent():
    """Consent to the current terms. Browser session only: consent is the
    person's own act, not something a token holder or an agent gives for them."""
    if getattr(g, "api_token", None) is not None:
        return api_error(403, "session_required", "Consent can only be given by signing in yourself")
    data = request.get_json(silent=True) or {}
    if data.get("consent") is not True or str(data.get("version") or "") != training.consent_version():
        return api_error(400, "invalid_request", "send consent=true and the current consent_version as version")
    if not training.consent(current_user):
        return api_error(403, "forbidden", "Training mode is not offered to this account")
    return api_ok(training.status(current_user))


@bp.route("/me/training", methods=["DELETE"])
@api_login_required
@api_scope_required("selections:manage")
def me_training_withdraw():
    """Withdraw consent; ?delete_data=1 also removes the collected samples."""
    delete = request.args.get("delete_data", "").lower() in ("1", "true", "yes")
    removed = training.withdraw(current_user, delete=delete)
    return api_ok({**training.status(current_user), "deleted_samples": removed})


@bp.route("/admin/training/export", methods=["GET"])
@api_admin_required
def admin_training_export():
    """All collected samples as JSON lines; ?since=YYYY-MM-DD."""
    from . import reauth

    # a GET, but it hands out everybody's prompts: not for a stale session
    if reauth.needed():
        return reauth.api_refusal()
    since = request.args.get("since")
    if since:
        try:
            since = datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return api_error(400, "invalid_request", "since must be YYYY-MM-DD")
    return Response(
        stream_with_context(training.export_samples(since=since or None, actor=current_user)),
        mimetype="application/x-ndjson",
        headers={"Content-Disposition": "attachment; filename=training-samples.jsonl"},
    )


@bp.route("/admin/users/<int:user_id>/training-samples", methods=["DELETE"])
@api_admin_required
def admin_user_training_delete(user_id):
    user = db.get_or_404(User, user_id)
    return api_ok({"deleted_samples": training.delete_samples(user, actor=current_user)})


@bp.route("/admin/llm/usage", methods=["GET"])
@api_admin_required
def admin_llm_usage():
    """Everybody's LLM usage (the billing basis), group_by=user by default;
    ?user_id= narrows to one user."""
    from . import llm_usage

    if not request.args.get("group_by"):
        request.args = request.args.copy()
        request.args["group_by"] = "user"
    args, error = _usage_query_args()
    if error:
        return error
    start, end, group_by = args
    rows = llm_usage.summary(start, end, group_by=group_by, user_id=request.args.get("user_id", type=int))
    return api_ok(_usage_body(rows, start, end, group_by))


_LLM_MODEL_FIELDS = {
    "upstream_model": str, "display_name": str, "context_window": int, "max_input_tokens": int,
    "max_output_tokens": int, "supports_vision": bool, "price_input": float, "price_output": float,
    "price_cache_read": float, "enabled": bool, "sort": int, "thinking_toggle": bool,
    "price_auto": bool,
}


def _llm_model_admin_view(model):
    from . import llm_gateway

    return {**llm_gateway.model_view(model), "upstream_model": model.upstream_model, "enabled": model.enabled,
            "sort": model.sort, "provider": model.provider or "local", "price_auto": bool(model.price_auto)}


def _apply_llm_model(model, data):
    from . import llm_gateway

    if "provider" in data:
        provider = str(data["provider"] or "").strip().lower()
        if provider not in llm_gateway.PROVIDERS:
            return api_error(400, "invalid_request", f"provider must be one of: {', '.join(llm_gateway.PROVIDERS)}")
        model.provider = provider
    if "price_auto" not in data and any(k in data for k in ("price_input", "price_output", "price_cache_read")):
        model.price_auto = False  # a manual price: `llm sync` must not overwrite it
    if "reasoning_efforts" in data:
        efforts = data["reasoning_efforts"]
        if efforts is not None and not isinstance(efforts, (str, list)):
            return api_error(400, "invalid_request", "reasoning_efforts must be a list or a comma separated string")
        efforts = parse_efforts(efforts)
        if any(len(effort) > 30 for effort in efforts) or len(",".join(efforts)) > 150:
            return api_error(400, "invalid_request", "reasoning_efforts is too long")
        model.reasoning_efforts = ",".join(efforts) or None
    for field, kind in _LLM_MODEL_FIELDS.items():
        if field not in data:
            continue
        value = data[field]
        if value is None and field not in ("upstream_model", "supports_vision", "enabled", "sort", "thinking_toggle"):
            setattr(model, field, None if kind is not float else 0.0)
            continue
        try:
            value = kind(value)
        except (TypeError, ValueError):
            return api_error(400, "invalid_request", f"{field} must be {kind.__name__}")
        if kind in (int, float) and value < 0:
            return api_error(400, "invalid_request", f"{field} must not be negative")
        setattr(model, field, value)
    if data.get("default"):
        LlmModel.query.filter(LlmModel.id != model.id).update({"is_default": False})
        model.is_default = True
    return None


@bp.route("/admin/llm/models", methods=["GET"])
@api_admin_required
def admin_llm_models():
    from . import llm_gateway

    return api_ok([_llm_model_admin_view(m) for m in llm_gateway.all_models(include_disabled=True)])


@bp.route("/admin/llm/models", methods=["POST"])
@api_admin_required
def admin_llm_model_create():
    data = request.get_json(silent=True) or {}
    alias = str(data.get("alias") or "").strip()
    if not alias:
        return api_error(400, "invalid_request", "alias is required")
    if LlmModel.query.filter_by(alias=alias).first():
        return api_error(409, "conflict", f"model '{alias}' exists")
    model = LlmModel(alias=alias, upstream_model=str(data.get("upstream_model") or alias),
                     is_default=not LlmModel.query.count())
    error = _apply_llm_model(model, data)
    if error:
        return error
    db.session.add(model)
    db.session.commit()
    audit.log_audit_event("admin_change", "success", user=current_user, error_message=f"LLM model '{alias}' created")
    return api_ok(_llm_model_admin_view(model), status=201)


@bp.route("/admin/llm/models/<alias>", methods=["PUT", "PATCH"])
@api_admin_required
def admin_llm_model_update(alias):
    model = LlmModel.query.filter_by(alias=alias).first()
    if model is None:
        return api_error(404, "not_found", "Model not found")
    error = _apply_llm_model(model, request.get_json(silent=True) or {})
    if error:
        return error
    db.session.commit()
    audit.log_audit_event("admin_change", "success", user=current_user, error_message=f"LLM model '{alias}' updated")
    return api_ok(_llm_model_admin_view(model))


@bp.route("/admin/llm/models/<alias>", methods=["DELETE"])
@api_admin_required
def admin_llm_model_delete(alias):
    model = LlmModel.query.filter_by(alias=alias).first()
    if model is None:
        return api_error(404, "not_found", "Model not found")
    db.session.delete(model)
    db.session.commit()
    audit.log_audit_event("admin_change", "success", user=current_user, error_message=f"LLM model '{alias}' removed")
    return api_ok({"deleted": alias})


# --- admin: the LLM gateway's local backends ---------------------------------

_LLM_BACKEND_FIELDS = ("name", "base_url", "api_key", "timeout", "max_parallel", "priority", "enabled")


def _save_llm_backend(row):
    """Create or update from the JSON body; (row, None) or (None, error)."""
    from . import llm_backends

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None, api_error(400, "invalid_request", "send a JSON object")
    unknown = sorted(set(data) - set(_LLM_BACKEND_FIELDS) - (set() if row is None else {"name"}))
    if unknown:
        return None, api_error(400, "invalid_request", f"unknown field(s): {', '.join(unknown)}")
    if row is not None and data.get("name", row.name) != row.name:
        return None, api_error(400, "invalid_request", "a backend cannot be renamed")
    try:
        return llm_backends.save_backend(row, data), None
    except ValueError as exc:
        db.session.rollback()
        return None, api_error(400, "invalid_request", str(exc))


def _llm_backend_by_name(name):
    from . import llm_backends
    from .models import LlmBackend

    llm_backends.list_views()  # creates the row of LLM_UPSTREAM_* when missing
    return LlmBackend.query.filter_by(name=name).first()


@bp.route("/admin/llm/backends", methods=["GET"])
@api_admin_required
def admin_llm_backends():
    from . import llm_backends

    return api_ok(llm_backends.list_views())


@bp.route("/admin/llm/backends", methods=["POST"])
@api_admin_required
def admin_llm_backend_create():
    from . import llm_backends

    row, error = _save_llm_backend(None)
    if error:
        return error
    audit.log_audit_event("admin_change", "success", user=current_user,
                          error_message=f"LLM backend '{row.name}' created ({row.base_url})")
    return api_ok(llm_backends.backend_view(row), status=201)


@bp.route("/admin/llm/backends/<name>", methods=["PUT", "PATCH"])
@api_admin_required
def admin_llm_backend_update(name):
    from . import llm_backends

    row = _llm_backend_by_name(name)
    if row is None:
        return api_error(404, "not_found", "Backend not found")
    row, error = _save_llm_backend(row)
    if error:
        return error
    view = llm_backends.backend_view(row)
    audit.log_audit_event("admin_change", "success", user=current_user,
                          error_message=f"LLM backend '{name}' updated ({view['base_url']})")
    return api_ok(view)


@bp.route("/admin/llm/backends/<name>", methods=["DELETE"])
@api_admin_required
def admin_llm_backend_delete(name):
    from . import llm_backends

    row = _llm_backend_by_name(name)
    if row is None:
        return api_error(404, "not_found", "Backend not found")
    try:
        llm_backends.delete_backend(row)
    except ValueError as exc:
        return api_error(400, "invalid_request", str(exc))
    audit.log_audit_event("admin_change", "success", user=current_user,
                          error_message=f"LLM backend '{name}' removed")
    return api_ok({"deleted": name})


# --- admin: a user's client config -------------------------------------------

@bp.route("/admin/users/<int:user_id>/config/<client>", methods=["GET"])
@api_admin_required
def admin_user_config(user_id, client):
    target_user = db.get_or_404(User, user_id)
    config_json, filename, error_message = catalog._build_client_config_json(
        client, user=target_user, mode=request.args.get("mode")
    )
    if config_json is None:
        audit.log_audit_event(
            "config_download",
            "error",
            user=target_user,
            error_message=(
                f"no config produced for client '{client}' "
                f"(API, requested by admin '{current_user.username}')"
            ),
        )
        return api_error(404, "no_config", error_message)

    audit.log_audit_event(
        "config_download",
        "success",
        user=target_user,
        error_message=f"downloaded via API by admin '{current_user.username}'",
    )
    return api_ok(_client_config_payload(client, filename, config_json))


# --- admin: users ------------------------------------------------------------

@bp.route("/admin/users", methods=["GET", "POST"])
@api_admin_required
def admin_users():
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        username = (data.get("username") or "").strip()
        password = data.get("password") or ""
        if not username or not password:
            return api_error(400, "invalid_request", "username and password are required")
        if User.query.filter_by(username=username).first():
            return api_error(409, "conflict", f"user '{username}' already exists")
        problem = passwords.check_strength(password, username)
        if problem:
            return api_error(400, "invalid_password", problem)

        try:
            artifact_quota_mb = admin.parse_artifact_quota_mb(data.get("chat_artifact_quota_mb"))
            history_retention_days = admin.parse_history_retention_days(
                data.get("chat_history_retention_days", 90)
            )
        except ValueError as exc:
            return api_error(400, "invalid_request", str(exc))
        user = User(
            username=username,
            email=data.get("email", ""),
            auth_type="local",
            is_admin=bool(data.get("is_admin")),
            chat_allowed=bool(data.get("chat_allowed", True)),
            chat_artifact_quota_mb=artifact_quota_mb,
            chat_history_retention_days=history_retention_days,
        )
        user.set_password(password)
        db.session.add(user)
        accounts.provision_starter_group(user)
        db.session.commit()
        if data.get("training_mode_allowed"):
            training.set_allowed(user, True, current_user)
        audit.log_audit_event(
            "admin_change", "success", user=current_user, error_message=f"user '{user.username}' created via API"
        )
        return api_ok(_user_detail(user), status=201)

    items, pagination = paginate(User.query.order_by(User.username))
    return api_ok([_user_summary(u) for u in items], pagination=pagination)


@bp.route("/admin/users/<int:user_id>", methods=["GET"])
@api_admin_required
def admin_user_detail(user_id):
    user = db.get_or_404(User, user_id)
    return api_ok(_user_detail(user))


@bp.route("/admin/users/<int:user_id>/chats", methods=["GET"])
@api_admin_required
def admin_user_chats(user_id):
    db.get_or_404(User, user_id)
    rows = ChatHistory.query.filter_by(user_id=user_id).order_by(
        ChatHistory.updated_at.desc()
    ).all()

    def _count(row):
        try:
            return len(json.loads(row.messages_json))
        except (TypeError, ValueError):
            return 0

    return api_ok([
        {
            "chat_id": row.chat_id,
            "title": row.title,
            "message_count": _count(row),
            "preset_id": row.preset_id,
            "servers": json.loads(row.servers_json) if row.servers_json else None,
            "created_at": _iso(row.created_at),
            "updated_at": _iso(row.updated_at),
        }
        for row in rows
    ])


@bp.route("/admin/users/<int:user_id>/chats", methods=["DELETE"])
@api_admin_required
def admin_user_chats_delete(user_id):
    """Delete a user's saved chats, with their files: scope=expired applies
    their retention setting, scope=all deletes everything."""
    user = db.get_or_404(User, user_id)
    scope = (request.args.get("scope") or "expired").strip()
    if scope not in ("expired", "all"):
        return api_error(400, "invalid_request", "scope must be 'expired' or 'all'")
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
        error_message=f"chat storage of user {user_id} cleaned via API ({scope}): {count} chats",
    )
    return api_ok({"deleted": count, "freed_bytes": freed})


@bp.route("/admin/chat-storage", methods=["GET"])
@api_admin_required
def admin_chat_storage():
    rows = chat_artifacts.storage_overview()
    keys = ("user_id", "username", "chat_count", "usage_bytes", "quota_bytes", "retention_days")
    return api_ok([{key: row[key] for key in keys} for row in rows])


@bp.route("/admin/users/<int:user_id>/chats/<chat_id>", methods=["DELETE"])
@api_admin_required
def admin_user_chat_delete(user_id, chat_id):
    db.get_or_404(User, user_id)
    try:
        chat_id = chat_artifacts.validate_chat_id(chat_id)
    except chat_artifacts.ChatArtifactError as exc:
        return api_error(400, "invalid_chat_id", str(exc))
    row = ChatHistory.query.filter_by(user_id=user_id, chat_id=chat_id).one_or_none()
    if row is None:
        return api_error(404, "not_found", "saved chat not found")
    user = db.session.get(User, user_id)
    chat_artifacts.remove_chat(user_id, chat_id)
    db.session.delete(row)
    if user is not None and user.chat_active_id == chat_id:
        user.chat_active_id = None
    db.session.commit()
    audit.log_audit_event(
        "admin_change",
        "success",
        user=current_user,
        error_message=f"saved chat '{chat_id}' of user {user_id} deleted via API",
    )
    return "", 204


@bp.route("/admin/users/<int:user_id>", methods=["PUT"])
@api_admin_required
def admin_user_update(user_id):
    user = db.get_or_404(User, user_id)
    data = request.get_json(silent=True) or {}

    if data.get("password") and user.auth_type == "local":
        problem = passwords.check_strength(data["password"], user.username)
        if problem:
            return api_error(400, "invalid_password", problem)
        accounts.invalidate_sessions(user)
    if "is_admin" in data:
        user.is_admin = bool(data["is_admin"])
    if "chat_allowed" in data:
        user.chat_allowed = bool(data["chat_allowed"])
    if "chat_artifact_quota_mb" in data:
        try:
            user.chat_artifact_quota_mb = admin.parse_artifact_quota_mb(
                data["chat_artifact_quota_mb"]
            )
        except ValueError as exc:
            return api_error(400, "invalid_request", str(exc))
    if "chat_history_retention_days" in data:
        try:
            user.chat_history_retention_days = admin.parse_history_retention_days(
                data["chat_history_retention_days"]
            )
        except ValueError as exc:
            return api_error(400, "invalid_request", str(exc))
    if "is_active" in data:
        user.is_active_flag = bool(data["is_active"])
        if not user.is_active_flag:
            accounts.stop_processes(user)
    if data.get("password") and user.auth_type == "local":
        user.set_password(data["password"])
    if "permissions" in data:
        available_servers = McpServer.query.filter_by(enabled=True, parent_id=None).order_by(McpServer.name).all()
        try:
            overrides = {int(k): bool(v) for k, v in (data.get("permissions") or {}).items()}
        except (TypeError, ValueError):
            return api_error(400, "invalid_request", "permissions must map server id to a boolean")
        admin.set_user_server_permissions(user, available_servers, overrides)

    db.session.commit()
    if "training_mode_allowed" in data:
        training.set_allowed(user, data["training_mode_allowed"], current_user)
    audit.log_audit_event(
        "admin_change", "success", user=current_user, error_message=f"user '{user.username}' updated via API"
    )
    return api_ok(_user_detail(user))


@bp.route("/admin/users/<int:user_id>/revoke-tokens", methods=["POST"])
@api_admin_required
def admin_user_revoke_tokens(user_id):
    """Revoke the user's MCP proxy URLs, API tokens and OAuth tokens and stop
    their running MCP servers."""
    user = db.get_or_404(User, user_id)
    accounts.revoke_tokens(user)
    db.session.commit()
    accounts.stop_processes(user)
    audit.log_audit_event(
        "admin_change", "success", user=current_user, error_message=f"tokens of '{user.username}' revoked via API"
    )
    return api_ok(_user_detail(user))


@bp.route("/auth/reauth", methods=["POST"])
@limiter.limit(lambda: current_app.config["LOGIN_RATE_LIMIT"])
@api_login_required
def auth_reauth():
    """Confirm the caller's password (and code, for an account with MFA) again, so
    a browser session may carry out the dangerous administrator actions for the
    next ADMIN_REAUTH_SECONDS. Cookie sessions only - a bearer token is a
    credential of its own."""
    from . import reauth
    from .auth import _confirm_identity
    from . import throttle

    if getattr(g, "api_token", None) is not None:
        return api_error(400, "not_applicable", "Bearer tokens are not asked to re-authenticate")
    data = request.get_json(silent=True) or {}
    user = current_user
    wait = throttle.begin(user.username, user, request.remote_addr)
    if wait:
        audit.log_audit_event("login_failed", "error", user=user, error_message="re-authentication refused: too many failures")
        response, status = api_error(429, "too_many_attempts", "Too many failed attempts")
        response.headers["Retry-After"] = str(wait)
        return response, status
    if not _confirm_identity(user, str(data.get("password") or ""), str(data.get("code") or "")):
        audit.log_audit_event("login_failed", "error", user=user, error_message="re-authentication failed (API)")
        return api_error(403, "invalid_credentials", "The password or the code is not correct")
    throttle.success(user.username, user, request.remote_addr)
    reauth.mark_fresh()
    audit.log_audit_event("login", "success", user=user, error_message="re-authenticated for an administrator action (API)")
    return api_ok({"fresh_for": reauth.window()})


@bp.route("/admin/users/<int:user_id>/mfa-reset", methods=["POST"])
@api_admin_required
def admin_user_mfa_reset(user_id):
    """Switch off a user's second factor (lost device and recovery codes) and end
    their sessions."""
    user = db.get_or_404(User, user_id)
    mfa.disable(user)
    accounts.invalidate_sessions(user)
    db.session.commit()
    audit.log_audit_event(
        "mfa_change", "success", user=current_user,
        error_message=f"two-factor authentication of '{user.username}' reset by an administrator via API",
    )
    return api_ok(_user_detail(user))


@bp.route("/admin/users/<int:user_id>", methods=["DELETE"])
@api_admin_required
def admin_user_delete(user_id):
    if user_id == current_user.id:
        return api_error(400, "cannot_delete_self", "You cannot delete your own account.")

    user = db.get_or_404(User, user_id)
    username = user.username
    accounts.stop_processes(user)  # before the row goes, so audit entries keep a valid user_id
    server_instances.teardown_all(user.owned_servers)
    db.session.delete(user)
    db.session.commit()
    chat_artifacts.remove_user(user_id)
    audit.log_audit_event(
        "admin_change", "success", user_id=current_user.id, error_message=f"user '{username}' deleted via API"
    )
    return "", 204


# --- admin: configuration templates ------------------------------------------

@bp.route("/admin/templates", methods=["GET", "POST"])
@api_admin_required
def admin_templates():
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()
        if not name:
            return api_error(400, "invalid_request", "name is required")
        if ConfigTemplate.query.filter_by(name=name).first():
            return api_error(409, "conflict", f"template '{name}' already exists")

        template = ConfigTemplate(
            name=name, label=data.get("label") or name, description=data.get("description")
        )
        db.session.add(template)
        db.session.flush()
        try:
            admin.set_template_servers(template, data.get("servers") or [])
        except (KeyError, TypeError):
            db.session.rollback()
            return api_error(
                400,
                "invalid_request",
                "servers must be a list of {server_id, is_allowed, is_selected}",
            )

        db.session.commit()
        audit.log_audit_event(
            "admin_change", "success", user=current_user, error_message=f"template '{name}' created via API"
        )
        return api_ok(_template_detail(template), status=201)

    items, pagination = paginate(ConfigTemplate.query.order_by(ConfigTemplate.name))
    return api_ok([_template_summary(t) for t in items], pagination=pagination)


@bp.route("/admin/templates/<int:template_id>", methods=["GET"])
@api_admin_required
def admin_template_detail(template_id):
    template = db.get_or_404(ConfigTemplate, template_id)
    return api_ok(_template_detail(template))


@bp.route("/admin/templates/<int:template_id>", methods=["PUT"])
@api_admin_required
def admin_template_update(template_id):
    template = db.get_or_404(ConfigTemplate, template_id)
    data = request.get_json(silent=True) or {}

    template.label = data.get("label", template.label) or template.name
    template.description = data.get("description", template.description)
    if "servers" in data:
        try:
            admin.set_template_servers(template, data.get("servers") or [])
        except (KeyError, TypeError):
            return api_error(
                400,
                "invalid_request",
                "servers must be a list of {server_id, is_allowed, is_selected}",
            )

    db.session.commit()
    audit.log_audit_event(
        "admin_change", "success", user=current_user, error_message=f"template '{template.name}' updated via API"
    )
    return api_ok(_template_detail(template))


@bp.route("/admin/templates/<int:template_id>", methods=["DELETE"])
@api_admin_required
def admin_template_delete(template_id):
    template = db.get_or_404(ConfigTemplate, template_id)
    name = template.name
    db.session.delete(template)
    db.session.commit()
    audit.log_audit_event(
        "admin_change", "success", user=current_user, error_message=f"template '{name}' deleted via API"
    )
    return "", 204


@bp.route("/admin/users/<int:user_id>/apply-template", methods=["POST"])
@api_admin_required
def admin_user_apply_template(user_id):
    user = db.get_or_404(User, user_id)
    data = request.get_json(silent=True) or {}
    template_id = data.get("template_id")
    template = db.get_or_404(ConfigTemplate, template_id) if template_id else None
    if template is None:
        return api_error(400, "invalid_request", "template_id is required")

    admin.apply_template_to_user(user, template)
    db.session.commit()
    audit.log_audit_event(
        "admin_change",
        "success",
        user=current_user,
        error_message=f"template '{template.name}' applied to user '{user.username}' via API",
    )
    return api_ok(_user_detail(user))


# --- admin: audit log --------------------------------------------------------

@bp.route("/audit-log", methods=["GET"])
@api_admin_required
def audit_log_list():
    query, filters = admin.build_audit_log_query(request.args)
    items, pagination = paginate(query.order_by(AuditLogEntry.timestamp.desc()))
    return api_ok([_audit_entry_summary(e) for e in items], pagination=pagination, filters=filters)


# --- OpenAPI spec -------------------------------------------------------------

@functools.lru_cache(maxsize=1)
def _load_openapi_spec():
    with open(_OPENAPI_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


@bp.route("/openapi.json", methods=["GET"])
def openapi_spec():
    from .version import get_version

    spec = copy.deepcopy(_load_openapi_spec())
    spec.setdefault("info", {})["version"] = get_version()
    return jsonify(spec)
