import json
import http.client
import logging
import math
import os
import re
import socket
import time
from urllib.parse import urlsplit

import hashlib
from datetime import datetime, timezone

from flask import (
    make_response,
    Blueprint,
    abort,
    jsonify,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    Response,
    send_file,
    session,
    url_for,
)
from flask_login import current_user, login_required
from flask_babel import gettext as _
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

from . import appstream_icons, composition_proxy, server_info
from . import audit
from . import client_apps
from . import dashboard
from . import endpoint_policy
from . import env_detection
from . import env_policy
from . import health
from . import server_instances
from . import skills_catalog
from . import secret_store
from . import telemetry
from . import user_icons
from . import user_proxy
from . import vaultwarden
from .config_formats import (
    claude_code_commands,
    cline_commands,
    cline_model_info,
    codex_commands,
    codex_toml,
    hermes_commands,
    hermes_llm_yaml,
    opencode_llm_config,
    recommended_llm,
    render_claude_code_config,
    render_codex_config,
    render_hermes_config,
    render_omp_config,
    render_opencode_config,
    render_cline_config,
    render_claude_config,
    render_copilot_config,
    render_vibe_config,
)
from . import mcp_billing
from .extensions import csrf, db
from .urls import external_url
from .models import (
    ApiToken,
    ChatPreset,
    McpServer,
    User,
    UserServerAccessRequest,
    UserServerIcon,
    UserServerOverride,
    UserServerPermission,
    UserServerPreference,
    UserServerSelection,
)

bp = Blueprint("catalog", __name__)
logger = logging.getLogger(__name__)

RENDERERS = {
    "claude": (render_claude_config, "claude_desktop_config.json"),
    # Claude Code: project-scope `.mcp.json`. No secret in the file - see
    # config_formats.render_claude_code_config.
    "claude-code": (render_claude_code_config, ".mcp.json"),
    "copilot": (render_copilot_config, "mcp.json"),
    # Cursor uses the Claude-shaped mcpServers map; VS Code Copilot uses
    # the servers map. Aliases so /download/cursor and /api/.../config/vscode
    # exist for the dedicated sync utilities.
    "cursor": (render_claude_config, "mcp.json"),
    "vscode": (render_copilot_config, "mcp.json"),
    # Cline CLI: ~/.cline/data/settings/cline_mcp_settings.json (streamableHttp
    # entries). Cline does not expand ${VAR}, so it gets the self-contained URL.
    "cline": (render_cline_config, "cline_mcp_settings.json"),
    # Mistral Vibe: uses mcpServers similar to Claude Desktop. Works with
    # mcprack-sync-vibe for automatic synchronization.
    "vibe": (render_vibe_config, "vibe_mcp_servers.json"),
    # Hermes Agent: the `mcp_servers` block of ~/.hermes/config.yaml (JSON is
    # valid YAML). Secret-free: the header uses ${MCPRACK_TOKEN} from ~/.hermes/.env.
    "hermes": (render_hermes_config, "hermes_mcp_servers.json"),
    # OpenCode (opencode.ai): the `mcp` key of opencode.json. Secret-free: the
    # header uses {env:MCPRACK_TOKEN}.
    "opencode": (render_opencode_config, "opencode.json"),
    # oh-my-pi (omp): ~/.omp/agent/mcp.json. Secret-free: the header uses
    # ${MCPRACK_TOKEN}, which mcprack-sync-omp stores in ~/.omp/agent/.env.
    "omp": (render_omp_config, "mcp.json"),
    # OpenAI Codex: the `mcp_servers` tables of ~/.codex/config.toml. Handled
    # as JSON inside mcprack, handed to people as TOML (client_config_text).
    "codex": (render_codex_config, "config.toml"),
}

PROXY_TOKEN_SALT = "mcprack-user-proxy"
COMPOSITION_TOKEN_SALT = "mcprack-user-composition"
# Chat-only relay tokens: a separate salt, so a token from a config file can
# never be replayed on the chat route (which skips the selection check).
CHAT_TOKEN_SALT = "mcprack-chat-relay"


def _signing_keys():
    """SECRET_KEY plus its fallbacks, in the order itsdangerous wants them:
    every key verifies, the LAST one signs."""
    cfg = current_app.config
    return [*reversed(cfg.get("SECRET_KEY_FALLBACKS") or []), cfg["SECRET_KEY"]]


def _proxy_serializer():
    return URLSafeTimedSerializer(_signing_keys(), salt=PROXY_TOKEN_SALT)


def _make_proxy_token(user, server_id, aggregate=False):
    """Signed relay token for (user, server). `user` is a User or a user id;
    the token carries the user's current token_version so that
    accounts.revoke_tokens() invalidates it."""
    if not hasattr(user, "id"):
        user = db.session.get(User, user)
    claims = {"u": user.id, "s": server_id, "v": user.token_version or 0}
    if aggregate:
        claims["a"] = 1  # the URL the user's aggregate calls, see _relay_timeout
    return _proxy_serializer().dumps(claims)


def _parse_proxy_token(token):
    from flask import current_app

    # PROXY_TOKEN_MAX_AGE is None by default (see config.py) - itsdangerous
    # treats max_age=None as "no expiry check", so a config URL keeps
    # working until the user's config is regenerated or SECRET_KEY rotates.
    max_age = current_app.config["PROXY_TOKEN_MAX_AGE"]
    try:
        return _proxy_serializer().loads(token, max_age=max_age)
    except (BadSignature, SignatureExpired):
        return None


def _make_composition_token(user):
    if not hasattr(user, "id"):
        user = db.session.get(User, user)
    serializer = URLSafeTimedSerializer(_signing_keys(), salt=COMPOSITION_TOKEN_SALT)
    return serializer.dumps({"u": user.id, "v": user.token_version or 0})


def _make_chat_token(user, server_id):
    """Short-lived relay token for the web chat (chat.py), minted per request
    on the server and never sent to a browser or written into a config. It
    is accepted only by user_proxy_mcp_chat, which serves a server the user
    is permitted to use even when it is not in their selection - a chat
    preset must not rewrite what their other clients are configured with."""
    serializer = URLSafeTimedSerializer(_signing_keys(), salt=CHAT_TOKEN_SALT)
    return serializer.dumps({"u": user.id, "s": server_id, "v": user.token_version or 0})


def _parse_chat_token(token):
    serializer = URLSafeTimedSerializer(_signing_keys(), salt=CHAT_TOKEN_SALT)
    try:
        return serializer.loads(token, max_age=int(current_app.config.get("CHAT_TOKEN_MAX_AGE", 600)))
    except (BadSignature, SignatureExpired):
        return None


def _chat_relay_url(user, server_id):
    return _external_proxy_url("catalog.user_proxy_mcp_chat", token=_make_chat_token(user, server_id), server_id=server_id)


def settle_relay_url(user, server_id):
    """The chat relay for mcp_billing.settle: works whether or not the user may
    use the web chat."""
    serializer = URLSafeTimedSerializer(_signing_keys(), salt=CHAT_TOKEN_SALT)
    token = serializer.dumps({"u": user.id, "s": server_id, "v": user.token_version or 0, "b": 1})
    return _external_proxy_url("catalog.user_proxy_mcp_chat", token=token, server_id=server_id)


def _available_servers(user):
    """Every enabled server `user` is permitted to use, selected or not."""
    allowed = _allowed_enabled_server_ids(user.id)
    if not allowed:
        return []
    return McpServer.query.filter(McpServer.id.in_(allowed)).order_by(McpServer.label, McpServer.name).all()


def _parse_composition_token(token):
    max_age = current_app.config["PROXY_TOKEN_MAX_AGE"]
    serializer = URLSafeTimedSerializer(_signing_keys(), salt=COMPOSITION_TOKEN_SALT)
    try:
        return serializer.loads(token, max_age=max_age)
    except (BadSignature, SignatureExpired):
        return None


# Safe deployment default; individual slow servers can override it in their
# server registration.
_PROXY_REQUEST_TIMEOUT = 10  # seconds
_PROXY_STREAM_IDLE_TIMEOUT = 60
# A stream that carries nothing but keep-alive comments never trips the idle
# timeout above, yet it holds a gunicorn thread all along (vitex#414).
# MCP_PROXY_STREAM_SILENCE_TIMEOUT overrides it; a server's own longer request
# timeout wins, so a slow tool call is not cut off before its answer.
_PROXY_STREAM_SILENCE_TIMEOUT = float(os.environ.get("MCP_PROXY_STREAM_SILENCE_TIMEOUT", "300"))
# Stateless MCP's request for a stream of change notifications. It lasts for as
# long as the client lives, so a handful of clients would take every thread.
_REFUSED_METHODS = frozenset({"subscriptions/listen"})
_JSONRPC_METHOD_NOT_FOUND = -32601
# A buffered (non-SSE) answer is read into memory before it is passed on. The
# timeout bounds how long a backend may take, not how much it may send: without
# a cap one hostile or broken backend could make a worker hold gigabytes
# (docs/AUDIT-2026-11.md B-14). PROXY_MAX_RESPONSE_BYTES overrides it.
_PROXY_MAX_RESPONSE_BYTES = 16 * 1024 * 1024


def _finite_positive(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def user_request_timeout_max():
    """Largest request timeout a user may set for himself (seconds)."""
    return _finite_positive(current_app.config.get("MCP_PROXY_USER_REQUEST_TIMEOUT_MAX")) or 900.0


def user_request_timeout(server, user):
    """The user's own request timeout for `server`, capped, or None."""
    user_id = getattr(user, "id", None)
    if server is None or user_id is None or getattr(server, "id", None) is None:
        return None
    row = db.session.get(UserServerPreference, (user_id, server.id))
    value = _finite_positive(row.request_timeout) if row is not None else None
    if value is None:
        return None
    return min(value, user_request_timeout_max())


def parse_user_request_timeout(raw):
    """A user's timeout as typed or sent: seconds above 0 and at most
    user_request_timeout_max(). ValueError otherwise - never silently cut."""
    if isinstance(raw, str):
        raw = raw.strip().replace(",", ".")
    try:
        value = None if isinstance(raw, bool) else _finite_positive(raw)
    except OverflowError:
        value = None
    limit = user_request_timeout_max()
    if value is None or value > limit:
        raise ValueError(
            _("Request timeout must be a number of seconds greater than 0 and at most %(max)s.", max=f"{limit:g}")
        )
    return value


def set_user_request_timeout(user, server, value):
    """Store `value` (parse_user_request_timeout) as the user's own timeout for
    `server`; None inherits again. The caller commits."""
    row = db.session.get(UserServerPreference, (user.id, server.id))
    if value is None:
        if row is not None:
            db.session.delete(row)
        return
    if row is None:
        row = UserServerPreference(user_id=user.id, server_id=server.id)
        db.session.add(row)
    row.request_timeout = value


def request_timeout_info(server, user):
    """The user's value, what applies to their requests to `server`, where
    that comes from and how high they may go."""
    row = db.session.get(UserServerPreference, (user.id, server.id))
    if user_request_timeout(server, user) is not None:
        source = "user"
    elif _finite_positive(server.request_timeout) is not None:
        source = "server"
    else:
        source = "default"
    return {
        "server_id": server.id,
        "request_timeout": row.request_timeout if row is not None else None,
        "effective": _proxy_request_timeout(server, user),
        "source": source,
        "maximum": user_request_timeout_max(),
    }


def _proxy_request_timeout(server=None, user=None):
    """Effective MCP request timeout for one server.

    The user's own value (server page) wins, then the server-specific value
    an administrator set; NULL preserves the deployment default.
    """
    personal = user_request_timeout(server, user)
    if personal is not None:
        return personal
    raw = getattr(server, "request_timeout", None)
    try:
        if raw is not None and math.isfinite(float(raw)) and float(raw) > 0:
            return float(raw)
    except (TypeError, ValueError):
        logger.warning(
            "MCP server %s has an invalid request timeout; using deployment default",
            getattr(server, "name", "?"),
        )
    configured = current_app.config.get("MCP_PROXY_REQUEST_TIMEOUT", _PROXY_REQUEST_TIMEOUT)
    try:
        return (
            float(configured)
            if math.isfinite(float(configured)) and float(configured) > 0
            else _PROXY_REQUEST_TIMEOUT
        )
    except (TypeError, ValueError):
        return _PROXY_REQUEST_TIMEOUT


# Seconds by which each of the waits chained behind the aggregate outlasts
# the one inside it
_AGGREGATE_MARGIN = 5


def _has_own_timeout(server, user):
    """Whether a value set for this server (by an administrator or by the
    user) replaces the deployment default."""
    return (
        _finite_positive(getattr(server, "request_timeout", None)) is not None
        or user_request_timeout(server, user) is not None
    )


def _relay_timeout(server, user, aggregate=False):
    """What the single-server relay waits. Called by the aggregate and with no
    value of its own it waits nearly as long as the aggregate does, not the
    shorter default of a direct client."""
    timeout = _proxy_request_timeout(server, user)
    if aggregate and not _has_own_timeout(server, user):
        return max(timeout, composition_proxy.configured_backend_timeout() - _AGGREGATE_MARGIN)
    return timeout


def _composition_request_timeout(server, user=None):
    """What the aggregate waits for one backend: always longer than the relay
    it calls it through."""
    longer = _relay_timeout(server, user, aggregate=True) + _AGGREGATE_MARGIN
    if _has_own_timeout(server, user):
        return longer
    return max(composition_proxy.configured_backend_timeout(), longer)


def _composition_list_timeout(server, user):
    """What the aggregate waits for one backend's listing. The server's value
    or the default: a user's longer value is for his calls, a shorter one
    applies here too."""
    return min(_composition_request_timeout(server), _composition_request_timeout(server, user))


def _composition_relay_timeout(servers, user):
    """What the relay in front of the aggregate waits. A server with a value of
    its own also gets room for a cold start before its call."""
    return max(
        _composition_request_timeout(server, user)
        + (composition_proxy.configured_backend_timeout() if _has_own_timeout(server, user) else _AGGREGATE_MARGIN)
        for server in servers
    )


class _UpstreamTooLarge(Exception):
    """The backend's answer is larger than the relay is willing to buffer."""


def _jsonrpc_request_id(body):
    try:
        data = json.loads(body) if body else None
    except ValueError:
        return None
    return data.get("id") if isinstance(data, dict) else None


def _jsonrpc_error_response(request_id, message, status=502, code=-32000):
    payload = json.dumps(
        {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
    ).encode()
    return Response(payload, status=status, mimetype="application/json")


def _is_empty_tools_list(request_body, payload):
    """True when a `tools/list` request was answered successfully but with
    no tools at all. A fastmcp stdio proxy does exactly this when the
    wrapped backend crashes (the failure is only logged upstream), so it is
    worth its own telemetry result and log line instead of a plain
    "success"."""
    if b"tools/list" not in request_body:
        return False
    try:
        data = health._parse_mcp_body(payload.decode("utf-8", errors="replace"))
    except ValueError:
        return False
    result = data.get("result") if isinstance(data, dict) else None
    return isinstance(result, dict) and result.get("tools") == []


# Only protocol headers cross the relay (docs/AUDIT-2026-11.md A-08). The
# caller's own Authorization/Cookie/X-Forwarded-* must never reach a backend -
# the MCP spec forbids a server to "accept or transit" tokens that were not
# issued for it, and a backend operator would otherwise collect valid mcprack
# tokens. The backend's own credential is injected from the server's
# configuration instead (extra_headers).
_FORWARDED_REQUEST_HEADERS = frozenset(
    {"accept", "content-type", "mcp-session-id", "mcp-protocol-version", "mcp-method", "mcp-name", "last-event-id"}
)
# Stateless MCP (2026-07-28) mirrors selected tool arguments into these.
MCP_PARAM_HEADER_PREFIX = "mcp-param-"
# Same on the way back: no Set-Cookie, WWW-Authenticate (it would start an
# OAuth dance against the backend's authorization server), CORS, CSP, HSTS or
# redirects from a backend into mcprack's own origin.
_FORWARDED_RESPONSE_HEADERS = frozenset(
    {"content-type", "mcp-session-id", "mcp-protocol-version", "cache-control", "retry-after", "content-encoding"}
)


def _jsonrpc_method(body):
    try:
        data = json.loads(body) if body else None
    except ValueError:
        return None
    method = data.get("method") if isinstance(data, dict) else None
    if method is None and isinstance(data, dict) and ("result" in data or "error" in data):
        return "(response)"
    if not isinstance(method, str):
        return None
    # client-controlled text going into a log line: no line breaks, bounded
    return re.sub(r"[^A-Za-z0-9_/.:-]", "?", method[:64]) or None


def _short_log_text(text, limit=300):
    return "".join(ch if ch.isprintable() else "?" for ch in str(text))[:limit]


def _log_relay_failure(server_name, body, status=None, reason=None):
    """One line per failed backend request: server, user, JSON-RPC method and
    HTTP status or cause. Never the URL (it may carry a path token) and never
    headers. A 400/404 is usually a session the backend no longer knows - the
    client re-initializes - so it is logged at INFO (vitex#218)."""
    level = logging.INFO if status in (400, 404) else logging.WARNING
    logger.log(
        level,
        "MCP relay to '%s' failed for user %s (%s): %s",
        server_name,
        getattr(g, "mcprack_relay_user_id", "?"),
        _jsonrpc_method(body) or "?",
        f"HTTP {status}" if status is not None else _short_log_text(reason),
    )


class _SseLines:
    """Tells events from keep-alive comments in a stream cut at any byte."""

    def __init__(self):
        self._at_line_start = True
        self._ignored = False

    def carry_event(self, chunk):
        found = False
        for line in chunk.splitlines(keepends=True):
            if self._at_line_start:
                # a comment, or the blank line that ends a comment or an event
                self._ignored = line.startswith((b":", b"\r", b"\n"))
            found = found or not self._ignored
            self._at_line_start = line.endswith((b"\r", b"\n"))
        return found


def _stream_silence_limit(conn):
    timeout = getattr(conn, "timeout", None)
    if not isinstance(timeout, (int, float)):
        timeout = 0
    return max(_PROXY_STREAM_SILENCE_TIMEOUT, timeout)


# Why the relay has no answer from a backend. An attribute of the Response
# object only: it is never a header or part of the body.
_RELAY_FAILURE = "mcprack_relay_failure"
_NOT_CONNECTED = "not_connected"  # nothing was sent
_TIMED_OUT = "timed_out"
_DROPPED = "dropped"  # the request, or part of it, may have arrived
_TOO_LARGE = "too_large"
_ANSWERED = "answered"  # the backend's own response, whatever its status

# Methods a backend may get twice without changing anything
_REPEATABLE_METHODS = frozenset({
    "initialize", "ping", "tools/list", "prompts/list", "resources/list", "resources/templates/list",
})


def _relay_failure(response, reason):
    setattr(response, _RELAY_FAILURE, reason)
    return response


def _may_repeat_relay(response, body):
    """Whether a 502 of the relay allows sending the request again. A response
    without a reason counts as dropped: what arrived is unknown."""
    reason = getattr(response, _RELAY_FAILURE, _DROPPED)
    if reason == _NOT_CONNECTED:
        return True
    return reason == _DROPPED and request.method == "POST" and _jsonrpc_method(body) in _REPEATABLE_METHODS


def _relay_request(conn, path, extra_headers=None, server_name=None, transport="http"):
    """Forward the current Flask request onto an already-open http.client
    connection at `path`, and translate the upstream response (or a
    connection failure) back into a Flask Response. Shared by both proxy
    styles below - a per-user spawned stdio backend (always local to this
    mcprack host, 127.0.0.1:<ephemeral port>) and a fixed network backend
    (mcp_rack's shared fastmcp proxy - which may run on an entirely
    different host than mcprack itself - or a genuinely network-native MCP
    server) - so both get the same timeout, header-stripping, and telemetry
    handling."""
    body = request.get_data()
    method = _jsonrpc_method(body)
    if method in _REFUSED_METHODS:
        conn.close()
        # 404 with -32601 is how the transport says "no such method here"
        return _jsonrpc_error_response(
            _jsonrpc_request_id(body), "Method not found", status=404, code=_JSONRPC_METHOD_NOT_FOUND
        )
    headers = {
        key: value
        for key, value in request.headers.items()
        if key.lower() in _FORWARDED_REQUEST_HEADERS or key.lower().startswith(MCP_PARAM_HEADER_PREFIX)
    }
    if extra_headers:
        # replace, case-insensitively, anything the caller sent under that name
        injected = {name.lower() for name in extra_headers}
        headers = {k: v for k, v in headers.items() if k.lower() not in injected}
        headers.update(extra_headers)

    start_time = time.monotonic()
    streaming = False
    connected = False
    with telemetry.span(
        "mcp.server.call", {"server_name": server_name, "transport": transport}
    ) as current_span:
        try:
            # apart from the request, so a refused connection is told apart
            # from one that broke with the request on its way
            conn.connect()
            connected = True
            conn.request(request.method, path, body=body, headers=headers)
            upstream = conn.getresponse()
            content_type = upstream.getheader("Content-Type")
            is_sse = isinstance(content_type, str) and content_type.split(";", 1)[0].strip().lower() == "text/event-stream"
            if is_sse:
                if conn.sock is not None:
                    conn.sock.settimeout(_PROXY_STREAM_IDLE_TIMEOUT)

                silence_limit = _stream_silence_limit(conn)
                user_id = getattr(g, "mcprack_relay_user_id", "?")  # the generator has no request context

                billing = g.get("mcprack_billing") if method == "tools/call" else None
                app = current_app._get_current_object()

                def stream_response():
                    seen = bytearray()
                    lines = _SseLines()
                    last_event = time.monotonic()
                    try:
                        while True:
                            chunk = upstream.read1(65536)
                            if not chunk:
                                break
                            if billing and len(seen) < _PROXY_MAX_RESPONSE_BYTES:
                                seen.extend(chunk)
                            yield chunk
                            if lines.carry_event(chunk):
                                last_event = time.monotonic()
                            elif time.monotonic() - last_event >= silence_limit:
                                logger.warning(
                                    "MCP stream for '%s' closed for user %s (%s): no event for %.0f s",
                                    server_name, user_id, method or "?", silence_limit,
                                )
                                break
                    except (OSError, http.client.HTTPException):
                        logger.warning("MCP stream for '%s' disconnected", server_name)
                    finally:
                        conn.close()
                        if billing:
                            with app.app_context():
                                mcp_billing.observe(bytes(seen), *billing)

                payload = b""
                response = Response(stream_response(), status=upstream.status)
                response.call_on_close(conn.close)
                streaming = True
            else:
                limit = int(current_app.config.get("PROXY_MAX_RESPONSE_BYTES", _PROXY_MAX_RESPONSE_BYTES))
                declared = upstream.getheader("Content-Length")
                if isinstance(declared, str) and declared.isdigit() and int(declared) > limit:
                    raise _UpstreamTooLarge  # refused before a byte of it is read
                payload = upstream.read(limit + 1)
                if len(payload) > limit:
                    raise _UpstreamTooLarge
                response = Response(payload, status=upstream.status)
                if method == "tools/call" and g.get("mcprack_billing"):
                    mcp_billing.observe(payload, *g.mcprack_billing)

            for key, value in upstream.getheaders():
                key_lower = key.lower()
                if key_lower not in _FORWARDED_RESPONSE_HEADERS:
                    continue  # allowlist, not a blocklist (A-08): Set-Cookie, WWW-Authenticate, CORS, CSP ... stop here
                if is_sse and key_lower == "content-length":
                    continue  # a stream has no length; Content-Length is not in the allowlist anyway
                response.headers[key] = value
            if is_sse:
                response.headers["X-Accel-Buffering"] = "no"  # ours, not the backend's: tell the proxy not to buffer

            result = "success" if upstream.status < 400 else "error"
            if result == "error":
                _log_relay_failure(server_name, body, status=upstream.status)
            if result == "success" and _is_empty_tools_list(body, payload):
                result = "empty_tools"
                logger.warning(
                    "MCP server '%s' answered tools/list with no tools - its backend is "
                    "probably failing to start",
                    server_name,
                )
            telemetry.record_mcp_server_call(
                server_name, transport, result, time.monotonic() - start_time
            )
            if current_span is not None:
                current_span.set_attribute("mcp.result", result)
            return _relay_failure(response, _ANSWERED)
        except _UpstreamTooLarge:
            telemetry.record_mcp_server_call(
                server_name, transport, "error", time.monotonic() - start_time
            )
            if current_span is not None:
                current_span.set_attribute("mcp.result", "error")
            logger.warning("MCP server '%s' answered with more than the relay's size limit", server_name)
            return _relay_failure(_jsonrpc_error_response(
                _jsonrpc_request_id(body),
                "Upstream MCP server's answer is larger than this relay will pass on.",
            ), _TOO_LARGE)
        except (socket.timeout, OSError, http.client.HTTPException) as exc:
            _log_relay_failure(server_name, body, reason=f"no answer within {_seconds(conn)}: {type(exc).__name__}: {exc}")
            telemetry.record_mcp_server_call(
                server_name, transport, "error", time.monotonic() - start_time
            )
            if current_span is not None:
                current_span.set_attribute("mcp.result", "error")
            # socket.timeout is not yet TimeoutError on Python 3.9
            if isinstance(exc, (socket.timeout, TimeoutError)):
                reason = _TIMED_OUT
            else:
                reason = _DROPPED if connected else _NOT_CONNECTED
            return _relay_failure(_jsonrpc_error_response(
                _jsonrpc_request_id(body),
                f"Upstream MCP server did not respond within {_seconds(conn)}: {exc}",
            ), reason)
        finally:
            if not streaming:
                conn.close()


def _seconds(conn):
    timeout = getattr(conn, "timeout", None)
    if not isinstance(timeout, (int, float)):
        timeout = _proxy_request_timeout()
    return f"{timeout:g}s"


def _forward_to_user_proxy(port, server_name=None, timeout=None):
    conn = http.client.HTTPConnection(
        "127.0.0.1", port, timeout=timeout or _proxy_request_timeout()
    )
    return _relay_request(conn, "/mcp", server_name=server_name, transport="stdio")


def _forward_to_backend_url(url, env, server, user=None, aggregate=False):
    """Relay to a server that already has a fixed network `url` of its own -
    either a genuinely network-native MCP server, or one of mcp_rack's
    shared fastmcp proxies (see spojeitisac/roles/mcp_rack), which is very
    often NOT on this same host - mcprack only needs network reachability
    to it, not colocation. Unlike the per-user spawn path above, there's no
    per-user process to manage: we just open a connection to `url`'s own
    host:port for each request. Any configured auth header is injected
    here, server-side, from `env` - never handed to the end user, same
    rationale as the per-user proxy path above (see
    _build_client_config_json's docstring)."""
    # The registration form refuses link-local / metadata destinations, but a
    # server saved before that check existed (or edited in the database) is
    # still a stored URL. Check the destination again at the moment it is used.
    refusals = endpoint_policy.destination_errors(url)
    if refusals:
        logger.error("Refusing to relay server %s: %s", server.name, "; ".join(refusals))
        return _jsonrpc_error_response(
            None, f"Server '{server.name}' points at a backend address that is not allowed. Ask an administrator."
        )

    parts = urlsplit(url)
    scheme = parts.scheme or "http"
    host = parts.hostname
    port = parts.port or (443 if scheme == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"

    extra_headers = {}
    header_name = server.auth_header_name
    auth_key = server.auth_env_key
    if header_name and auth_key and env.get(auth_key):
        extra_headers[header_name] = env[auth_key]

    conn_cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(host, port, timeout=_relay_timeout(server, user, aggregate))
    return _relay_request(
        conn, path, extra_headers=extra_headers, server_name=server.name, transport=server.transport
    )


def _allowed_enabled_server_ids(user_id):
    enabled = McpServer.query.filter_by(enabled=True).all()
    allowed = _allowed_catalog_ids(user_id, {s.id for s in enabled if s.parent_id is None})
    # A private instance belongs to its owner and follows the parent's ACL.
    return allowed | {s.id for s in enabled if s.owner_user_id == user_id and s.parent_id in allowed}


def _allowed_catalog_ids(user_id, enabled_ids):
    """The ACL over ordinary servers; `enabled_ids` are the candidates."""
    from flask import current_app

    permission_rows = UserServerPermission.query.filter_by(user_id=user_id).all()
    if _is_admin_user(user_id):
        # Administrators may use every server without an explicit row (a server
        # registered after their ACL was written would otherwise be a dead end:
        # they cannot request access); an explicit deny row still wins.
        denied = {row.server_id for row in permission_rows if not row.is_allowed}
        return enabled_ids - denied
    if not permission_rows:
        if current_app.config["STRICT_SERVER_PERMISSIONS"]:
            return set()
        return enabled_ids

    allowed = {row.server_id for row in permission_rows if row.is_allowed}
    return enabled_ids & allowed


def visible_servers_query(user_id):
    """Catalog servers plus the user's own instances - never somebody else's."""
    return McpServer.query.filter(
        db.or_(McpServer.parent_id.is_(None), McpServer.owner_user_id == user_id)
    )


def _visible_or_404(server):
    if server is None or (server.is_instance and server.owner_user_id != current_user.id):
        abort(404)
    return server


def _is_admin_user(user_id):
    user = db.session.get(User, user_id)
    return bool(user is not None and user.is_admin)


def _server_permission_allowed(user_id, server_id):
    # Must agree with _allowed_enabled_server_ids(): once a user has any
    # explicit ACL row, a server without a row is NOT allowed (otherwise the
    # detail page lets them subscribe to a server the list/aggregate hide).
    server = db.session.get(McpServer, server_id)
    if server is not None and server.parent_id is not None:
        return (
            server.owner_user_id == user_id
            and server.parent.enabled
            and _server_permission_allowed(user_id, server.parent_id)
        )
    permission = UserServerPermission.query.filter_by(user_id=user_id, server_id=server_id).first()
    if permission is not None:
        return bool(permission.is_allowed)
    if _is_admin_user(user_id):
        return True
    if UserServerPermission.query.filter_by(user_id=user_id).first() is not None:
        return False
    return not current_app.config["STRICT_SERVER_PERMISSIONS"]


def _group_cards(user, only_subscribed=True):
    """Server groups the user may use, enriched with member servers and URLs.

    only_subscribed=True (home page): only groups that contain at least one
    subscribed+permitted member, and only those members are listed. False
    shows every usable group (used elsewhere)."""
    from . import chat

    available = {server.id: server for server in _available_servers(user)}
    subscribed = {server.id for server in _selected_enabled_allowed_servers(user)}
    cards = []
    for group in chat._presets_payload(user):
        members = [available[sid] for sid in group["server_ids"] if sid in available]
        active = [server for server in members if server.id in subscribed]
        if only_subscribed and not active:
            continue
        shown = active if only_subscribed else members
        cards.append(
            {
                "id": group["id"],
                "name": group["name"],
                "url": _aggregate_relay_url(user, preset_id=group["id"]),
                "members": shown,
            }
        )
    return cards


@bp.route("/")
@login_required
def index():
    servers = sorted(
        _selected_enabled_allowed_servers(current_user), key=lambda s: (s.label or s.name).lower()
    )
    states = dashboard.server_states(current_user, servers)
    return render_template(
        "catalog.html",
        servers=servers,
        states=states,
        problems=[s for s in servers if states[s.id] in ("needs_config", "down")],
        decided=dashboard.decided_requests(current_user, set(states)),
        client_seen=dashboard.last_client_activity(current_user),
        group_cards=_group_cards(current_user, only_subscribed=True),
    )


_CLIENT_COOKIE = "mcprack_client"


def _reader_os():
    """"windows" or "linux" (macOS gets the Linux view): ?os= wins, otherwise
    the User-Agent - the choice works without JavaScript."""
    requested = request.args.get("os")
    if requested in ("linux", "windows"):
        return requested
    return "windows" if "Windows" in (request.user_agent.string or "") else "linux"


@bp.route("/client-config")
@login_required
def client_config():
    """Pick an AI client and get its configuration; ?app= selects the client,
    otherwise the last one picked here, otherwise the recommended one."""
    recommended = current_app.config.get("RECOMMENDED_AGENT") or "cline"
    apps = client_apps.apps(recommended)
    requested = request.args.get("app")
    selected = (
        client_apps.find(apps, requested)
        or client_apps.find(apps, request.cookies.get(_CLIENT_COOKIE))
        or client_apps.find(apps, recommended)
        or apps[0]
    )
    way = "manual" if request.args.get("way") == "manual" or not selected["sync_url"] else "auto"
    context, error_message = _client_view_context(selected["id"])
    base_url = external_url("catalog.index").rstrip("/")
    client_os = _reader_os()
    context = {
        **(context or {"client": selected["id"]}),
        "client_os": client_os,
        "sync_blocks": client_apps.sync_commands(selected["id"], base_url, client_os),
    }
    response = make_response(render_template(
        "client_config.html",
        apps=apps,
        app_info=selected,
        way=way,
        error_message=error_message,
        os_param=request.args.get("os") if request.args.get("os") in ("linux", "windows") else None,
        base_url=base_url,
        recommended_llm=recommended_llm(current_app.config),
        **context,
    ))
    if client_apps.find(apps, requested):
        response.set_cookie(
            _CLIENT_COOKIE, selected["id"], max_age=365 * 24 * 3600, path=request.path,
            httponly=True, samesite="Lax", secure=request.is_secure,
        )
    return response


@bp.route("/groups")
@login_required
def groups():
    """Overview of the server groups the user can see, with round member icons."""
    from . import chat  # lazily: chat imports this module

    available = {server.id: server for server in _available_servers(current_user)}
    subscribed = {server.id for server in _selected_enabled_allowed_servers(current_user)}
    overview = []
    for group in chat._presets_payload(current_user):
        members = [available[server_id] for server_id in group["server_ids"] if server_id in available]
        overview.append({**group, "members": members,
                         "inactive_ids": [s.id for s in members if s.id not in subscribed]})
    grouped = {server_id for group in overview for server_id in group["server_ids"]}
    return render_template(
        "groups.html",
        unassigned=[s for s in available.values() if s.id in subscribed and s.id not in grouped],
        has_subscriptions=bool(subscribed),
        groups=overview,
        groups_data=chat._presets_payload(current_user),
        servers=[
            {"id": s.id, "name": s.label or s.name, "icon": user_icons.url(s),
             "subscribed": s.id in subscribed}
            for s in available.values()
        ],
        chat_enabled=bool(current_user.chat_allowed and chat.chat_available()),
    )


@bp.route("/servers")
@login_required
def servers():
    group_ref = request.args.get("group", type=int)
    if group_ref:
        # old link: groups are edited on /groups now
        return redirect(url_for("catalog.groups", group=group_ref))
    available_servers = visible_servers_query(current_user.id).order_by(McpServer.category, McpServer.name).all()
    server_topics, server_purposes = {}, {}
    for server in available_servers:
        meta = server_info._meta(server)  # the manifest is read once per server
        server_topics[server.id] = server_info.topics(server, meta)
        server_purposes[server.id] = server_info.purpose(server, meta)
    available_topics = sorted({topic for topics in server_topics.values() for topic in topics})
    allowed_ids = _allowed_enabled_server_ids(current_user.id)
    # Raw selection (not intersected with allowed_ids): a stale subscription to
    # a server that is no longer usable must stay visible and removable.
    selected_ids = {
        row.server_id for row in UserServerSelection.query.filter_by(user_id=current_user.id).all()
    }
    override_ids = {
        row.server_id for row in UserServerOverride.query.filter_by(user_id=current_user.id).all()
    }
    requests = UserServerAccessRequest.query.filter_by(user_id=current_user.id).all()
    request_statuses = {item.server_id: item.status for item in requests}
    return render_template(
        "servers.html",
        servers=available_servers,
        server_topics=server_topics,
        server_purposes=server_purposes,
        available_topics=available_topics,
        allowed_ids=allowed_ids,
        selected_ids=selected_ids,
        override_ids=override_ids,
        request_statuses=request_statuses,
    )


@bp.route("/server/<uuid:server_uuid>/subscription", methods=["POST"])
@login_required
def server_subscription(server_uuid):
    server = _visible_or_404(McpServer.query.filter_by(uuid=str(server_uuid)).first())
    selection = UserServerSelection.query.filter_by(
        user_id=current_user.id, server_id=server.id
    ).first()
    action = request.form.get("action")

    if action == "subscribe":
        if not server.enabled or not _server_permission_allowed(current_user.id, server.id):
            abort(403)
        if selection is None:
            db.session.add(UserServerSelection(user_id=current_user.id, server_id=server.id))
    elif action == "unsubscribe":
        if selection is not None:
            db.session.delete(selection)
    else:
        abort(400)

    db.session.commit()
    if request.accept_mimetypes.best == "application/json":
        return jsonify({"subscribed": action == "subscribe", "server": server.label})
    if action == "subscribe":
        flash(_("Subscribed to %(server)s.", server=server.label), "success")
    else:
        flash(_("Unsubscribed from %(server)s.", server=server.label), "success")
    return redirect(url_for("catalog.server_page", server_uuid=server.uuid))


@bp.route("/server/<uuid:server_uuid>/timeout", methods=["POST"])
@login_required
def server_timeout(server_uuid):
    """Save or clear the user's own request timeout for one server."""
    server = _visible_or_404(McpServer.query.filter_by(uuid=str(server_uuid)).first())
    if not _server_permission_allowed(current_user.id, server.id):
        abort(403)
    if request.form.get("action") == "reset":
        set_user_request_timeout(current_user, server, None)
        flash(_("The request timeout for %(server)s is inherited again.", server=server.label), "success")
    else:
        try:
            value = parse_user_request_timeout(request.form.get("request_timeout") or "")
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("catalog.server_page", server_uuid=server.uuid))
        set_user_request_timeout(current_user, server, value)
        flash(
            _("Requests to %(server)s will wait up to %(seconds)s s.", server=server.label, seconds=f"{value:g}"),
            "success",
        )
    db.session.commit()
    return redirect(url_for("catalog.server_page", server_uuid=server.uuid))


@bp.route("/server/<uuid:server_uuid>")
@login_required
def server_page(server_uuid):
    """Public page of one kind of MCP server: what it does, who wrote it,
    where the project lives and which parameters it takes. Addressed by the
    server's UUID, which survives renaming. Every logged-in user can see its
    public metadata and access state; only admins see operational details."""
    server = McpServer.query.filter_by(uuid=str(server_uuid)).first()
    if server is None:
        # The UUID may be the one a project declares, not yet adopted by this
        # instance: try adopting it for servers that have a manifest.
        for candidate in McpServer.query.all():
            if server_info.sync_uuid(candidate) and candidate.uuid == str(server_uuid):
                server = candidate
                break
    _visible_or_404(server)

    permission_allowed = _server_permission_allowed(current_user.id, server.id)
    selected = server.id in {
        row.server_id for row in UserServerSelection.query.filter_by(user_id=current_user.id).all()
    }
    request_row = UserServerAccessRequest.query.filter_by(
        user_id=current_user.id, server_id=server.id
    ).first()
    admin_configured = bool(server.command or server.url)
    configured = admin_configured
    has_user_override = False
    try:
        admin_env = secret_store.resolve_server_env(server)
        admin_configured = admin_configured and all(
            admin_env.get(key) for key in server.required_env_keys
        )
        configured = admin_configured
    except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
        admin_configured = configured = None
        logger.warning(
            "Could not determine administrator configuration readiness for server %s: %s",
            server.name, exc,
        )

    if permission_allowed:
        try:
            user_non_secret, user_secret = secret_store.load_user_override(server, current_user)
            user_values, _dropped = env_policy.strip_denied({**user_secret, **user_non_secret})
            has_user_override = bool(user_values)
        except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
            has_user_override = configured = None
            logger.warning(
                "Could not determine user configuration overrides for server %s: %s",
                server.name, exc,
            )
        if has_user_override:
            try:
                env = secret_store.resolve_server_env(server, user=current_user)
                configured = bool(server.command or server.url) and all(
                    env.get(key) for key in server.required_env_keys
                )
            except (vaultwarden.VaultwardenError, secret_store.SecretStoreError):
                configured = None
                logger.warning("Could not determine configuration readiness for server %s", server.name)

    relay_url = None
    if server.enabled and permission_allowed and selected:
        relay_url = _proxy_relay_url(current_user, server)

    server_info.sync_uuid(server)
    subscribers = []
    if current_user.is_admin:
        subscribers = (
            User.query.join(UserServerSelection, User.id == UserServerSelection.user_id)
            .filter(UserServerSelection.server_id == server.id)
            .order_by(User.username.asc())
            .all()
        )
    from . import chat  # lazily: chat imports this module

    usable = server.enabled and permission_allowed and selected
    chat_models = chat.local_models() if usable and configured is not False else []
    return render_template(
        "server_page.html",
        server_groups=chat.groups_with(current_user, server.id),
        can_add_group=usable,
        test_chat_models=chat_models,
        server=server,
        info=server_info.describe(server),
        show_package_icon=_shows_package_icon(server),
        permission_allowed=permission_allowed,
        selected=selected,
        configured=configured,
        admin_configured=admin_configured,
        has_user_override=has_user_override,
        relay_url=relay_url,
        access_request_status=request_row.status if request_row else None,
        user_timeout=user_request_timeout(server, current_user),
        effective_timeout=_proxy_request_timeout(server, current_user),
        user_timeout_max=user_request_timeout_max(),
        can_request_access=(
            not server.is_instance and not current_user.is_admin and server.enabled and not permission_allowed
        ),
        can_create_instance=permission_allowed and server_instances.can_create(server),
        instances=server_instances.owned(current_user, server),
        has_own_icon=db.session.get(UserServerIcon, (current_user.id, server.id)) is not None,
        icon_max_kb=user_icons.MAX_BYTES // 1024,
        subscribers=subscribers,
    )


@bp.route("/servers/<int:server_id>/request-access", methods=["POST"])
@login_required
def request_server_access(server_id):
    server = _visible_or_404(db.session.get(McpServer, server_id))
    if server.is_instance or current_user.is_admin or not server.enabled or _server_permission_allowed(current_user.id, server.id):
        abort(404)

    access_request = db.session.get(UserServerAccessRequest, (current_user.id, server.id))
    if access_request is None:
        access_request = UserServerAccessRequest(user_id=current_user.id, server_id=server.id)
        db.session.add(access_request)
    elif access_request.status != "pending":
        access_request.status = "pending"
        access_request.requested_at = datetime.now(timezone.utc)
        access_request.resolved_at = None
        access_request.resolved_by_id = None

    db.session.commit()
    flash(_("Your access request was sent to the administrators."), "success")
    return redirect(url_for("catalog.server_page", server_uuid=server.uuid))


def _shows_package_icon(server):
    """Whether the package icon is worth showing next to the main one: only
    when the server has a service logo of its own and a package icon too."""
    kind_server = server.parent if server.is_instance else server
    return all(
        appstream_icons.is_safe_icon_path(path)
        for path in (
            server_info.service_icon_path(kind_server),
            appstream_icons.resolve_server_icon_path(kind_server),
        )
    )


@bp.route("/icon/server/<int:server_id>")
@login_required
def server_icon(server_id):
    server = _visible_or_404(db.session.get(McpServer, server_id))
    # "service" (default): the user's own icon, else the logo of the service,
    # else the package icon. "package": the icon of the MCP server package only.
    package_only = request.args.get("kind") == "package"
    own = None if package_only else user_icons.resolve(current_user, server)
    if own is not None:
        response = make_response(own.data)
        response.mimetype = own.mimetype
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "private, max-age=3600"
        response.headers["Content-Disposition"] = "inline"
        if own.mimetype == user_icons.SVG:
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'unsafe-inline'; sandbox"
            )
        response.set_etag(own.sha256)
        return response.make_conditional(request)
    kind_server = server.parent if server.is_instance else server
    icon_path = None if package_only else server_info.service_icon_path(kind_server)
    if not (icon_path and appstream_icons.is_safe_icon_path(icon_path)):
        icon_path = appstream_icons.resolve_server_icon_path(kind_server)
    if not appstream_icons.is_safe_icon_path(icon_path):
        return redirect(url_for("static", filename="mcprack-app-icon.svg"))
    return send_file(icon_path)


def _page_server(server_uuid):
    """The server a form on its page acts on, for a user who may use it."""
    server = _visible_or_404(McpServer.query.filter_by(uuid=str(server_uuid)).first())
    if not _server_permission_allowed(current_user.id, server.id):
        abort(403)
    return server


def _back_to(server):
    return redirect(url_for("catalog.server_page", server_uuid=server.uuid))


def _browser_session_only():
    """403 for a bearer token: it could read the CSRF token off the page, and
    neither of the two forms below checks its scopes."""
    if getattr(g, "api_token", None) is not None:
        abort(403)


@bp.route("/server/<uuid:server_uuid>/group", methods=["POST"])
@login_required
def server_group_create(server_uuid):
    """A new private group holding this server (the form on its page)."""
    from . import chat  # lazily: chat imports this module

    _browser_session_only()
    server = _page_server(server_uuid)
    try:
        group = chat.create_group(current_user, request.form.get("name", ""), [server.id])
    except chat.ChatError as exc:
        flash(str(exc), "error")
    else:
        flash(_("Group \"%(name)s\" was created.", name=group.name), "success")
    return _back_to(server)


@bp.route("/server/<uuid:server_uuid>/test-chat", methods=["POST"])
@login_required
def server_test_chat(server_uuid):
    """Open a new chat with a local model and only this server, which starts
    by asking the model to prove it can call the server's tools."""
    from . import chat  # lazily: chat imports this module

    _browser_session_only()
    server = _page_server(server_uuid)
    models = [view["id"] for view in chat.local_models()]
    model = request.form.get("model") or (models[0] if models else "")
    if model not in models or server.id not in {s.id for s in _selected_enabled_allowed_servers(current_user)}:
        abort(404)
    session[chat.DIAGNOSIS_SESSION_KEY] = server.id
    return redirect(url_for("chat.index", model=model, new=1, diagnose=1))


@bp.route("/server/<uuid:server_uuid>/icon", methods=["POST"])
@login_required
def server_icon_upload(server_uuid):
    server = _page_server(server_uuid)
    upload = request.files.get("icon")
    try:
        user_icons.save(current_user, server, upload.stream.read(user_icons.MAX_BYTES + 1) if upload else b"")
    except user_icons.IconError as exc:
        flash(str(exc), "error")
        return _back_to(server)
    db.session.commit()
    flash(_("Your icon was saved."), "success")
    return _back_to(server)


@bp.route("/server/<uuid:server_uuid>/icon/delete", methods=["POST"])
@login_required
def server_icon_delete(server_uuid):
    server = _page_server(server_uuid)
    user_icons.reset(current_user, server)
    db.session.commit()
    flash(_("The default icon is used again."), "success")
    return _back_to(server)


@bp.route("/server/<uuid:server_uuid>/instances", methods=["POST"])
@login_required
def instance_create(server_uuid):
    parent = _page_server(server_uuid)
    try:
        instance = server_instances.create(
            parent, current_user, request.form.get("short_name"), request.form.get("label")
        )
    except server_instances.InstanceError as exc:
        flash(str(exc), "error")
        return _back_to(parent)
    db.session.commit()
    audit.log_audit_event(
        "admin_change", "success", user=current_user, server=instance, error_message="private instance created"
    )
    flash(_("Instance %(server)s created. Fill in its configuration.", server=instance.label), "success")
    return redirect(url_for("catalog.override", server_id=instance.id))


def _own_instance(server_uuid):
    """The caller's instance. Renaming or deleting it stays possible after the
    access to the parent was withdrawn."""
    server = _visible_or_404(McpServer.query.filter_by(uuid=str(server_uuid)).first())
    if not server.is_instance:
        abort(404)
    return server


@bp.route("/server/<uuid:server_uuid>/rename", methods=["POST"])
@login_required
def instance_rename(server_uuid):
    instance = _own_instance(server_uuid)
    try:
        server_instances.rename(instance, request.form.get("label"))
    except server_instances.InstanceError as exc:
        flash(str(exc), "error")
        return _back_to(instance)
    db.session.commit()
    flash(_("Instance renamed."), "success")
    return _back_to(instance)


@bp.route("/server/<uuid:server_uuid>/delete", methods=["POST"])
@login_required
def instance_delete(server_uuid):
    instance = _own_instance(server_uuid)
    parent, name, label = instance.parent, instance.name, instance.label
    server_instances.delete(instance)
    audit.log_audit_event(
        "admin_change", "success", user=current_user, server_name=name, error_message="private instance deleted"
    )
    flash(_("Instance %(server)s deleted.", server=label), "success")
    return _back_to(parent)


def _external_proxy_url(endpoint, **kwargs):
    """Absolute URL for a relay endpoint, preferring PUBLIC_BASE_URL over
    whatever the request happens to carry. Behind a reverse proxy the
    request's own host and scheme are the internal ones, so a config
    generated from them points clients at an address they cannot reach."""
    return external_url(endpoint, **kwargs)


def _proxy_relay_url(user, server):
    """Per-user MCP relay URL for `server`. When OAuth is enabled the
    path token is omitted — clients authenticate with Authorization:
    Bearer instead (OAuth access token or an ApiToken with proxy:access).
    Path-token URLs remain valid either way for clients that still embed
    them."""
    if current_app.config.get("OAUTH_ENABLED"):
        return _external_proxy_url(
            "catalog.user_proxy_mcp_oauth",
            server_id=server.id,
        )
    token = _make_proxy_token(user, server.id)
    return _external_proxy_url(
        "catalog.user_proxy_mcp",
        token=token,
        server_id=server.id,
    )


def _signed_proxy_relay_url(user, server, aggregate=False):
    token = _make_proxy_token(user, server.id, aggregate=aggregate)
    return _external_proxy_url("catalog.user_proxy_mcp", token=token, server_id=server.id)


def _resolve_bearer_proxy_user():
    """Authenticate an MCP proxy request from Authorization: Bearer.

    Accepts either an OAuth access token minted by /oauth/token (scope
    ``mcp``) or a personal ApiToken that allows ``proxy:access`` (or is
    unrestricted). Returns the User, or None when the header is missing
    / invalid — callers decide between 401 (OAuth challenge) and 403."""
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None
    raw = auth_header[len("Bearer ") :].strip()
    if not raw:
        return None

    if current_app.config.get("OAUTH_ENABLED"):
        from . import oauth

        user = oauth.resolve_oauth_bearer_user(raw)
        if user is not None:
            return user

    token_hash = hashlib.sha256(raw.encode()).hexdigest()
    token = ApiToken.query.filter_by(token_hash=token_hash).first()
    if token is None or token.is_revoked or token.is_expired:
        return None
    if not token.allows_any(("proxy:access",)):
        return None
    user = db.session.get(User, token.user_id)
    if user is None or not user.is_active:
        return None
    token.last_used_at = datetime.now(timezone.utc)
    db.session.commit()
    return user


_MAX_CLIENT_ERROR_CHARS = 500
# Gateway/API keys have a recognisable shape; masking them by shape as well
# as by value catches a key that was resolved after the env snapshot was
# taken (the per-user macro is expanded at spawn time).
_TOKEN_SHAPE = re.compile(r"mcpk_[A-Za-z0-9_-]{16,}")


def _redact_env_values(text, env):
    """Masks every configured value in `text`. A UserProxyError carries the
    tail of the spawned server's own log, and an MCP server that logs its
    connection string or an auth failure puts the credential we injected
    straight into it - the relay answer goes back to the end user's client,
    so it must not become a credential read-back channel."""
    for value in sorted((v for v in (env or {}).values() if v and len(str(v)) > 3), key=len, reverse=True):
        text = text.replace(str(value), "***")
    return _TOKEN_SHAPE.sub("***", text)


def _serve_user_proxy_mcp(user, server_id, require_selection=True, aggregate=False):
    """Shared relay body after the caller has authenticated `user` for
    `server_id` (path token or Bearer). `require_selection=False` only for
    the chat-only route: enabled + ACL + credentials still apply.
    `aggregate` marks the call of the user's own aggregate (_relay_timeout)."""
    g.mcprack_relay_user_id = user.id
    # Housekeeping only — a cleanup failure must never take the user's
    # actual proxy request down with it. (It used to: a lock-wait timeout
    # raised out of cleanup_idle_proxies() propagated as a 500 before the
    # token was even parsed.)
    try:
        user_proxy.cleanup_idle_proxies()
    except Exception:
        logger.exception("Idle proxy cleanup failed; continuing with the request")

    server = db.get_or_404(McpServer, server_id)
    if not server.enabled or not (server.command or server.url):
        abort(404)

    if server.id not in _allowed_enabled_server_ids(user.id):
        abort(403)

    if require_selection:
        selected = UserServerSelection.query.filter_by(user_id=user.id, server_id=server.id).first()
        if not selected:
            abort(403)

    from . import management_mcp

    if server.name == management_mcp.CATALOG_NAME:
        return management_mcp.relay_selected_server(user)

    if request.method == "GET" and (server.command or server.transport != "sse"):
        return Response(status=405, headers={"Allow": "POST, DELETE", "Cache-Control": "no-store"})

    if server.price_gpu_second:
        g.mcprack_billing = (user.id, server.id)

    request_id = _jsonrpc_request_id(request.get_data())

    try:
        env = secret_store.resolve_server_env(server, user=user)
    except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
        logger.error("Could not resolve credentials for server %s (user %s): %s", server.name, user.id, exc)
        return _jsonrpc_error_response(request_id, f"Could not resolve credentials: {secret_store.public_error(exc)}")

    missing_required = [key for key in server.required_env_keys if not env.get(key)]
    if missing_required:
        return _jsonrpc_error_response(
            request_id,
            f"Server '{server.name}' is missing required configuration: "
            f"{', '.join(missing_required)}. Ask an admin to set it "
            "(Admin → Servers → edit), or set your own override if allowed.",
        )

    if server.command:
        for attempt in (1, 2):
            try:
                port = user_proxy.ensure_user_server_proxy(
                    user_id=user.id,
                    server_id=server.id,
                    server_name=server.name,
                    command=server.command,
                    args=server.args,
                    env=env,
                    server=server,
                )
            except user_proxy.UserProxyError as exc:
                # Redact before logging, not only before answering: the
                # exception carries the tail of the spawned server's own
                # log, so an unredacted logger call persists the credential
                # we injected. Truncation stays after it, so the log keeps
                # the whole message.
                message = _redact_env_values(str(exc), env)
                logger.error(
                    "Proxy start failed for server %s (user %s, %s): %s",
                    server.name, user.id, getattr(exc, "kind", "unknown"), message,
                )
                # The administrator gets the whole story (log, audit entry,
                # Admin -> Proxy instances); the end user's client gets the
                # class of failure and who to ask - not log lines, which carry
                # paths, host names and whatever the MCP server chose to print.
                public = _redact_env_values(getattr(exc, "public_message", message), env)
                if len(public) > _MAX_CLIENT_ERROR_CHARS:
                    public = public[:_MAX_CLIENT_ERROR_CHARS] + "… (truncated; see the server log)"
                return _jsonrpc_error_response(request_id, public)

            forward_kwargs = {"server_name": server.name}
            if aggregate or _has_own_timeout(server, user):
                forward_kwargs["timeout"] = _relay_timeout(server, user, aggregate)
            if request.method == "GET":
                # A GET relay carries a long-lived SSE stream — holding
                # the pair lock for its whole lifetime would block reaping
                # for minutes, so GET relays stay unguarded.
                response = _forward_to_user_proxy(port, **forward_kwargs)
            else:
                # Hold the pair's shared relay guard for the relay, so no
                # stop path (idle reaper, health re-probe, server
                # deletion) can SIGTERM the proxy mid-request. The guard
                # is released before a retry's re-ensure takes the
                # exclusive lock.
                with user_proxy.relay_guard(user.id, server.id):
                    response = _forward_to_user_proxy(port, **forward_kwargs)
            if response.status_code != 502 or not _may_repeat_relay(response, request.get_data()):
                return response
            if attempt == 1:
                # The per-user proxy died between ensure and relay (a
                # cross-worker race with the health re-probe or idle reaper,
                # or a fastmcp crash). Re-ensure — respawning it if it is
                # gone — and send once more. Only what cannot run twice: a
                # request never sent, or a method without side effects.
                logger.warning(
                    "Relay to user proxy for server '%s' (user %s) failed; "
                    "re-ensuring the proxy and retrying once",
                    server.name,
                    user.id,
                )
        return response

    # No command to spawn - this server already has a fixed network `url`
    # (a genuinely network-native MCP server, or one of mcp_rack's shared
    # fastmcp proxies, possibly on a different host entirely). Relay
    # straight to it instead of spawning anything.
    backend_kwargs = {"aggregate": True} if aggregate else {}
    return _forward_to_backend_url(server.url, env, server, user, **backend_kwargs)


@bp.route("/proxy/mcp/<token>/<int:server_id>", methods=["GET", "POST", "DELETE", "OPTIONS"])
def user_proxy_mcp(token, server_id):
    if request.method == "OPTIONS":
        return Response(status=204)

    data = _parse_proxy_token(token)
    if not data or data.get("s") != server_id:
        abort(403)

    user = db.get_or_404(User, data.get("u"))
    # A disabled account, or a token minted before the user's tokens were
    # revoked, is refused (docs/AUDIT-2026-11.md A-03). Tokens from before
    # versions existed carry no "v" and count as 0.
    if not user.is_active or data.get("v", 0) != (user.token_version or 0):
        abort(403)
    return _serve_user_proxy_mcp(user, server_id, aggregate=bool(data.get("a")))


@bp.route("/proxy/mcp/chat/<token>/<int:server_id>", methods=["POST", "DELETE"])
def user_proxy_mcp_chat(token, server_id):
    """Relay for the web chat only (see _make_chat_token): the user's
    selection is not required, everything else is the ordinary relay."""
    data = _parse_chat_token(token)
    if not data or data.get("s") != server_id:
        abort(403)
    user = db.get_or_404(User, data.get("u"))
    if not user.is_active or not (user.chat_allowed or data.get("b")) or data.get("v", 0) != (user.token_version or 0):
        abort(403)
    return _serve_user_proxy_mcp(user, server_id, require_selection=False)


@bp.route("/proxy/mcp/<int:server_id>", methods=["GET", "POST", "DELETE", "OPTIONS"])
def user_proxy_mcp_oauth(server_id):
    """Tokenless MCP relay: the URL carries no secret, the caller presents
    Authorization: Bearer - an OAuth access token when OAUTH_ENABLED (clients
    discover the Authorization Server from the 401 challenge), or a personal
    API token with the ``proxy:access`` scope (always). The second makes the
    secret-free URL available without running an OAuth server, which is what
    lets a `.mcp.json` be committed to git (docs/AUDIT-2026-11.md section 8).
    PROXY_BEARER_ENABLED=false turns the route off unless OAuth is on."""
    if request.method == "OPTIONS":
        return Response(status=204)

    oauth_on = bool(current_app.config.get("OAUTH_ENABLED"))
    if not oauth_on and not current_app.config.get("PROXY_BEARER_ENABLED", True):
        abort(404)

    user = _resolve_bearer_proxy_user()
    if user is None:
        if oauth_on:
            from . import oauth

            return oauth.oauth_unauthorized_response(server_id)
        response = jsonify({"error": "invalid_token", "error_description": "Bearer token required"})
        response.status_code = 401
        response.headers["WWW-Authenticate"] = 'Bearer realm="mcprack"'
        return response

    return _serve_user_proxy_mcp(user, server_id)


def _legacy_namespace(server):
    """The aggregate's tool prefix before vitex#218: `<name>_<id>`."""
    return f"{re.sub(r'[^A-Za-z0-9_]+', '_', server.name).strip('_') or 'server'}_{server.id}"


def _legacy_tool_names_enabled():
    return str(current_app.config.get("AGGREGATE_LEGACY_TOOL_NAMES", "true")).lower() in ("1", "true", "yes", "on")


def _ensure_tool_prefixes(servers):
    """A row written straight into the database may lack its prefix, and one
    from before the prefix was reserved may carry the stable tools' own."""
    from . import tool_prefix as tool_prefix_rules

    missing = [s for s in servers if not s.tool_prefix or s.tool_prefix in tool_prefix_rules.RESERVED]
    if not missing:
        return
    taken = {row[0] for row in db.session.query(McpServer.tool_prefix).filter(McpServer.tool_prefix.isnot(None))}
    for server in missing:
        old = server.tool_prefix
        server.tool_prefix = tool_prefix_rules.unique(server.name, taken)
        if old:
            logger.warning(
                "tool_prefix %s of MCP server %s is reserved; renamed to %s - every aggregate tool of this "
                "server has a new name", old, server.name, server.tool_prefix,
            )
        taken.add(server.tool_prefix)
    db.session.commit()


def _composition_fingerprint(user, servers, preset_id=None):
    max_age = current_app.config.get("PROXY_TOKEN_MAX_AGE")
    payload = {
        "user_id": user.id,
        "preset_id": preset_id,
        "token_version": user.token_version or 0,
        "servers": [(server.id, server.name, server.tool_prefix) for server in servers],
        "request_timeouts": [(server.id, _composition_request_timeout(server, user)) for server in servers],
        "list_timeouts": [(server.id, _composition_list_timeout(server, user)) for server in servers],
        "legacy_tool_names": _legacy_tool_names_enabled(),
        "stable_tools": composition_proxy.configured_stable_tools(),
        "signing_keys": [hashlib.sha256(key.encode()).hexdigest() for key in _signing_keys()],
        "token_window": int(time.time() // max_age) if max_age and max_age > 0 else None,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


_single_thread_warned = False


def _warn_if_single_threaded():
    """The aggregate re-enters mcprack (PUBLIC_BASE_URL) once per backend while
    the client's own request holds a worker. Without threads (gunicorn's sync
    workers) those requests queue behind each other until the backends time
    out - "Failed to initialize server session", tools silently missing
    (vitex#218). Said once per process, at ERROR."""
    global _single_thread_warned
    if _single_thread_warned or request.environ.get("wsgi.multithread", True):
        return
    _single_thread_warned = True
    logger.error(
        "the aggregate endpoint needs a threaded WSGI server (gunicorn --worker-class gthread): "
        "the composition calls mcprack again for every backend and single-threaded workers starve it - "
        "do not override ExecStart of mcprack.service with --worker-class sync"
    )


def _usable_preset(user, preset_id):
    """The aggregate preset `preset_id` if `user` may use it: their own, one
    shared with them, or one an administrator shared with everybody. None
    otherwise (the caller answers 404 so a preset's existence does not leak)."""
    preset = db.session.get(ChatPreset, preset_id)
    if preset is None:
        return None
    if preset.owner_id == user.id or preset.scope == "all":
        return preset
    if preset.scope == "users" and any(share.user_id == user.id for share in preset.shares):
        return preset
    return None


def _serve_user_composition(user, preset=None):
    """Serve `user`'s aggregate: every server they selected or, with `preset`,
    those of them the preset names. A named group narrows the subscription
    (e.g. for a small local model or one agent's task): a member the user does
    not subscribe to is inactive and left out, as is one that is disabled or
    that the ACL denies. A group never changes the selection (vitex#197)."""
    g.mcprack_relay_user_id = user.id
    _warn_if_single_threaded()
    try:
        composition_proxy.cleanup_idle_compositions()
    except Exception:
        logger.exception("Idle composition cleanup failed; continuing with the request")

    preset_id = None
    if preset is not None:
        preset_id = preset.id
        wanted = set(preset.server_ids)
        # members the user does not subscribe to are inactive: not propagated
        servers = [server for server in _selected_enabled_allowed_servers(user) if server.id in wanted]
    else:
        servers = _selected_enabled_allowed_servers(user)
    if not servers:
        abort(403)
    servers = sorted(servers, key=lambda server: server.id)

    _ensure_tool_prefixes(servers)
    legacy = _legacy_tool_names_enabled()
    connectors = []
    for server in servers:
        connector = {
            # FastMCP joins namespace and tool with "_": "<prefix>_" gives the
            # stable "<prefix>__<tool>" (vitex#218).
            "namespace": f"{server.tool_prefix}_",
            "label": server.tool_prefix,
            "url": _signed_proxy_relay_url(user, server, aggregate=True),
            "timeout": _composition_request_timeout(server, user),
            "list_timeout": _composition_list_timeout(server, user),
        }
        if legacy:
            connector["legacy_namespace"] = _legacy_namespace(server)
        connectors.append(connector)

    try:
        port = composition_proxy.ensure_user_composition_proxy(
            user.id,
            connectors,
            _composition_fingerprint(user, servers, preset_id),
            preset_id=preset_id,
        )
    except composition_proxy.CompositionProxyError as exc:
        logger.error("Composition proxy failed for user %s: %s", user.id, exc)
        return _jsonrpc_error_response(_jsonrpc_request_id(request.get_data()), exc.public_message)

    # The aggregate waits for a slow backend before it answers without it;
    # give it that long and more instead of cutting it off at the relay's
    # default.
    timeout = _composition_relay_timeout(servers, user)
    if request.method == "GET":
        # the same endless stream a single server's GET is refused for
        return Response(status=405, headers={"Allow": "POST, DELETE", "Cache-Control": "no-store"})
    with composition_proxy.relay_guard(user.id, preset_id):
        return _forward_to_user_proxy(port, server_name="aggregate", timeout=timeout)


def _composition_token_user(token):
    data = _parse_composition_token(token)
    if not data:
        abort(403)
    user = db.get_or_404(User, data.get("u"))
    if not user.is_active or data.get("v", 0) != (user.token_version or 0):
        abort(403)
    return user


def _preset_or_404(user, preset_id):
    preset = _usable_preset(user, preset_id)
    if preset is None:
        abort(404)
    return preset


@bp.route("/proxy/mcp/aggregate/<token>/p/<int:preset_id>", methods=["GET", "POST", "DELETE", "OPTIONS"])
def user_proxy_mcp_aggregate_preset(token, preset_id):
    if request.method == "OPTIONS":
        return Response(status=204)
    user = _composition_token_user(token)
    return _serve_user_composition(user, _preset_or_404(user, preset_id))


@bp.route("/proxy/mcp/aggregate/p/<int:preset_id>", methods=["GET", "POST", "DELETE", "OPTIONS"])
def user_proxy_mcp_aggregate_preset_bearer(preset_id):
    if request.method == "OPTIONS":
        return Response(status=204)
    user = _bearer_aggregate_user(f"/proxy/mcp/aggregate/p/{preset_id}")
    if not isinstance(user, User):
        return user
    return _serve_user_composition(user, _preset_or_404(user, preset_id))


def _bearer_aggregate_user(resource_path):
    """The User behind the request's Bearer token, or the 401/404 response."""
    oauth_on = bool(current_app.config.get("OAUTH_ENABLED"))
    if not oauth_on and not current_app.config.get("PROXY_BEARER_ENABLED", True):
        abort(404)

    user = _resolve_bearer_proxy_user()
    if user is None:
        if oauth_on:
            from . import oauth

            return oauth.oauth_unauthorized_response(resource_path=resource_path)
        response = jsonify({"error": "invalid_token", "error_description": "Bearer token required"})
        response.status_code = 401
        response.headers["WWW-Authenticate"] = 'Bearer realm="mcprack"'
        return response
    return user


# Bearer-token authenticated (signed path token, or Authorization header
# when OAuth is on), not session-cookie authenticated — CSRF protection
# has nothing to add here since there's no ambient credential for a
# forged cross-site request to ride on, and remote MCP clients
# reconnecting to this URL never send one.
csrf.exempt(user_proxy_mcp)
csrf.exempt(user_proxy_mcp_oauth)
csrf.exempt(user_proxy_mcp_chat)
csrf.exempt(user_proxy_mcp_aggregate_preset)
csrf.exempt(user_proxy_mcp_aggregate_preset_bearer)


def set_user_selection(user_id, submitted_ids):
    """Replace user_id's selected servers with submitted_ids, restricted to
    servers they're actually allowed to see. Returns the final set of
    server ids selected. Caller is responsible for db.session.commit()."""
    allowed_ids = _allowed_enabled_server_ids(user_id)
    submitted_ids = set(submitted_ids) & allowed_ids

    existing = UserServerSelection.query.filter_by(user_id=user_id).all()
    existing_ids = {row.server_id for row in existing}

    for row in existing:
        if row.server_id not in submitted_ids:
            db.session.delete(row)

    for server_id in submitted_ids - existing_ids:
        db.session.add(UserServerSelection(user_id=user_id, server_id=server_id))

    return submitted_ids


@bp.route("/skills")
@login_required
def skills():
    """The user's choice of Agent Skills, synced to their clients."""
    selected = skills_catalog.selected_slugs(current_user.id)
    return render_template(
        "skills.html",
        skills=[{**s, "selected": s["id"] in selected} for s in skills_catalog.available_skills()],
    )


@bp.route("/skills/<skill_id>/selection", methods=["POST"])
@login_required
def skill_selection(skill_id):
    """Switch one skill on or off; the skills page saves each switch at once."""
    if skill_id not in {skill["id"] for skill in skills_catalog.available_skills()}:
        abort(403)
    state = request.form.get("state")
    if state not in ("on", "off"):
        abort(400)
    selected = skills_catalog.selected_slugs(current_user.id)
    if state == "on":
        selected.add(skill_id)
    else:
        selected.discard(skill_id)
    skills_catalog.set_user_skill_selection(current_user.id, selected)
    db.session.commit()
    return jsonify({"skill_id": skill_id, "selected": state == "on"})


@bp.route("/selection", methods=["POST"])
@login_required
def selection():
    """Save which servers go into this user's generated config.
    set_user_selection() filters the submitted ids against the ACL, so a
    posted id for a server the user may not use is dropped rather than
    rejected."""
    submitted_ids = {int(sid) for sid in request.form.getlist("server_id")}
    set_user_selection(current_user.id, submitted_ids)
    db.session.commit()
    flash("Selection saved.", "success")
    return redirect(url_for("catalog.servers"))


def get_server_known_keys(server):
    """Collects all known/available configuration keys for `server` from
    manifests, package metadata, detected environment variables, and admin settings."""
    known = {}

    suggestions = env_detection.from_system_manifest(server) or server.detected_env_vars or []
    for s in suggestions:
        name = s.get("name")
        if name:
            desc = s.get("description") or ""
            if s.get("choices"):
                choices = "one of: " + ", ".join(s["choices"])
                desc = f"{desc} ({choices})" if desc else choices
            known[name] = {
                "key": name,
                "description": desc or None,
                "required": bool(s.get("required")),
                "sensitive": bool(s.get("secret")),
                "default": s.get("default") or "",
                "source": s.get("source"),
                "type": s.get("type") or "string",
            }
            if s.get("choices"):
                known[name]["choices"] = list(s["choices"])
            if s.get("placeholder"):
                known[name]["placeholder"] = s["placeholder"]

    for k, v in (server.env_config or {}).items():
        entry = known.setdefault(
            k,
            {
                "key": k,
                "description": None,
                "required": False,
                "sensitive": False,
                "default": "",
                "source": "admin",
                "type": "string",
            },
        )
        entry["default"] = v
        entry["admin_defined"] = True

    for k in server.env_var_names:
        entry = known.setdefault(
            k,
            {
                "key": k,
                "description": None,
                "required": False,
                "sensitive": True,
                "default": "",
                "source": "admin",
                "type": "string",
            },
        )
        entry["sensitive"] = True
        entry["admin_defined"] = True
        entry["admin_secret"] = True

    for k in server.required_env_keys:
        entry = known.setdefault(
            k,
            {
                "key": k,
                "description": None,
                "required": True,
                "sensitive": False,
                "default": "",
                "source": "required",
                "type": "string",
            },
        )
        entry["required"] = True

    return sorted(known.values(), key=lambda x: (not x.get("required"), x["key"]))


def get_user_override_context(server, user):
    """Prepares structured rows and known keys for the user configuration editor."""
    try:
        user_non_secret, user_secret = secret_store.load_user_override(server, user)
    except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
        flash(f"Could not load your credentials: {secret_store.public_error(exc)}", "error")
        user_non_secret, user_secret = {}, {}

    admin_non_secret = dict(server.env_config or {})
    admin_secret_keys = set(server.env_var_names)
    required_keys = set(server.required_env_keys)

    known_keys = get_server_known_keys(server)
    known_map = {item["key"]: item for item in known_keys}

    all_keys = set(admin_non_secret) | admin_secret_keys | set(user_non_secret) | set(user_secret) | required_keys

    rows = []
    for k in sorted(all_keys, key=lambda key: (key not in required_keys, key)):
        is_admin_defined = (k in admin_non_secret) or (k in admin_secret_keys)
        is_secret = (k in user_secret) or (k in admin_secret_keys) or known_map.get(k, {}).get("sensitive", False)
        is_required = (k in required_keys) or known_map.get(k, {}).get("required", False)

        is_overridden = (k in user_non_secret) or (k in user_secret)

        admin_val = ""
        if k in admin_non_secret:
            admin_val = admin_non_secret[k]
        elif k in admin_secret_keys:
            admin_val = "●●●●●●"

        current_val = ""
        if k in user_non_secret:
            current_val = user_non_secret[k]
        elif k in user_secret:
            current_val = user_secret[k]

        rows.append({
            "key": k,
            "value": current_val,
            "admin_value": admin_val,
            "is_admin_defined": is_admin_defined,
            "is_overridden": is_overridden,
            "sensitive": is_secret,
            "required": is_required,
            "description": known_map.get(k, {}).get("description"),
            "source": known_map.get(k, {}).get("source"),
        })

    has_override = bool(user_non_secret or user_secret)
    return rows, known_keys, has_override


def _override_row_ids(form):
    """Submitted row ids in DOM order. Order matters: a set would make which
    of two rows with the same key wins arbitrary."""
    ids, seen = [], set()
    for name in form:
        if name.startswith("env_key__"):
            row_id = name[len("env_key__"):]
            if row_id not in seen:
                seen.add(row_id)
                ids.append(row_id)
    return ids


def parse_user_override_form(server, form):
    """The override editor's submitted rows -> (non_secret, secret, error),
    validated against env_policy (A-02): a submission that sets a variable
    which changes how the server process starts is rejected as a whole.

    Rows -> values parsing is _parse_override_rows(); this adds the policy.
    """
    non_secret, secret, error = _parse_override_rows(server, form)
    if error:
        return non_secret, secret, error
    problems = env_policy.validate_override(server, {**non_secret, **secret})
    if problems:
        return {}, {}, " ".join(problems)
    return non_secret, secret, None


def _parse_override_rows(server, form):
    """The override editor's submitted rows -> (non_secret, secret, error).
    Shared by catalog.override and admin.user_override so the self-service
    and admin editors cannot drift apart.

    `error` is a message to show the submitter; when it is set, nothing was
    parsed and nothing should be saved. An empty value on an admin-defined
    key means "keep inheriting the default" - that is exactly what the
    editor's revert button does, it just clears the input."""
    admin_non_secret = dict(server.env_config or {})
    admin_secret_keys = set(server.env_var_names)

    if "env_editor" not in form:
        # override-editor.js injects that marker on load, so its absence
        # means the browser had no JS: fall back to the raw KEY=value
        # textarea the form still carries. Absence of env_key__* rows is
        # not the same signal - that is also what deleting every row looks
        # like, and falling back there re-saved the values just removed.
        return _parse_override_env_text(
            server, form.get("env_text", ""), _submitted_secret_keys(form)
        )

    non_secret, secret = {}, {}
    for row_id in _override_row_ids(form):
        key = form.get(f"env_key__{row_id}", "").strip()
        if not key:
            continue
        if key in non_secret or key in secret:
            return {}, {}, f"Duplicate key '{key}' — each variable name must appear only once."
        value = form.get(f"env_value__{row_id}", "")
        if not value and (key in admin_non_secret or key in admin_secret_keys):
            continue
        # The checkbox may opt a value *into* the secret store, never out of
        # it: an unchecked box is indistinguishable from a client that never
        # sent the field, so trusting it alone let an admin-declared secret
        # be written to plain env_config_json.
        if (
            form.get(f"env_sensitive__{row_id}") is not None
            or secret_store.override_key_is_secret(server, key)
        ):
            secret[key] = value
        else:
            non_secret[key] = value
    return non_secret, secret, None


def _submitted_secret_keys(form):
    """Which keys the form was rendered with in the secret store. The no-JS
    textarea carries both halves flattened into KEY=value lines, so without
    this the round-trip would re-classify by name alone and demote a key the
    user marked sensitive. Env var names never contain whitespace, so a
    space-separated list is enough.

    Client-controlled, but it can only add keys to the secret half or drop a
    key that is secret purely because a box was ticked - which is exactly
    what unticking that box already does. Admin-declared and
    credential-looking names stay forced by override_key_is_secret()."""
    return set(form.get("env_secret_keys", "").split())


def _parse_override_env_text(server, raw, secret_keys=()):
    """The no-JS fallback: raw KEY=value lines into (non_secret, secret,
    error). The error slot is always None - unlike the row editor this
    path cannot produce duplicates, since a repeated key simply wins."""
    values = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if key:
            values[key] = value
    non_secret, secret = secret_store.split_override_values(server, values, secret_keys=secret_keys)
    return non_secret, secret, None


def override_rows_from_form(server, form):
    """Rebuild the editor's rows from a rejected submission, so the submitter
    gets their input back instead of a blank form (admin._env_rows_from_form
    does the same job for the server form)."""
    known_map = {item["key"]: item for item in get_server_known_keys(server)}
    admin_non_secret = dict(server.env_config or {})
    admin_secret_keys = set(server.env_var_names)
    required_keys = set(server.required_env_keys)

    rows = []
    for row_id in _override_row_ids(form):
        key = form.get(f"env_key__{row_id}", "").strip()
        if not key:
            continue
        meta = known_map.get(key, {})
        admin_value = admin_non_secret.get(key, "●●●●●●" if key in admin_secret_keys else "")
        value = form.get(f"env_value__{row_id}", "")
        rows.append({
            "key": key,
            "value": value,
            "admin_value": admin_value,
            "is_admin_defined": (key in admin_non_secret) or (key in admin_secret_keys),
            "is_overridden": bool(value),
            "sensitive": (
                form.get(f"env_sensitive__{row_id}") is not None
                or secret_store.override_key_is_secret(server, key)
            ),
            "required": (key in required_keys) or bool(meta.get("required")),
            "description": meta.get("description"),
            "source": meta.get("source"),
        })
    return rows


@bp.route("/override/<int:server_id>", methods=["GET", "POST"])
@login_required
def override(server_id):
    """The user's own configuration editor for one server. Needs both the
    server ACL and the server's allow_user_override flag - an admin can
    still set the same values through admin.user_override when
    self-service is off."""
    server = db.get_or_404(McpServer, server_id)
    if server.id not in _allowed_enabled_server_ids(current_user.id):
        abort(403)
    if not server.allow_user_override:
        abort(403)

    if request.method == "POST":
        if request.form.get("action") == "reset":
            try:
                secret_store.delete_user_override(server, current_user)
            except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
                flash(f"Could not reset your credentials: {secret_store.public_error(exc)}", "error")
                return redirect(url_for("catalog.index"))
            db.session.commit()
            flash(f"Reverted '{server.label}' to the default credentials.", "success")
            return redirect(url_for("catalog.index"))

        user_non_secret, user_secret, error = parse_user_override_form(server, request.form)
        if error:
            flash(error, "error")
            return render_template(
                "override.html",
                server=server,
                env_rows=override_rows_from_form(server, request.form),
                known_keys=get_server_known_keys(server),
                has_override=True,
                env_text=request.form.get("env_text", ""),
            )

        try:
            secret_store.save_user_override(server, current_user, user_non_secret, user_secret)
        except (vaultwarden.VaultwardenError, secret_store.SecretStoreError) as exc:
            flash(f"Could not save your credentials: {secret_store.public_error(exc)}", "error")
            return redirect(url_for("catalog.index"))

        db.session.commit()
        flash(f"Saved your personal credentials for '{server.label}'.", "success")
        return redirect(url_for("catalog.servers"))

    env_rows, known_keys, has_override = get_user_override_context(server, current_user)

    # env_text for backward compatibility
    env_text = "\n".join(f"{r['key']}={r['value']}" for r in env_rows if r["is_overridden"])

    return render_template(
        "override.html",
        server=server,
        env_rows=env_rows,
        known_keys=known_keys,
        has_override=has_override,
        env_text=env_text,
    )


def _selected_enabled_allowed_servers(user):
    """The McpServer rows `user` has both selected and is currently allowed
    to see - shared by _build_client_config_json and
    _selected_server_connectors so the "which servers is this user actually
    configured with" definition can't drift between the two."""
    allowed_ids = _allowed_enabled_server_ids(user.id)
    return (
        McpServer.query.join(UserServerSelection)
        .filter(
            UserServerSelection.user_id == user.id,
            McpServer.enabled.is_(True),
            McpServer.id.in_(allowed_ids),
        )
        .all()
    )


def _server_connector(user, server):
    """A single {id, name, label, url} dict for `server`, for the "copy
    name / copy URL" popup on the catalog page (see catalog.html). Some MCP
    clients - notably Claude Desktop's "Add custom connector" dialog - want
    a plain name+URL pair per server rather than a JSON config file; this
    is the friendlier route for those. The token only encodes user_id +
    server_id, so this works whether or not `server` is currently in the
    user's selection - actually calling the URL still requires the server
    to be selected (see user_proxy_mcp)."""
    return {
        "id": server.id,
        "name": server.name,
        "label": server.label,
        "url": _proxy_relay_url(user, server),
    }


def _selected_server_connectors(user):
    """Each of `user`'s selected+enabled+allowed servers as a connector
    dict (see _server_connector), for the "Add as Individual Connectors"
    section of the catalog page."""
    return [_server_connector(user, server) for server in _selected_enabled_allowed_servers(user)]


# Clients whose generated file must not contain the per-user path token: they
# get the secret-free Bearer URL instead.
BEARER_CLIENTS = frozenset({"claude-code", "codex", "hermes", "omp", "opencode"})


def _bearer_relay_url(server):
    return _external_proxy_url("catalog.user_proxy_mcp_oauth", server_id=server.id)


def _aggregate_relay_url(user, bearer=False, preset_id=None):
    """The aggregate URL of one of `user`'s server groups (presets)."""
    if preset_id is None:
        raise ValueError("preset_id is required: the default /proxy/mcp/aggregate endpoint was removed")
    if bearer or current_app.config.get("OAUTH_ENABLED"):
        return _external_proxy_url("catalog.user_proxy_mcp_aggregate_preset_bearer", preset_id=preset_id)
    token = _make_composition_token(user)
    return _external_proxy_url("catalog.user_proxy_mcp_aggregate_preset", token=token, preset_id=preset_id)


def _claude_code_uses_header(auth=None):
    """Whether a Claude Code file carries the `Authorization: Bearer
    ${MCPRACK_TOKEN}` header. With OAuth on, Claude Code does the login itself
    and the file has no header; `auth=token` asks for the header anyway."""
    if auth == "token":
        return True
    if auth == "oauth":
        return False
    return not current_app.config.get("OAUTH_ENABLED")


CONFIG_MODES = ("aggregate", "servers")


def _config_mode(value):
    """Per-server config is the only mode now (the catch-all aggregate URL
    was removed). Accept the legacy value but always resolve to per-server."""
    return "servers"


def _resolve_preset(user, ref):
    """The group `ref` (id or name) if `user` may use it, else None."""
    if ref in (None, ""):
        return None
    if str(ref).isdigit():
        return _usable_preset(user, int(ref))
    from . import chat

    return next((g for g in chat._visible_presets(user) if g.name.lower() == str(ref).lower()), None)


def _build_client_config_json(client, user=None, auth=None, mode="aggregate", preset=None):
    """Resolve `user`'s (default: the current user) selected+enabled servers
    into a rendered client config, as a pretty-printed JSON string. Returns
    (config_json, filename, error_message) — config_json is None and
    error_message is set if there's nothing selected, `client` is unknown,
    or credentials couldn't be resolved. Callers decide how to surface
    error_message (flash for HTML views, a JSON error envelope for the API)
    since this function itself must stay presentation-agnostic to be usable
    from both.

    Users always connect through mcprack itself, never straight to a
    backend: every selected server — whether it's a stdio tool spawned
    per-user, a genuinely network-native MCP server, or one of mcp_rack's
    shared fastmcp proxies (which may live on an entirely different host
    than mcprack, or behind a `127.0.0.1`/private address mcprack itself
    can reach but the end user's own machine cannot) — gets a per-user
    `/proxy/mcp/<token>/<id>` relay URL (or `/proxy/mcp/<id>` when
    OAUTH_ENABLED) instead of its raw backend address. Credentials are
    resolved lazily at the moment that URL is actually first connected
    to (see user_proxy_mcp), never embedded in the downloaded config.
    """
    if user is None:
        user = current_user
    if client not in RENDERERS:
        abort(404)
    render_fn, filename = RENDERERS[client]

    selected = _selected_enabled_allowed_servers(user)
    if not selected:
        return None, filename, "You haven't selected any MCP servers yet."

    chosen = _resolve_preset(user, preset)
    if chosen is None and preset not in (None, ""):
        # Never answer for an unknown group with every selected server.
        return None, filename, "No such server group."
    if chosen is not None:
        # A specific server group: one aggregate URL for that group only.
        slug = re.sub(r"[^a-z0-9]+", "-", chosen.name.lower()).strip("-") or f"group-{chosen.id}"
        entries = [
            {
                "name": f"mcprack-{slug}",
                "transport": "http",
                "url": _aggregate_relay_url(user, bearer=client in BEARER_CLIENTS, preset_id=chosen.id),
                "env": {},
            }
        ]
    else:
        # Default: one URL per selected server. The old catch-all
        # /proxy/mcp/aggregate endpoint was removed (small-context models);
        # users who want one URL create a server group instead.
        entries = [
            {
                "name": server.name,
                "transport": "http",
                "command": server.command,
                "args": server.args,
                "url": _bearer_relay_url(server) if client in BEARER_CLIENTS else _proxy_relay_url(user, server),
                "auth_header_name": server.auth_header_name,
                "auth_env_key": server.auth_env_key,
                "env": {},
            }
            for server in selected
        ]
        if client == "cline":
            # Every group the user may use is its own mcprack-* entry (disabled
            # by default) so switching group in Cline is one toggle.
            from . import chat

            seen = {e["name"] for e in entries}
            for group in chat._visible_presets(user):
                slug = re.sub(r"[^a-z0-9]+", "-", group.name.lower()).strip("-") or f"group-{group.id}"
                name = f"mcprack-{slug}"
                if name in seen:
                    name = f"{name}-{group.id}"
                seen.add(name)
                entries.append(
                    {
                        "name": name,
                        "transport": "http",
                        "url": _aggregate_relay_url(user, bearer=False, preset_id=group.id),
                        "env": {},
                        "disabled": True,
                    }
                )

    if client in BEARER_CLIENTS:
        payload = render_fn(entries, header=_claude_code_uses_header(auth))
    else:
        payload = render_fn(entries)
    return json.dumps(payload, indent=2), filename, None


def client_config_text(client, config_json):
    """(text, mimetype) of a generated config as a person saves it: Codex reads
    TOML, every other client the JSON itself."""
    if client == "codex":
        return codex_toml(json.loads(config_json)), "application/toml"
    return config_json, "application/json"


@bp.route("/download/<client>")
@login_required
def download(client):
    with telemetry.span("catalog.generate_config", {"client_type": client}):
        config_json, filename, error_message = _build_client_config_json(
            client, auth=request.args.get("auth"), mode=request.args.get("mode")
        )
    if config_json is None:
        flash(error_message, "error")
        audit.log_audit_event(
            "config_download",
            "error",
            user=current_user,
            error_message=f"no config produced for client '{client}'",
        )
        return redirect(url_for("catalog.servers"))

    audit.log_audit_event("config_download", "success", user=current_user)
    telemetry.record_config_download(client)
    text, mimetype = client_config_text(client, config_json)
    return Response(
        text,
        mimetype=mimetype,
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


def _client_view_context(client):
    """(template context, error message) of one client's generated config,
    shared by the View & Copy page and the Client configuration page."""
    mode = _config_mode(request.args.get("mode"))
    preset = request.args.get("preset")
    models_json, groups, llm_yaml, llm_json, sync_blocks = None, [], None, None, None
    client_os = _reader_os()
    shell = "powershell" if client_os == "windows" else "bash"
    with telemetry.span("catalog.generate_config", {"client_type": client}):
        config_json, filename, error_message = _build_client_config_json(
            client, auth=request.args.get("auth"), mode=mode, preset=preset
        )
    if config_json is None:
        return None, error_message

    commands = None
    if client == "hermes":
        servers = json.loads(config_json)["mcp_servers"]
        commands = hermes_commands(
            [{"name": name, "url": entry["url"]} for name, entry in servers.items()],
            header=any("headers" in entry for entry in servers.values()),
            shell=shell,
        )
        llm_yaml = hermes_llm_yaml(recommended_llm(current_app.config, user=current_user))
    elif client == "codex":
        servers = json.loads(config_json)["mcp_servers"]
        commands = codex_commands(
            [{"name": name, "url": entry["url"]} for name, entry in servers.items()],
            header=any("bearer_token_env_var" in entry for entry in servers.values()),
            shell=shell,
        )
    elif client == "opencode":
        llm_config = opencode_llm_config(recommended_llm(current_app.config, user=current_user))
        llm_json = json.dumps(llm_config, indent=2) if llm_config else None
    elif client == "claude-code":
        servers = json.loads(config_json)["mcpServers"]
        commands = claude_code_commands(
            [{"name": name, "url": entry["url"]} for name, entry in servers.items()],
            header=any("headers" in entry for entry in servers.values()),
            shell=shell,
        )
    elif client == "cline":
        sync_blocks = client_apps.sync_commands(client, external_url("catalog.index").rstrip("/"), client_os)
        servers = json.loads(config_json)["mcpServers"]
        llm = recommended_llm(current_app.config, user=current_user)
        efforts = (llm or {}).get("reasoning_efforts") or next(
            (m.get("reasoning_efforts") for m in (llm or {}).get("models") or [] if m.get("id") == llm["model"]), None
        )
        commands = cline_commands(
            [{"name": name, "url": entry["url"]} for name, entry in servers.items()],
            llm=llm,
            thinking=efforts[-1] if efforts else None,
            shell=shell,
        )
        models_json = json.dumps(cline_model_info(llm), indent=2) if cline_model_info(llm) else None
        from . import chat

        groups = [{"id": g["id"], "name": g["name"]} for g in chat._presets_payload(current_user)]
    elif client == "vibe":
        sync_blocks = client_apps.sync_commands(client, external_url("catalog.index").rstrip("/"), client_os)
    return {
        "client": client, "filename": filename, "config_json": client_config_text(client, config_json)[0], "commands": commands, "mode": mode,
        "models_json": models_json, "groups": groups, "preset": preset, "llm_yaml": llm_yaml,
        "llm_json": llm_json, "sync_blocks": sync_blocks, "client_os": client_os,
    }, None


@bp.route("/view/<client>")
@login_required
def view(client):
    context, error_message = _client_view_context(client)
    if context is None:
        flash(error_message, "error")
        return redirect(url_for("catalog.index"))
    return render_template("view_config.html", **context)
