import hashlib
import json
import secrets
import uuid as uuid_module
from datetime import datetime, timezone

from authlib.integrations.sqla_oauth2 import (
    OAuth2AuthorizationCodeMixin,
    OAuth2ClientMixin,
    OAuth2TokenMixin,
)
from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash

from sqlalchemy import event, select
from sqlalchemy.orm import Session

from . import tool_prefix as tool_prefix_rules
from .config_formats import parse_efforts
from .extensions import db


def _utcnow():
    return datetime.now(timezone.utc)


def new_token_version(previous=None):
    """A random, non-zero token version. Zero is reserved for accounts that
    existed before versions did (their old tokens carry no version). Random
    rather than a counter so a token of a deleted user can never match a new
    account that happens to be given the same id."""
    while True:
        version = secrets.randbelow(2**31 - 2) + 1
        if version != previous:
            return version


def _safe_json_loads(raw, default):
    if not raw:
        return default
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return value


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(150), unique=True, nullable=False, index=True)
    email = db.Column(db.String(255))
    first_name = db.Column(db.String(150))
    last_name = db.Column(db.String(150))
    auth_type = db.Column(db.String(10), nullable=False, default="local")  # 'local' | 'ldap'
    password_hash = db.Column(db.String(255), nullable=True)
    is_admin = db.Column(db.Boolean, nullable=False, default=False)
    is_active_flag = db.Column("is_active", db.Boolean, nullable=False, default=True)
    # May use the web chat (/chat) with the recommended LLM; an administrator
    # switches it per user, allowed by default.
    chat_allowed = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    # "Pay with data" (training.py): an administrator grants it, then the user
    # consents to their prompts and answers being kept for model training.
    training_mode_allowed = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    training_consent_at = db.Column(db.DateTime(timezone=True), nullable=True)
    training_consent_version = db.Column(db.String(20), nullable=True)
    # NULL inherits CHAT_ARTIFACT_DEFAULT_QUOTA_BYTES; administrators may
    # override it per account.
    chat_artifact_quota_mb = db.Column(db.Integer, nullable=True)
    # 0 means keep saved chats until manually deleted.
    chat_history_retention_days = db.Column(
        db.Integer, nullable=False, default=90, server_default="90"
    )
    # The chat the user was last working in: /chat resumes it after a new
    # sign-in on any browser or device (chat.history_active).
    chat_active_id = db.Column(db.String(36), nullable=True)
    # Embedded in every MCP proxy path token; changing it revokes them all
    # (accounts.revoke_tokens). New accounts start at a random value (see
    # new_token_version); accounts and tokens from before this column existed
    # are version 0.
    token_version = db.Column(db.Integer, nullable=False, default=new_token_version, server_default="0")
    # Embedded in the session cookie at login and checked on every request
    # (auth.load_user); changing it kills every session of the account.
    # Accounts from before this column existed are 0, as are their cookies.
    session_version = db.Column(db.Integer, nullable=False, default=new_token_version, server_default="0")
    # Second factor (TOTP, docs/AUDIT-2026-11.md B-03). The shared secret is
    # stored encrypted (mfa.py); `totp_enabled` flips only once the user has
    # proved they can produce a code, so a half-finished enrolment locks nobody
    # out. `totp_last_step` is the time step of the last accepted code - a code
    # is good once. `recovery_codes` is a JSON list of keyed hashes.
    totp_secret = db.Column(db.String(255), nullable=True)
    totp_enabled = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    totp_last_step = db.Column(db.BigInteger, nullable=False, default=0, server_default="0")
    recovery_codes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow)

    # Which ConfigTemplate (if any) was last applied to this user — purely
    # informational bookkeeping so the admin UI/CLI can show "based on
    # template X". Applying a template copies its ACL/selection rows onto
    # this user; it is never re-applied automatically, so this FK is not a
    # live link — editing a template later has no retroactive effect on
    # users it was previously applied to.
    config_template_id = db.Column(
        db.Integer, db.ForeignKey("config_templates.id", ondelete="SET NULL"), nullable=True
    )

    @property
    def data_uid(self):
        """Name for data kept outside mcprack ({MCPRACK_USER_UID}). Unlike the
        numeric id, which SQLite gives out again after the last user is
        deleted, it carries the creation time, so a new account never inherits
        an old one's files."""
        created = self.created_at.strftime("%Y%m%d%H%M%S") if self.created_at else "0"
        return f"{self.id}-{created}"

    owned_servers = db.relationship("McpServer", back_populates="owner", cascade="all, delete")
    training_samples = db.relationship("TrainingSample", cascade="all, delete-orphan", lazy="select")
    training_replays = db.relationship(
        "TrainingReplay", cascade="all, delete-orphan", foreign_keys="TrainingReplay.created_by_id"
    )
    server_icons = db.relationship("UserServerIcon", back_populates="user", cascade="all, delete-orphan")
    selections = db.relationship(
        "UserServerSelection", back_populates="user", cascade="all, delete-orphan"
    )
    skill_selections = db.relationship("UserSkillSelection", cascade="all, delete-orphan")
    overrides = db.relationship(
        "UserServerOverride", back_populates="user", cascade="all, delete-orphan"
    )
    permissions = db.relationship(
        "UserServerPermission", back_populates="user", cascade="all, delete-orphan"
    )
    access_requests = db.relationship(
        "UserServerAccessRequest",
        back_populates="user",
        foreign_keys="UserServerAccessRequest.user_id",
        cascade="all, delete-orphan",
    )
    resolved_access_requests = db.relationship(
        "UserServerAccessRequest",
        back_populates="resolved_by",
        foreign_keys="UserServerAccessRequest.resolved_by_id",
    )
    config_template = db.relationship("ConfigTemplate", back_populates="users")

    @property
    def is_active(self):
        return self.is_active_flag

    def set_password(self, raw_password):
        # Never store a hash of "nothing": an account with a blank password
        # can be logged into with a blank password (docs/AUDIT-2026-11.md B-03).
        # Strength is judged by mcprack.passwords at the entry points.
        if not isinstance(raw_password, str) or not raw_password:
            raise ValueError("a password must not be empty")
        self.auth_type = "local"
        self.password_hash = generate_password_hash(raw_password)

    def check_password(self, raw_password):
        if not self.password_hash or not raw_password:
            return False  # empty never verifies, even against a legacy blank-password hash
        return check_password_hash(self.password_hash, raw_password)

    @property
    def display_name(self):
        parts = [p for p in (self.first_name, self.last_name) if p]
        return " ".join(parts) if parts else self.username

    def get_user_id(self):
        """authlib OAuth grants look up the resource owner via this method."""
        return self.id


# Scopes a personal API token can be restricted to (see ApiToken.scopes).
# A token with no scope list — NULL/empty, or containing "*" — is
# unrestricted: the behaviour every token had before scopes existed, so
# existing tokens and the client sync utilities keep working unchanged.
# Scopes only ever *restrict* a token; they never grant anything the
# owning user could not do interactively (admin endpoints still require
# an admin user on top of the scope).
API_TOKEN_SCOPES = (
    "profile:read",      # GET /api/v1/me
    "tokens:manage",     # GET/POST/DELETE /api/v1/tokens
    "servers:read",      # GET /api/v1/servers, GET /api/v1/groups
    "selections:manage", # GET/PUT /api/v1/me/selections, changing /api/v1/groups
    "overrides:manage",  # GET/PUT/DELETE /api/v1/me/overrides/{serverId}
    "config:read",       # GET /api/v1/me/config/{client}
    "proxy:access",      # Authorization: Bearer on /proxy/mcp/<server_id>
    "llm:access",        # Authorization: Bearer on the LLM gateway /llm/v1/*
    "chat:access",       # /api/v1/groups and /api/v1/chat/* (chat with MCP tools)
    "admin:read",        # every GET under /api/v1/admin/*
    "admin:write",       # every non-GET under /api/v1/admin/* (also covers GETs)
)
API_TOKEN_SCOPE_ALL = "*"

# Scope issued by mcprack's optional MCP OAuth Authorization Server and
# required on Bearer tokens that hit the tokenless /proxy/mcp/<server_id>
# route. Kept deliberately short so MCP clients' default scope requests
# (often just "mcp") match without a custom scope-selection dance.
OAUTH_MCP_SCOPE = "mcp"
OAUTH_READ_SCOPE = "mcprack:read"
OAUTH_MANAGE_SCOPE = "mcprack:manage"
OAUTH_ADMIN_READ_SCOPE = "mcprack:admin:read"
OAUTH_ADMIN_WRITE_SCOPE = "mcprack:admin:write"
OAUTH_SCOPES = (
    OAUTH_MCP_SCOPE,
    OAUTH_READ_SCOPE,
    OAUTH_MANAGE_SCOPE,
    OAUTH_ADMIN_READ_SCOPE,
    OAUTH_ADMIN_WRITE_SCOPE,
)


class ApiToken(db.Model):
    """Personal API access token, for scripts/CI to call /api/v1/* without a
    browser session cookie. Only the sha256 hash of the token is ever
    persisted — the raw value is returned once, at creation, and can never
    be retrieved again. Unsalted sha256 is fine here (unlike a password
    hash) because the token itself already carries 256 bits of `secrets`
    entropy, so it isn't at risk from offline guessing the way a low-entropy
    secret would be — this also keeps lookup an indexed O(1) query.

    Optionally carries an expiry (`expires_at`; NULL = never expires) and a
    scope restriction (`scopes`, a JSON-encoded list; NULL/empty/"*" =
    unrestricted). Both default to "no restriction" so tokens minted before
    this existed behave exactly as before."""

    __tablename__ = "api_tokens"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    name = db.Column(db.String(150), nullable=False)
    token_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    prefix = db.Column(db.String(12), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow)
    last_used_at = db.Column(db.DateTime(timezone=True), nullable=True)
    revoked_at = db.Column(db.DateTime(timezone=True), nullable=True)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=True)
    scopes = db.Column(db.Text, nullable=True)

    user = db.relationship("User", backref=db.backref("api_tokens", cascade="all, delete-orphan"))

    @staticmethod
    def generate(name, user_id, expires_at=None, scopes=None):
        """Returns (raw_token, ApiToken) — the ApiToken is not yet added to
        the session. Raw token format: 'mcpk_' + secrets.token_urlsafe(32).
        `scopes` is a list of scope names, or None for an unrestricted token."""
        raw = "mcpk_" + secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw.encode()).hexdigest()
        token = ApiToken(
            user_id=user_id,
            name=name,
            token_hash=token_hash,
            prefix=raw[:12],
            expires_at=expires_at,
            scopes=json.dumps(scopes) if scopes else None,
        )
        return raw, token

    @property
    def is_revoked(self):
        return self.revoked_at is not None

    @property
    def expires_at_utc(self):
        """expires_at normalized to an aware UTC datetime, or None when the
        token never expires. SQLite and MySQL don't round-trip tzinfo, so a
        naive value is treated as UTC rather than crashing comparisons."""
        if self.expires_at is None:
            return None
        if self.expires_at.tzinfo is None:
            return self.expires_at.replace(tzinfo=timezone.utc)
        return self.expires_at

    @property
    def is_expired(self):
        expires_at = self.expires_at_utc
        if expires_at is None:
            return False
        return datetime.now(timezone.utc) >= expires_at

    @property
    def scope_list(self):
        """The token's scopes as a list, or None when the token is
        unrestricted (no scope list, an empty one, or "*")."""
        if not self.scopes:
            return None
        try:
            data = json.loads(self.scopes)
        except ValueError:
            return None
        if not isinstance(data, list):
            return None
        scopes = [str(scope) for scope in data]
        if not scopes or API_TOKEN_SCOPE_ALL in scopes:
            return None
        return scopes

    def allows_any(self, required_scopes):
        """True when this token may call an endpoint that requires one of
        `required_scopes`. Unrestricted tokens pass everything."""
        granted = self.scope_list
        if granted is None:
            return True
        return any(scope in granted for scope in required_scopes)


# --- Optional MCP OAuth Authorization Server (see oauth.py) ---------------
# Tables only used when OAUTH_ENABLED=true. create_all() still makes them so
# flipping the flag later doesn't require a migration just to enable OAuth;
# the Alembic revision keeps packaged installs in sync.


class OAuthClient(db.Model, OAuth2ClientMixin):
    """OAuth 2.1 client registered via Dynamic Client Registration (RFC7591)
    or pre-seeded for tests. MCP clients (Claude, Copilot, …) typically
    register themselves as public clients (token_endpoint_auth_method=none)
    with PKCE before starting the authorize redirect."""

    __tablename__ = "oauth_clients"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    def get_allowed_scope(self, scope):
        # OAuth2ClientMixin filters requested scopes against the client's
        # registered scope string. Fresh DCR registrations that omit scope
        # would otherwise get an empty grant; default to the MCP proxy scope.
        from authlib.oauth2.rfc6749 import list_to_scope, scope_to_list

        registered = self.scope or OAUTH_MCP_SCOPE
        if not scope:
            return registered
        allowed = set(registered.split())
        return list_to_scope([s for s in scope_to_list(scope) if s in allowed])

    def check_client_secret(self, client_secret):
        # Public clients store an empty secret; compare_digest rejects None.
        stored = self.client_secret or ""
        provided = client_secret or ""
        return secrets.compare_digest(stored, provided)


class OAuthAuthorizationCode(db.Model, OAuth2AuthorizationCodeMixin):
    __tablename__ = "oauth_authorization_codes"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)

    @property
    def user(self):
        return db.session.get(User, self.user_id)


class OAuthToken(db.Model, OAuth2TokenMixin):
    __tablename__ = "oauth_tokens"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    user = db.relationship("User", backref=db.backref("oauth_tokens", cascade="all, delete-orphan"))

    def is_refresh_token_active(self):
        return not self.refresh_token_revoked_at

    def get_user(self):
        return self.user


class McpServer(db.Model):
    __tablename__ = "mcp_servers"

    id = db.Column(db.Integer, primary_key=True)
    # Identity of this KIND of MCP server. Unlike `name` (which an admin or a
    # package rename may change) it never changes, and it is the same on every
    # mcprack instance: the server project declares it in its server.json
    # (_meta -> cz.vitexsoftware.mcp -> uuid, see server_info.py and
    # MCP-SERVER-STANDARDS.md section 6). Servers without a manifest get a
    # random one here. Public pages are addressed by it (/servers/<uuid>).
    uuid = db.Column(db.String(36), unique=True, nullable=False, index=True, default=lambda: str(uuid_module.uuid4()))
    name = db.Column(db.String(150), unique=True, nullable=False, index=True)
    # Stable prefix of this server's tools in the aggregate (`<prefix>__<tool>`),
    # assigned from `name` on insert and kept when the name changes - see
    # tool_prefix.py. Changing it renames every tool a client may have stored.
    tool_prefix = db.Column(db.String(24), unique=True, nullable=True, index=True)
    label = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, nullable=True)

    transport = db.Column(db.String(10), nullable=False)  # 'stdio' | 'http' | 'sse'

    # stdio
    command = db.Column(db.String(500), nullable=True)
    args_json = db.Column(db.Text, nullable=True)  # JSON-encoded list[str]

    # http / sse
    url = db.Column(db.String(500), nullable=True)
    auth_header_name = db.Column(db.String(150), nullable=True)
    auth_env_key = db.Column(db.String(150), nullable=True)
    # Per-server MCP request timeout. NULL inherits the deployment-wide
    # request timeout for backwards compatibility.
    request_timeout = db.Column(db.Float, nullable=True)
    # USD per second of generation time reported by this server (mcp_billing.py); empty = free
    price_gpu_second = db.Column(db.Float, nullable=True)

    # non-secret hints only — actual values live in Vaultwarden
    env_var_names_json = db.Column(db.Text, nullable=True)  # JSON-encoded list[str]
    vaultwarden_item_name = db.Column(db.String(255), nullable=True)
    # Cached Vaultwarden item id of the default-secrets note (not a secret).
    # Learned from a batch listing; lets lookups skip the full-vault name
    # search. May go stale - readers must fall back to the name.
    vault_item_id = db.Column(db.String(64), nullable=True)

    # Non-secret environment variables for this server (JSON dict), stored
    # directly in the app DB — no Vaultwarden round-trip needed for these.
    # Example: {"MASTODON_INSTANCE": "https://fosstodon.org"}
    env_config_json = db.Column(db.Text, nullable=True, default='{}')

    # Fallback store for secret values (admin defaults) when Vaultwarden is
    # not configured at all. Fernet-encrypted JSON dict; see secret_store.py.
    # Never populated while Vaultwarden is configured — see secret_store.py
    # for the single source-of-truth switch.
    env_secrets_encrypted = db.Column(db.Text, nullable=True)

    allow_user_override = db.Column(db.Boolean, nullable=False, default=True)
    category = db.Column(db.String(255), nullable=True)
    enabled = db.Column(db.Boolean, nullable=False, default=True)

    # Install tracking — NULL/absent means "registered manually or via
    # autodetect", exactly like every server before this feature existed.
    # Only set when mcprack itself installed the server (see installer.py).
    install_method = db.Column(db.String(10), nullable=True)  # 'pip' | 'npm' | 'docker'
    package_spec = db.Column(db.String(500), nullable=True)
    expected_binary = db.Column(db.String(255), nullable=True)
    install_path = db.Column(db.String(500), nullable=True)
    install_status = db.Column(db.String(20), nullable=True)  # queued|running|success|failed
    install_log_path = db.Column(db.String(500), nullable=True)
    install_error = db.Column(db.String(500), nullable=True)
    installed_version = db.Column(db.String(100), nullable=True)
    installed_at = db.Column(db.DateTime(timezone=True), nullable=True)

    # Best-effort suggestions from env_detection.py, JSON list of
    # {"name","required","secret","description","source"}. Advisory only —
    # never applied to env_config/env_var_names/required_env_keys
    # automatically; only rendered as pre-filled-but-empty rows for the
    # admin to review.
    detected_env_vars_json = db.Column(db.Text, nullable=True)

    # Authoritative, persisted set of env-var names that must have a
    # resolved value before this server's proxy is allowed to start.
    # Populated either by the admin accepting a detected "required"
    # suggestion or by manually ticking the per-row "required" checkbox —
    # once saved, this is the single source of truth regardless of where
    # the flag first came from.
    required_env_keys_json = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow)
    updated_at = db.Column(db.DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)

    # A user's private instance of another server (server_instances.py): the
    # same server with its own personal configuration. Both NULL for an
    # ordinary catalog server. INSTANCE_INHERITED_FIELDS follow the parent.
    parent_id = db.Column(
        db.Integer,
        db.ForeignKey("mcp_servers.id", name="fk_mcp_servers_parent_id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    owner_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", name="fk_mcp_servers_owner_user_id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    parent = db.relationship("McpServer", remote_side=[id], back_populates="instances")
    instances = db.relationship("McpServer", back_populates="parent", cascade="all, delete")
    owner = db.relationship("User", back_populates="owned_servers")
    icons = db.relationship("UserServerIcon", back_populates="server", cascade="all, delete-orphan")

    selections = db.relationship(
        "UserServerSelection", back_populates="server", cascade="all, delete-orphan"
    )
    overrides = db.relationship(
        "UserServerOverride", back_populates="server", cascade="all, delete-orphan"
    )
    permissions = db.relationship(
        "UserServerPermission", back_populates="server", cascade="all, delete-orphan"
    )
    access_requests = db.relationship(
        "UserServerAccessRequest",
        back_populates="server",
        foreign_keys="UserServerAccessRequest.server_id",
        cascade="all, delete-orphan",
    )
    config_template_entries = db.relationship(
        "ConfigTemplateServer", back_populates="server", cascade="all, delete-orphan"
    )

    @property
    def args(self):
        value = _safe_json_loads(self.args_json, [])
        return value if isinstance(value, list) else []

    @args.setter
    def args(self, value):
        self.args_json = json.dumps(list(value or []))

    @property
    def env_var_names(self):
        value = _safe_json_loads(self.env_var_names_json, [])
        return value if isinstance(value, list) else []

    @env_var_names.setter
    def env_var_names(self, value):
        self.env_var_names_json = json.dumps(list(value or []))

    @property
    def env_config(self):
        value = _safe_json_loads(self.env_config_json, {})
        return value if isinstance(value, dict) else {}

    @env_config.setter
    def env_config(self, value):
        self.env_config_json = json.dumps(dict(value or {}))

    @property
    def detected_env_vars(self):
        value = _safe_json_loads(self.detected_env_vars_json, [])
        return value if isinstance(value, list) else []

    @detected_env_vars.setter
    def detected_env_vars(self, value):
        self.detected_env_vars_json = json.dumps(list(value or []))

    @property
    def required_env_keys(self):
        value = _safe_json_loads(self.required_env_keys_json, [])
        return value if isinstance(value, list) else []

    @required_env_keys.setter
    def required_env_keys(self, value):
        self.required_env_keys_json = json.dumps(list(value or []))

    @property
    def is_instance(self):
        return self.parent_id is not None

    @property
    def vault_item(self):
        return self.vaultwarden_item_name or f"MCP-{self.name}"

    @property
    def user_vault_item(self):
        """Prefix of the per-user secret items. An instance shares the
        parent's `vault_item` (the administrator's defaults) but must not
        share the user's own secrets with it."""
        return f"MCP-{self.name}" if self.is_instance else self.vault_item


# What an instance takes over from its parent, on creation and on every later
# change of the parent. Deliberately not: name, tool_prefix, uuid, label,
# enabled (the parent's flag is checked by the ACL) and the install tracking.
INSTANCE_INHERITED_FIELDS = (
    "description",
    "transport",
    "command",
    "args_json",
    "url",
    "auth_header_name",
    "auth_env_key",
    "request_timeout",
    "price_gpu_second",
    "env_var_names_json",
    "vault_item_id",
    "env_config_json",
    "env_secrets_encrypted",
    "allow_user_override",
    "category",
    "detected_env_vars_json",
    "required_env_keys_json",
)


def inherit_from_parent(instance, parent):
    for field in INSTANCE_INHERITED_FIELDS:
        value = getattr(parent, field)
        if getattr(instance, field) != value:
            setattr(instance, field, value)
    if instance.vaultwarden_item_name != parent.vault_item:
        instance.vaultwarden_item_name = parent.vault_item


@event.listens_for(Session, "before_flush")
def _sync_instances(session, _flush_context, _instances):
    """Whatever path edits a server (admin form, API, CLI, secret migration),
    its instances change in the same transaction."""
    for server in list(session.dirty):
        if isinstance(server, McpServer) and server.parent_id is None and session.is_modified(server):
            for instance in server.instances:
                inherit_from_parent(instance, server)


class UserServerIcon(db.Model):
    """A user's own icon for one server, shown instead of the default one."""

    __tablename__ = "user_server_icons"

    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    server_id = db.Column(db.Integer, db.ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True)
    mimetype = db.Column(db.String(32), nullable=False)
    data = db.Column(db.LargeBinary, nullable=False)
    sha256 = db.Column(db.String(64), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)

    user = db.relationship("User", back_populates="server_icons")
    server = db.relationship("McpServer", back_populates="icons")


class UserServerSelection(db.Model):
    __tablename__ = "user_server_selections"

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), primary_key=True)
    server_id = db.Column(db.Integer, db.ForeignKey("mcp_servers.id"), primary_key=True)
    selected_at = db.Column(db.DateTime(timezone=True), default=_utcnow)

    user = db.relationship("User", back_populates="selections")
    server = db.relationship("McpServer", back_populates="selections")


class Skill(db.Model):
    """An Agent Skill known to this instance. Its content lives in SKILLS_DIR;
    this row only records whether users may have it."""

    __tablename__ = "skills"

    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(64), unique=True, nullable=False)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow)


class UserSkillSelection(db.Model):
    __tablename__ = "user_skill_selections"

    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    skill_id = db.Column(db.Integer, db.ForeignKey("skills.id", ondelete="CASCADE"), primary_key=True)
    selected_at = db.Column(db.DateTime(timezone=True), default=_utcnow)

    skill = db.relationship("Skill")


class UserServerPreference(db.Model):
    """One user's own usage preferences for one server - not configuration
    of the server process (that is UserServerOverride) and independent of
    allow_user_override, so any user allowed to use a server can tune how
    long mcprack waits for it.

    `request_timeout` (seconds, NULL = inherit the server's / deployment
    value) lets a user of a slow backend (image generation on a weak GPU)
    wait longer. It is capped by MCP_PROXY_USER_REQUEST_TIMEOUT_MAX."""

    __tablename__ = "user_server_preferences"

    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    server_id = db.Column(db.Integer, db.ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True)
    request_timeout = db.Column(db.Float, nullable=True)
    updated_at = db.Column(db.DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)

    user = db.relationship("User", backref=db.backref("server_preferences", cascade="all, delete-orphan"))
    server = db.relationship("McpServer", backref=db.backref("user_preferences", cascade="all, delete-orphan"))


class ChatToolApproval(db.Model):
    """Persistent consent for one real MCP tool on one server, never an alias."""

    __tablename__ = "chat_tool_approvals"

    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    server_id = db.Column(db.Integer, db.ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True)
    tool_name = db.Column(db.String(256), primary_key=True)
    # chat.approval_fingerprint() of the tool and server when approved; the
    # approval only counts while it still matches (vitex#265).
    fingerprint = db.Column(db.String(64), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow)

    user = db.relationship("User", backref=db.backref("chat_tool_approvals", cascade="all, delete-orphan"))
    server = db.relationship("McpServer", backref=db.backref("chat_tool_approvals", cascade="all, delete-orphan"))


class ChatHistory(db.Model):
    """An explicitly saved, user-owned web-chat conversation."""

    __tablename__ = "chat_history"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    chat_id = db.Column(db.String(36), nullable=False, unique=True, index=True)
    title = db.Column(db.String(200), nullable=False)
    messages_json = db.Column(db.Text, nullable=False)
    # The server group the chat ran with: the ChatPreset id (may be gone
    # later) and a snapshot of the actual server ids (NULL = all selected).
    preset_id = db.Column(db.Integer, nullable=True)
    servers_json = db.Column(db.Text, nullable=True)
    # Bumped on every update. The browser sends the revision it last saw, so
    # a stale tab cannot overwrite a newer conversation (chat.history_item).
    revision = db.Column(db.Integer, nullable=False, default=1, server_default="1")
    # A name the user gave the chat with Keep (chat.history_keep). Non-NULL
    # chats are listed under Chat in the workspace menu; NULL ones stay in
    # the chat history panel only.
    name = db.Column(db.String(100), nullable=True)
    # Pinned chats stay at the top of the chat session list
    # (chat.history_pin), like ChatGPT's pinned conversations.
    pinned = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    # Server ids the user left out of this chat (the strip's disabled
    # members), restored when the chat is reopened.
    excluded_json = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow)
    updated_at = db.Column(db.DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)

    user = db.relationship("User", backref=db.backref("chat_history", cascade="all, delete-orphan"))


class UserServerOverride(db.Model):
    """One user's personal configuration for one server, layered on top of
    the admin's defaults — they inherit everything the admin set and
    override or add individual keys.

    Non-secret overrides live here in plain `env_config_json`. Secret ones
    do not: when Vaultwarden is configured their values are in Vaultwarden
    under '<server.vault_item>-user-<username>' and `env_secrets_encrypted`
    stays empty; without Vaultwarden that column holds the Fernet-encrypted
    fallback copy. Merge order and storage choice are secret_store.py's
    (resolve_server_env / save_user_override)."""

    __tablename__ = "user_server_overrides"

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), primary_key=True)
    server_id = db.Column(db.Integer, db.ForeignKey("mcp_servers.id"), primary_key=True)
    updated_at = db.Column(db.DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)
    env_secrets_encrypted = db.Column(db.Text, nullable=True)
    # Non-secret environment variable overrides for this user+server (JSON dict),
    # stored directly in the database without needing Vaultwarden.
    env_config_json = db.Column(db.Text, nullable=True, default='{}')

    user = db.relationship("User", back_populates="overrides")
    server = db.relationship("McpServer", back_populates="overrides")

    @property
    def env_config(self):
        """This user's non-secret overrides. Always a dict: the column is
        nullable and holds free-form JSON, so a row written before the
        column existed - or by hand - must not break the editor."""
        value = _safe_json_loads(self.env_config_json, {})
        return value if isinstance(value, dict) else {}

    @env_config.setter
    def env_config(self, value):
        """Secrets must never arrive here - secret_store.save_user_override
        splits them off first, and this column is plain text in the
        database."""
        self.env_config_json = json.dumps(dict(value or {}))


class LoginThrottle(db.Model):
    """Failed-login counter shared by all workers (see throttle.py). `key` is
    a keyed hash of the lower-cased username (scope "user") or of the client
    address (scope "ip"); neither is stored in clear."""

    __tablename__ = "login_throttle"

    scope = db.Column(db.String(8), primary_key=True)
    key = db.Column(db.String(64), primary_key=True)
    failures = db.Column(db.Integer, nullable=False, default=0)
    first_failure_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)
    locked_until = db.Column(db.DateTime(timezone=True), nullable=True)
    # how many times this key has been locked in the current window; drives the
    # growth of the lock (base * 2**(level-1))
    lock_level = db.Column(db.Integer, nullable=False, default=0, server_default="0")


class AuditLogEntry(db.Model):
    """Append-only security audit trail. Rows are written once by
    audit.log_audit_event() and never modified — this model deliberately
    exposes no update/delete helpers, and no admin route may edit or delete
    a row (see admin.py audit_log view). Never store request/response
    bodies or credential values here — only that an action happened, by
    whom, against which server, and its outcome."""

    __tablename__ = "audit_log_entries"

    ACTIONS = (
        "tool_call",
        "config_download",
        "credential_access",
        "proxy_start",
        "proxy_stop",
        "admin_change",
        "login",
        "login_failed",
        "password_change",
        "oauth_client_registered",
        "oauth_client_removed",
        "oauth_consent",
        "oauth_token_issued",
        "mfa_change",
        "chat_preset_change",
        "chat_tool_approval",
        "skills_download",
    )
    RESULTS = ("success", "error")

    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow, index=True)

    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    server_id = db.Column(
        db.Integer, db.ForeignKey("mcp_servers.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Denormalized snapshot of the server's name at the time of the event,
    # so history stays readable even after the McpServer row is deleted.
    server_name = db.Column(db.String(150), nullable=True)

    action = db.Column(db.String(30), nullable=False)
    result = db.Column(db.String(10), nullable=False, default="success")
    error_code = db.Column(db.String(50), nullable=True)
    error_message = db.Column(db.String(500), nullable=True)

    source_ip = db.Column(db.String(64), nullable=True)
    hostname = db.Column(db.String(255), nullable=True)

    duration_ms = db.Column(db.Integer, nullable=True)
    request_id = db.Column(db.String(36), nullable=True, index=True)

    __table_args__ = (
        db.Index("ix_audit_server_timestamp", "server_id", "timestamp"),
        db.Index("ix_audit_user_timestamp", "user_id", "timestamp"),
    )

    user = db.relationship("User")
    server = db.relationship("McpServer")


class UserServerPermission(db.Model):
    """Explicit per-user server access policy.

    If a row exists, `is_allowed` decides whether the user may use that
    server. If no rows exist for a user yet (legacy users), behavior falls
    back to allow-all-enabled for backward compatibility.
    """

    __tablename__ = "user_server_permissions"

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), primary_key=True)
    server_id = db.Column(db.Integer, db.ForeignKey("mcp_servers.id"), primary_key=True)
    is_allowed = db.Column(db.Boolean, nullable=False, default=True)
    updated_at = db.Column(db.DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)

    user = db.relationship("User", back_populates="permissions")
    server = db.relationship("McpServer", back_populates="permissions")


class UserServerAccessRequest(db.Model):
    __tablename__ = "user_server_access_requests"

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), primary_key=True)
    server_id = db.Column(db.Integer, db.ForeignKey("mcp_servers.id"), primary_key=True)
    status = db.Column(db.String(20), nullable=False, default="pending", server_default="pending")
    requested_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)
    resolved_at = db.Column(db.DateTime(timezone=True), nullable=True)
    resolved_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        db.CheckConstraint("status IN ('pending', 'approved', 'denied')", name="ck_access_request_status"),
        db.Index("ix_access_requests_status_requested", "status", "requested_at"),
    )

    user = db.relationship(
        "User", back_populates="access_requests", foreign_keys=[user_id]
    )
    resolved_by = db.relationship(
        "User", back_populates="resolved_access_requests", foreign_keys=[resolved_by_id]
    )
    server = db.relationship(
        "McpServer", back_populates="access_requests", foreign_keys=[server_id]
    )


class ConfigTemplate(db.Model):
    """A reusable, admin-defined preset of server ACL + selection state,
    meant to be applied to one or more non-technical users so the admin
    doesn't have to configure each of them by hand from scratch. Templates
    never carry secret values — only which servers are allowed/denied and
    which of the allowed ones are pre-selected for the generated config;
    per-user credentials always go through secret_store/UserServerOverride
    exactly as if the admin had set them by hand after applying the
    template."""

    __tablename__ = "config_templates"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), unique=True, nullable=False, index=True)
    label = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow)
    updated_at = db.Column(db.DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)

    entries = db.relationship(
        "ConfigTemplateServer", back_populates="template", cascade="all, delete-orphan"
    )
    users = db.relationship("User", back_populates="config_template")


class ConfigTemplateServer(db.Model):
    """One row per server referenced by a ConfigTemplate: whether the
    server is allowed at all for users given this template, and — only
    meaningful when allowed — whether it should also be pre-selected
    (included in the generated config) for them."""

    __tablename__ = "config_template_servers"

    template_id = db.Column(db.Integer, db.ForeignKey("config_templates.id"), primary_key=True)
    server_id = db.Column(
        db.Integer, db.ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True
    )
    is_allowed = db.Column(db.Boolean, nullable=False, default=True)
    is_selected = db.Column(db.Boolean, nullable=False, default=False)

    template = db.relationship("ConfigTemplate", back_populates="entries")
    server = db.relationship("McpServer", back_populates="config_template_entries")


class ChatPreset(db.Model):
    """A named set of MCP servers for the web chat, so a user loads only the
    tools a task needs. It never changes the user's selection (what their
    Claude/Cline configs contain): the chat reaches the servers through
    chat-only relay tokens, with the usual enabled/ACL/credential checks.

    `scope`: ``private`` (owner only), ``users`` (owner + ChatPresetShare
    rows) or ``all`` (every user; only administrators may set it). A viewer
    only ever gets the servers they are themselves permitted to use."""

    __tablename__ = "chat_presets"

    SCOPES = ("private", "users", "all")

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    scope = db.Column(db.String(10), nullable=False, default="private")
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow)
    updated_at = db.Column(db.DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)

    owner = db.relationship("User", backref=db.backref("chat_presets", cascade="all, delete-orphan"))
    entries = db.relationship("ChatPresetServer", back_populates="preset", cascade="all, delete-orphan")
    shares = db.relationship("ChatPresetShare", back_populates="preset", cascade="all, delete-orphan")

    __table_args__ = (db.UniqueConstraint("owner_id", "name", name="uq_chat_preset_owner_name"),)

    @property
    def server_ids(self):
        return sorted(entry.server_id for entry in self.entries)


class ChatPresetServer(db.Model):
    __tablename__ = "chat_preset_servers"

    preset_id = db.Column(db.Integer, db.ForeignKey("chat_presets.id", ondelete="CASCADE"), primary_key=True)
    server_id = db.Column(db.Integer, db.ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True)

    preset = db.relationship("ChatPreset", back_populates="entries")
    server = db.relationship("McpServer", backref=db.backref("chat_preset_entries", cascade="all, delete-orphan"))


class ChatPresetShare(db.Model):
    __tablename__ = "chat_preset_shares"

    preset_id = db.Column(db.Integer, db.ForeignKey("chat_presets.id", ondelete="CASCADE"), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)

    preset = db.relationship("ChatPreset", back_populates="shares")
    user = db.relationship("User", backref=db.backref("chat_preset_shares", cascade="all, delete-orphan"))


@event.listens_for(McpServer, "before_insert")
def _assign_tool_prefix(mapper, connection, server):
    """Every new server gets its stable aggregate prefix (vitex#218)."""
    if server.tool_prefix:
        return
    table = McpServer.__table__
    taken = {row[0] for row in connection.execute(select(table.c.tool_prefix)) if row[0]}
    server.tool_prefix = tool_prefix_rules.unique(server.name, taken)



def _forget_chat_approvals(connection, permission):
    table = ChatToolApproval.__table__
    connection.execute(
        table.delete().where(
            table.c.user_id == permission.user_id, table.c.server_id == permission.server_id
        )
    )


@event.listens_for(UserServerPermission, "after_insert")
@event.listens_for(UserServerPermission, "after_update")
def _forget_chat_approvals_on_deny(mapper, connection, permission):
    """Access to a server taken away -> the user's "Always run" approvals for
    it go too, so granting access again does not bring them back (vitex#265).
    Calls are refused without access anyway; this only stops the resurrection."""
    if not permission.is_allowed:
        _forget_chat_approvals(connection, permission)


@event.listens_for(UserServerPermission, "after_delete")
def _forget_chat_approvals_on_removed_grant(mapper, connection, permission):
    _forget_chat_approvals(connection, permission)


# --- LLM gateway (llm_gateway.py): models on offer, their price, the ledger ---


class LlmModel(db.Model):
    """A model the LLM gateway offers. `alias` is the id clients send in
    `model`; `upstream_model` the id the upstream (llama-server router) knows.
    Prices are USD per million tokens - the unit Cline's `pricing` uses."""

    __tablename__ = "llm_models"

    id = db.Column(db.Integer, primary_key=True)
    alias = db.Column(db.String(150), nullable=False, unique=True, index=True)
    upstream_model = db.Column(db.String(255), nullable=False)
    # Which upstream serves it: "local" (LLM_UPSTREAM_*) or "openrouter".
    provider = db.Column(db.String(30), nullable=False, default="local", server_default="local")
    # True: `llm sync` keeps the prices in step with the provider's list (+ margin);
    # any manual price change turns it off.
    price_auto = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    display_name = db.Column(db.String(255), nullable=True)
    context_window = db.Column(db.Integer, nullable=True)
    max_input_tokens = db.Column(db.Integer, nullable=True)
    max_output_tokens = db.Column(db.Integer, nullable=True)
    supports_vision = db.Column(db.Boolean, nullable=False, default=False)
    # what llama.cpp last reported, so that `llm sync` acts only on a change
    vision_detected = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    # Reasoning controls the web chat offers: `reasoning_efforts` is a comma
    # separated list of `reasoning_effort` values the upstream accepts (e.g.
    # "low,medium,high"); `thinking_toggle` means thinking can be switched off
    # (chat_template_kwargs.enable_thinking=false, llama.cpp / vLLM).
    reasoning_efforts = db.Column(db.String(150), nullable=True)
    thinking_toggle = db.Column(db.Boolean, nullable=False, default=False)
    price_input = db.Column(db.Float, nullable=False, default=0.0)
    price_output = db.Column(db.Float, nullable=False, default=0.0)
    price_cache_read = db.Column(db.Float, nullable=False, default=0.0)
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    # False when `llm sync` found the upstream no longer lists the model: it is
    # hidden from clients but kept (the usage ledger refers to it).
    available = db.Column(db.Boolean, nullable=False, default=True)
    upstream_seen_at = db.Column(db.DateTime(timezone=True), nullable=True)
    is_default = db.Column(db.Boolean, nullable=False, default=False)
    sort = db.Column(db.Integer, nullable=False, default=0)
    updated_at = db.Column(db.DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)

    def efforts(self):
        """The reasoning_effort values offered, in the admin's order."""
        return parse_efforts(self.reasoning_efforts)

    def pricing(self):
        return {
            "input": self.price_input or 0.0,
            "output": self.price_output or 0.0,
            "cacheRead": self.price_cache_read or 0.0,
            "cacheWrite": 0.0,
            "currency": "USD",
            "unit": "1M tokens",
        }


class UserLlmModel(db.Model):
    """Models a user may use. A user with no row may use every enabled model."""

    __tablename__ = "user_llm_models"

    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    model_id = db.Column(db.Integer, db.ForeignKey("llm_models.id", ondelete="CASCADE"), primary_key=True)


class LlmBackend(db.Model):
    """One llama.cpp (OpenAI-compatible) machine behind the "local" provider of
    the LLM gateway (llm_backends.py). The row with `from_env` stands for
    LLM_UPSTREAM_*: its address and key are read from the configuration."""

    __tablename__ = "llm_backends"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(60), nullable=False, unique=True)
    base_url = db.Column(db.String(500), nullable=False, default="", server_default="")
    api_key_encrypted = db.Column(db.Text, nullable=True)
    # seconds; NULL = LLM_UPSTREAM_TIMEOUT
    timeout = db.Column(db.Float, nullable=True)
    # calls the machine works on at once (llama-server --parallel)
    max_parallel = db.Column(db.Integer, nullable=False, default=2, server_default="2")
    priority = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    enabled = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    from_env = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    last_sync_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_error = db.Column(db.String(500), nullable=True)

    models = db.relationship("LlmBackendModel", cascade="all, delete-orphan", lazy="selectin")


class LlmBackendModel(db.Model):
    """A model id one backend listed on `GET /models` at the last `llm sync`."""

    __tablename__ = "llm_backend_models"

    backend_id = db.Column(db.Integer, db.ForeignKey("llm_backends.id", ondelete="CASCADE"), primary_key=True)
    upstream_model = db.Column(db.String(255), primary_key=True)
    context_length = db.Column(db.Integer, nullable=True)
    seen_at = db.Column(db.DateTime(timezone=True), nullable=True)


class LlmInflight(db.Model):
    """A call a backend is working on. In the database because every gunicorn
    worker process has to see the load; a row left by a crashed process expires."""

    __tablename__ = "llm_inflight"

    id = db.Column(db.Integer, primary_key=True)
    backend_id = db.Column(db.Integer, db.ForeignKey("llm_backends.id", ondelete="CASCADE"), nullable=False,
                           index=True)
    started_at = db.Column(db.DateTime(timezone=True), default=_utcnow)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)


class McpJob(db.Model):
    """A generation queued through a server with a price (mcp_billing.py)."""

    __tablename__ = "mcp_jobs"
    __table_args__ = (db.UniqueConstraint("server_id", "job_id", name="uq_mcp_jobs_server_job"),)

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow, nullable=False)
    server_id = db.Column(db.Integer, db.ForeignKey("mcp_servers.id", ondelete="CASCADE"), nullable=False)
    # the row the call went to: a private instance, or the server itself
    relay_server_id = db.Column(db.Integer, db.ForeignKey("mcp_servers.id", ondelete="SET NULL"), nullable=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    job_id = db.Column(db.String(128), nullable=False)
    kind = db.Column(db.String(20), nullable=False)
    state = db.Column(db.String(20), nullable=False, default="pending", index=True)
    seconds = db.Column(db.Float, nullable=True)
    price_gpu_second = db.Column(db.Float, nullable=False)


class LlmUsage(db.Model):
    """One LLM call through the gateway (or the web chat): the billing ledger.
    Prices are copied at the time of the call so later price changes do not
    rewrite history."""

    __tablename__ = "llm_usage"

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    api_token_id = db.Column(db.Integer, db.ForeignKey("api_tokens.id", ondelete="SET NULL"), nullable=True)
    client = db.Column(db.String(150), nullable=True)
    model_alias = db.Column(db.String(150), nullable=False, index=True)
    endpoint = db.Column(db.String(50), nullable=False, default="chat/completions")
    status = db.Column(db.String(20), nullable=False, default="ok")
    prompt_tokens = db.Column(db.Integer, nullable=False, default=0)
    cached_tokens = db.Column(db.Integer, nullable=False, default=0)
    completion_tokens = db.Column(db.Integer, nullable=False, default=0)
    prompt_ms = db.Column(db.Float, nullable=True)
    predicted_ms = db.Column(db.Float, nullable=True)
    duration_ms = db.Column(db.Float, nullable=True)
    price_input = db.Column(db.Float, nullable=False, default=0.0)
    price_output = db.Column(db.Float, nullable=False, default=0.0)
    price_cache_read = db.Column(db.Float, nullable=False, default=0.0)
    cost_usd = db.Column(db.Float, nullable=False, default=0.0)
    # Which upstream served the call and what it reported charging (OpenRouter
    # usage.cost, USD) - to check our margin against.
    provider = db.Column(db.String(30), nullable=True)
    upstream_cost_usd = db.Column(db.Float, nullable=True)
    # name of the LlmBackend that served a "local" call
    backend = db.Column(db.String(60), nullable=True)
    # "training": paid with the user's data (training.py) - cost_usd is 0 and
    # list_cost_usd keeps what the call would have cost.
    billing_mode = db.Column(db.String(20), nullable=False, default="paid", server_default="paid")
    list_cost_usd = db.Column(db.Float, nullable=True)


class TrainingSample(db.Model):
    """One prompt and its answer, kept for model training with the user's
    consent (training.py). Never holds headers or credentials."""

    __tablename__ = "training_samples"

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    usage_id = db.Column(db.Integer, db.ForeignKey("llm_usage.id", ondelete="SET NULL"), nullable=True)
    source = db.Column(db.String(20), nullable=False)  # 'gateway' | 'web-chat'
    model_alias = db.Column(db.String(150), nullable=False)
    consent_version = db.Column(db.String(20), nullable=False)
    request_json = db.Column(db.Text, nullable=False)
    response_json = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), nullable=False, default="ok")  # 'ok' | 'aborted' | 'truncated'
    # calls of one conversation share it; answer_hash is what the next call is recognised by
    session_id = db.Column(db.String(32), nullable=True, index=True)
    answer_hash = db.Column(db.String(64), nullable=True, index=True)

    # SQLite does not enforce the foreign keys: the ORM has to take the results along
    replay_steps = db.relationship("TrainingReplayStep", back_populates="sample", cascade="all, delete-orphan")


class TrainingReplay(db.Model):
    """One run of captured samples against other models."""

    __tablename__ = "training_replays"

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    scope = db.Column(db.String(10), nullable=False, default="own")  # 'own' | 'all'
    models_json = db.Column(db.Text, nullable=False, default="[]")
    judge_model = db.Column(db.String(150), nullable=True)
    status = db.Column(db.String(20), nullable=False, default="queued")  # queued|running|done|cancelled
    started_at = db.Column(db.DateTime(timezone=True), nullable=True)
    finished_at = db.Column(db.DateTime(timezone=True), nullable=True)

    steps = db.relationship("TrainingReplayStep", back_populates="replay", cascade="all, delete-orphan")


class TrainingReplayStep(db.Model):
    """The answer of one model to one captured request, and its rating."""

    __tablename__ = "training_replay_steps"

    id = db.Column(db.Integer, primary_key=True)
    replay_id = db.Column(
        db.Integer, db.ForeignKey("training_replays.id", ondelete="CASCADE"), nullable=False, index=True
    )
    sample_id = db.Column(
        db.Integer, db.ForeignKey("training_samples.id", ondelete="CASCADE"), nullable=False, index=True
    )
    model_alias = db.Column(db.String(150), nullable=False)
    kind = db.Column(db.String(10), nullable=False, default="replayed")  # 'recorded' | 'replayed'
    status = db.Column(db.String(10), nullable=False, default="queued")  # queued|ok|error|skipped
    error = db.Column(db.String(500), nullable=True)
    response_json = db.Column(db.Text, nullable=True)
    finish_reason = db.Column(db.String(30), nullable=True)
    prompt_tokens = db.Column(db.Integer, nullable=True)
    completion_tokens = db.Column(db.Integer, nullable=True)
    prompt_ms = db.Column(db.Float, nullable=True)
    predicted_ms = db.Column(db.Float, nullable=True)
    duration_ms = db.Column(db.Float, nullable=True)
    checks_json = db.Column(db.Text, nullable=True)
    judge_verdict = db.Column(db.String(10), nullable=True)  # 'pass' | 'partial' | 'fail'
    judge_note = db.Column(db.Text, nullable=True)
    verdict = db.Column(db.String(10), nullable=True)  # the human one, same codes
    note = db.Column(db.Text, nullable=True)
    rated_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    rated_at = db.Column(db.DateTime(timezone=True), nullable=True)

    replay = db.relationship("TrainingReplay", back_populates="steps")
    sample = db.relationship("TrainingSample", back_populates="replay_steps")
