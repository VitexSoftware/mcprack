"""Single source-of-truth switch between Vaultwarden and a local encrypted
fallback store for MCP server secrets.

Design:
- A server's *secret* keys (declared via env_var_names, plus auth_env_key for
  network servers) are the only things that ever touch Vaultwarden or the
  local encrypted fallback. Everything else (server.env_config) is plain
  config and lives directly in the app DB — no Vaultwarden round-trip.
- Which backend is authoritative is decided purely by configuration, not by
  live reachability: BW_SERVER set -> Vaultwarden is the source of truth,
  and an unreachable Vaultwarden is a hard error (no silent fallback to the
  local store on an unplanned outage). BW_SERVER unset -> the local
  Fernet-encrypted column is the source of truth.
- A server with no declared secret keys never touches either backend.
- Switching between the two modes is a deliberate admin action
  (migrate_local_to_vaultwarden / snapshot_vaultwarden_to_local), never an
  automatic fallback.
"""

import base64
import functools
import hashlib
import hmac
import json
import logging
import os
import tempfile
import time

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from flask import current_app

from . import audit
from . import config_macros
from . import env_policy
from . import vaultwarden

logger = logging.getLogger(__name__)

_KEY_SALT = b"mcprack-secret-storage-v1"

# Shared with app.py's startup guard - the one literal string that means
# "nobody has set a real SECRET_KEY yet" everywhere it's checked.
INSECURE_DEFAULT_SECRET_KEY = "dev-insecure-secret-change-me"


class SecretStoreError(RuntimeError):
    pass


def public_error(exc):
    """The text of `exc` that may be shown to an end user. A Vaultwarden
    failure carries commands, item names and host details that belong in the
    log, so users get a generic sentence; other messages (e.g. the override
    policy's "pick another name") are written for the user."""
    if isinstance(exc, vaultwarden.VaultwardenError):
        return vaultwarden.PUBLIC_MESSAGE
    return str(exc)


def is_vaultwarden_configured():
    return bool(current_app.config.get("BW_SERVER"))


# Cache of Vaultwarden-resolved secrets, keyed by "server_id:user_id". mcprack
# runs multiple gunicorn worker *processes* (see debian/mcprack.service), so
# this has to be shared state on disk, not an in-memory/per-process dict -
# otherwise each worker pays its own full `bw` round-trip the first time it
# happens to handle a given server/user, and several of those colliding after
# a restart (each worker cold at once) is exactly what caused repeated
# "Vaultwarden is busy" lock-timeout failures even with a cache in place. It
# lives next to vaultwarden's own lock file in BITWARDENCLI_APPDATA_DIR - the
# same already-restricted directory that holds `bw`'s own unlocked-vault
# state, so this doesn't introduce a new trust boundary, just one more
# mode-600 file in an existing sensitive one. See resolve_server_env() for
# why this exists at all - every proxied MCP request calls it, and each `bw`
# CLI round-trip is expensive (measured ~9-13s end to end).
def _env_cache_path():
    appdata_dir = current_app.config["BITWARDENCLI_APPDATA_DIR"]
    os.makedirs(appdata_dir, exist_ok=True)
    return os.path.join(appdata_dir, ".mcprack-env-cache.json")


def _load_env_cache():
    # Encrypted at rest with the same SECRET_KEY-derived Fernet key used for
    # local-fallback secret storage below (_encrypt/_decrypt) - app.py
    # refuses to start mcprack at all without a real SECRET_KEY, so this is
    # always available. A file-level 600 perm alone would still leave
    # resolved secrets sitting in plaintext for up to BW_ENV_CACHE_TTL
    # seconds; this closes that gap even if the file ever got copied out
    # (backup, snapshot, misconfigured perms) during that window.
    try:
        with open(_env_cache_path()) as f:
            blob = f.read()
    except (FileNotFoundError, OSError):
        return {}
    try:
        return _decrypt(blob)
    except SecretStoreError:
        return {}


def _save_env_cache(cache):
    path = _env_cache_path()
    blob = _encrypt(cache)
    fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".env-cache-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(blob)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)  # atomic - readers never see a partial file
    except BaseException:
        os.unlink(tmp_path)
        raise


def _env_cache_key(server, user):
    return f"{server.id}:{user.id if user is not None else ''}"


def _stale_grace_seconds():
    return float(current_app.config.get("BW_ENV_CACHE_STALE_GRACE", 86400.0))


def _get_cached_secrets(key, stale_grace=0.0):
    """(admin default secrets, the user's own secrets) cached for `key`, or
    None. The two layers are cached apart so the rule in _compose_env() also
    holds on a cache hit. An entry written by an older version (one flat,
    merged dict) cannot be split, so it counts as a miss.

    `stale_grace` accepts an entry that expired up to that many seconds ago -
    only for _stale_fallback(), when Vaultwarden cannot be asked right now."""
    entry = _load_env_cache().get(key)
    if entry is None:
        return None
    expires_at, values = entry
    if time.time() >= expires_at + stale_grace:
        return None
    if not (isinstance(values, dict) and set(values) == {"d", "u"}
            and isinstance(values["d"], dict) and isinstance(values["u"], dict)):
        return None
    return values["d"], values["u"]


def _set_cached_secrets_many(entries):
    """Store several {key: (default_values, user_values)} in one cache
    rewrite, dropping entries that are past even the stale grace period so
    the file does not grow without bound."""
    if not entries:
        return
    now = time.time()
    ttl = float(current_app.config.get("BW_ENV_CACHE_TTL", 60.0))
    grace = _stale_grace_seconds()
    cache = {
        k: v for k, v in _load_env_cache().items()
        if isinstance(v, list) and len(v) == 2 and isinstance(v[0], (int, float)) and v[0] + grace > now
    }
    for key, (default_values, user_values) in entries.items():
        cache[key] = [now + ttl, {"d": dict(default_values or {}), "u": dict(user_values or {})}]
    _save_env_cache(cache)


def _set_cached_secrets(key, default_values, user_values=None):
    _set_cached_secrets_many({key: (default_values, user_values)})


def _stale_fallback(key, server, user, exc):
    """Layers from an expired cache entry when Vaultwarden could not be asked
    (lock wait exceeded, `bw` timed out, server unreachable) - or None.

    The cache only ever holds values Vaultwarden itself returned, and every
    secret write in mcprack drops the affected entries (_invalidate_cached_
    secrets), so a stale entry is what Vaultwarden said before nobody here
    changed it. Serving it beats failing a client's connect with a 502 just
    because a burst of cold requests queued up on the single `bw` lock."""
    layers = _get_cached_secrets(key, stale_grace=_stale_grace_seconds())
    if layers is not None:
        logger.warning(
            "Vaultwarden unavailable for server %s (user %s), serving cached credentials: %s",
            server.name,
            user.id if user is not None else "-",
            exc,
        )
    return layers


def _invalidate_cached_secrets(server_id=None, user_id=None):
    cache = _load_env_cache()
    if server_id is None:
        cache = {}
    elif user_id is None:
        prefix = f"{server_id}:"
        cache = {k: v for k, v in cache.items() if not k.startswith(prefix)}
    else:
        cache.pop(f"{server_id}:{user_id}", None)
    _save_env_cache(cache)


@functools.lru_cache(maxsize=4)
def _fernet_for_key(secret_key):
    derived = hmac.new(secret_key.encode(), _KEY_SALT, hashlib.sha256).digest()
    return Fernet(base64.urlsafe_b64encode(derived))


def _fernet():
    """Encrypts with SECRET_KEY, decrypts with it or any SECRET_KEY_FALLBACKS
    entry (so a rotated key does not orphan the stored secrets)."""
    secret_key = current_app.config.get("SECRET_KEY", "")
    if not secret_key or secret_key == INSECURE_DEFAULT_SECRET_KEY:
        raise SecretStoreError(
            "Cannot use local encrypted secret storage: SECRET_KEY is unset or still the "
            "insecure default ('dev-insecure-secret-change-me'). Set a real SECRET_KEY in "
            "/etc/mcprack/env first."
        )
    fallbacks = current_app.config.get("SECRET_KEY_FALLBACKS") or []
    return MultiFernet([_fernet_for_key(secret_key), *[_fernet_for_key(old) for old in fallbacks]])


def _encrypt(values):
    payload = json.dumps(values or {}).encode()
    return _fernet().encrypt(payload).decode()


def _decrypt(blob):
    if not blob:
        return {}
    try:
        raw = _fernet().decrypt(blob.encode())
    except InvalidToken as exc:
        raise SecretStoreError(
            "Locally stored secrets could not be decrypted (SECRET_KEY changed since they "
            "were saved?)."
        ) from exc
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def server_needs_secrets(server):
    """Whether this server has any declared secret keys at all. If not,
    neither Vaultwarden nor the local encrypted store is ever touched."""
    if server.env_var_names:
        return True
    if server.url and server.auth_env_key:
        return True
    return False


def resolve_server_env(server, user=None):
    """Non-secret config (server.env_config) merged with admin secrets,
    then the user's personal non-secret and secret overrides on top.
    The single entry point callers should use instead of touching
    vaultwarden.py or the local encrypted columns directly."""
    from .models import UserServerOverride

    override_row = None
    if user is not None:
        override_row = UserServerOverride.query.filter_by(
            user_id=user.id, server_id=server.id
        ).first()

    default_secrets, user_secrets = {}, {}

    # A user may add a secret key to a server the admin declared none for, so
    # an override row is reason enough to look. With Vaultwarden the values
    # live there and env_secrets_encrypted stays empty, which is why the row's
    # mere existence - not its column - is what counts.
    if server_needs_secrets(server) or (
        override_row is not None
        and (bool(override_row.env_secrets_encrypted) or is_vaultwarden_configured())
    ):
        if is_vaultwarden_configured():
            key = _env_cache_key(server, user)
            layers = _get_cached_secrets(key)
            if layers is None:
                try:
                    layers = _resolve_uncached(server, user, key)
                except vaultwarden.VaultwardenError as exc:
                    layers = _stale_fallback(key, server, user, exc)
                    if layers is None:
                        raise
            default_secrets, user_secrets = layers
        else:
            if server.env_secrets_encrypted:
                default_secrets = _decrypt(server.env_secrets_encrypted)
            if override_row and override_row.env_secrets_encrypted:
                user_secrets = _decrypt(override_row.env_secrets_encrypted)

    user_non_secret = override_row.env_config if override_row else {}
    return _compose_env(server, default_secrets, user_secrets, user_non_secret)


def _resolve_uncached(server, user, key):
    """Secret layers for `server` straight from Vaultwarden, under the
    cross-process `bw` lock, and cached before the lock is released.

    The lock is taken directly (not via vaultwarden.session(), which would
    unlock() first) so the shared cache can be re-checked *after* getting
    exclusive access: whoever held it may have resolved this very entry.

    A client connecting opens all of its servers at once, and each one is a
    separate request that would otherwise take its own several-second `bw`
    round trip in turn, so the last of them queues past BW_LOCK_TIMEOUT and
    fails. When the user has other selected servers that are not cached
    either, they are resolved here too, in the same unlock with one
    `bw list items`, and the requests still waiting find them cached."""
    with vaultwarden._serialized():
        layers = _get_cached_secrets(key)
        if layers is not None:
            return layers
        siblings = _uncached_sibling_servers(server, user)
        if not siblings:
            with vaultwarden.opened_for_reading() as source:
                layers = vaultwarden.resolve_env_layers(source, server, user=user)
            _set_cached_secrets(key, *layers)
            return layers
        with vaultwarden.opened_for_reading() as source:
            notes = vaultwarden.list_notes(source)
        resolved = _cache_from_notes([server, *siblings], user, notes)
    return resolved[server.id]


def _uncached_sibling_servers(server, user):
    """The user's other selected, enabled servers whose secrets come from
    Vaultwarden and are not cached yet - the ones their client is about to
    ask for alongside `server`."""
    if user is None:
        return []
    from .models import McpServer, UserServerOverride, UserServerSelection

    candidates = (
        McpServer.query.join(UserServerSelection, UserServerSelection.server_id == McpServer.id)
        .filter(
            UserServerSelection.user_id == user.id,
            McpServer.enabled.is_(True),
            McpServer.id != server.id,
        )
        .all()
    )
    if not candidates:
        return []
    with_override = {
        row.server_id
        for row in UserServerOverride.query.filter(
            UserServerOverride.user_id == user.id,
            UserServerOverride.server_id.in_([s.id for s in candidates]),
        ).all()
    }
    return [
        s for s in candidates
        if (server_needs_secrets(s) or s.id in with_override)
        and _get_cached_secrets(_env_cache_key(s, user)) is None
    ]


def _cache_from_notes(servers, user, notes):
    """Split one `vaultwarden.list_notes()` result into each server's
    (defaults, user override) layers, cache them all in one write and
    return {server.id: layers}. Call while still holding the `bw` lock, so
    requests queued behind it see the entries instead of re-fetching."""
    resolved, learned = {}, False
    for server in servers:
        default = notes.get(server.vault_item)
        default_values = vaultwarden.parse_notes(default[1]) if default else {}
        user_values = {}
        if user is not None:
            override = notes.get(f"{server.user_vault_item}-user-{user.username}")
            if override:
                user_values = vaultwarden.parse_notes(override[1])
        audit.log_audit_event("credential_access", "success", user=user, server=server)
        resolved[server.id] = (default_values, user_values)
        if default and server.vault_item_id != default[0]:
            server.vault_item_id = default[0]
            learned = True
    _set_cached_secrets_many(
        {_env_cache_key(server, user): resolved[server.id] for server in servers}
    )
    if learned:
        from .extensions import db

        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            logger.warning("could not persist learned vault item ids", exc_info=True)
    return resolved


def _repoints_endpoint(baseline, user_values):
    """Whether the user's override sets an endpoint-like key (ZABBIX_URL,
    MASTODON_INSTANCE, ...) to something other than what the admin
    configured."""
    return any(
        env_policy.is_endpoint_key(name) and value != baseline.get(name)
        for name, value in user_values.items()
    )


def _compose_env(server, default_secrets, user_secrets, user_non_secret):
    """The environment handed to a server process: the admin's plain config,
    the admin's shared secrets, then the user's own secrets and plain values
    on top.

    Shared secrets belong to the endpoint they were issued for. A user who
    re-points that endpoint (ZABBIX_URL=https://their.host) must not receive
    the admin's token along with it - the server would send it straight to
    the host they chose (docs/AUDIT-2026-11.md A-09) - so in that case the
    shared secrets are withheld and the user supplies their own."""
    admin_env = dict(server.env_config or {})
    user_secrets = _drop_denied(server, user_secrets)
    user_non_secret = _drop_denied(server, user_non_secret)
    user_values = {**user_secrets, **user_non_secret}
    if default_secrets and _repoints_endpoint({**admin_env, **default_secrets}, user_values):
        logger.info(
            "withholding the shared secrets of server '%s' from a user who overrides its endpoint",
            server.name,
        )
        default_secrets = {}

    env = dict(admin_env)
    env.update(default_secrets)
    env.update(user_secrets)
    # User's non-secret overrides take precedence over inherited admin config
    env.update(user_non_secret)
    # Installation-wide macros (`{MCPRACK_LLM_URL}`) are expanded on every
    # read; per-user macros (`{{MCPRACK_LLM_KEY}}`) need the spawn context and
    # stay literal here (see user_proxy._expand_user_macros).
    return config_macros.expand_instance_env(env)


def _drop_denied(server, values):
    """A user's stored override layer without the variable names env_policy
    forbids: rows saved before the policy existed must not reach a process."""
    clean, dropped = env_policy.strip_denied(values)
    if dropped:
        logger.warning(
            "ignoring forbidden variable name(s) %s in a user's stored configuration of server '%s'",
            ", ".join(sorted(dropped)),
            server.name,
        )
    return clean


def _user_override_configs(user, server_ids):
    """{server_id: non-secret override dict} for one user in a single query.
    resolve_server_envs()'s whole point is one round trip for N servers, so
    this must not become a per-server lookup."""
    if user is None or not server_ids:
        return {}
    from .models import UserServerOverride

    rows = UserServerOverride.query.filter(
        UserServerOverride.user_id == user.id,
        UserServerOverride.server_id.in_(server_ids),
    ).all()
    return {row.server_id: row.env_config for row in rows if row.env_config}


def resolve_server_envs(servers, user=None):
    """resolve_server_env() for many servers at once: {server.id: env or
    exception}. Everything not already cached is resolved under ONE lock
    cycle with ONE unlock, ONE `bw list items` and ONE lock - instead of an
    unlock/lookup/lock round trip (each several seconds) per server - so a
    pass over N servers holds Vaultwarden's lock for about as long as one
    resolution. A failure is returned per server, never raised."""
    servers = list(servers)
    overrides = _user_override_configs(user, [server.id for server in servers])
    results, pending = {}, []
    for server in servers:
        try:
            if not server_needs_secrets(server) or not is_vaultwarden_configured():
                results[server.id] = resolve_server_env(server, user=user)
                continue
            layers = _get_cached_secrets(_env_cache_key(server, user))
        except Exception as exc:  # e.g. local-store decrypt failure
            results[server.id] = exc
            continue
        if layers is None:
            pending.append(server)
        else:
            results[server.id] = _compose_env(server, *layers, overrides.get(server.id, {}))
    if not pending:
        return results

    try:
        with vaultwarden._serialized():
            # Another worker may have filled the cache while we waited.
            todo = []
            for server in pending:
                layers = _get_cached_secrets(_env_cache_key(server, user))
                if layers is None:
                    todo.append(server)
                else:
                    results[server.id] = _compose_env(server, *layers, overrides.get(server.id, {}))
            if todo:
                with vaultwarden.opened_for_reading() as source:
                    notes = vaultwarden.list_notes(source)
                # Cached before the lock is released, so requests queued
                # behind it find these entries instead of re-fetching.
                resolved = _cache_from_notes(todo, user, notes)
                for server in todo:
                    results[server.id] = _compose_env(
                        server, *resolved[server.id], overrides.get(server.id, {})
                    )
    except (vaultwarden.VaultwardenError, SecretStoreError) as exc:
        for server in pending:
            if server.id in results:
                continue
            layers = None
            if isinstance(exc, vaultwarden.VaultwardenError):
                layers = _stale_fallback(_env_cache_key(server, user), server, user, exc)
            results[server.id] = (
                exc if layers is None else _compose_env(server, *layers, overrides.get(server.id, {}))
            )
    return results


def load_server_secrets(server):
    """The admin-default secret values for a server, from whichever backend
    is currently authoritative."""
    if not server_needs_secrets(server) and not server.env_secrets_encrypted:
        return {}
    if is_vaultwarden_configured():
        with vaultwarden.read_session() as sess:
            return vaultwarden.get_notes(sess, server.vault_item, item_id=server.vault_item_id)
    return _decrypt(server.env_secrets_encrypted)


def save_server_secrets(server, values):
    """Save the admin-default secret values for a server."""
    if server.is_instance:
        # an instance shares the parent's item: writing would replace it
        raise SecretStoreError("A private instance has no defaults of its own; change the parent server")
    if is_vaultwarden_configured():
        with vaultwarden.session() as sess:
            vaultwarden.set_notes(sess, server.vault_item, values)
        server.env_secrets_encrypted = None
    else:
        server.env_secrets_encrypted = _encrypt(values) if values else None
    # Defaults changed - invalidate every cached resolution for this server,
    # since every user's merged env includes these defaults.
    _invalidate_cached_secrets(server_id=server.id)
    for instance in server.instances:
        _invalidate_cached_secrets(server_id=instance.id)


def load_user_override_secrets(server, user):
    from .models import UserServerOverride

    override_row = UserServerOverride.query.filter_by(
        user_id=user.id, server_id=server.id
    ).first()
    if not override_row:
        return {}
    if is_vaultwarden_configured():
        override_item = f"{server.user_vault_item}-user-{user.username}"
        with vaultwarden.read_session() as sess:
            return vaultwarden.get_notes(sess, override_item)
    return _decrypt(override_row.env_secrets_encrypted)


def save_user_override_secrets(server, user, values):
    from .extensions import db
    from .models import UserServerOverride

    override_row = UserServerOverride.query.filter_by(
        user_id=user.id, server_id=server.id
    ).first()

    if is_vaultwarden_configured():
        override_item = f"{server.user_vault_item}-user-{user.username}"
        with vaultwarden.session() as sess:
            vaultwarden.set_notes(sess, override_item, values)
        if not override_row:
            override_row = UserServerOverride(user_id=user.id, server_id=server.id)
            db.session.add(override_row)
        override_row.env_secrets_encrypted = None
    else:
        if not override_row:
            override_row = UserServerOverride(user_id=user.id, server_id=server.id)
            db.session.add(override_row)
        override_row.env_secrets_encrypted = _encrypt(values)
    _invalidate_cached_secrets(server_id=server.id, user_id=user.id)


def delete_user_override_secrets(server, user):
    from .extensions import db
    from .models import UserServerOverride

    if is_vaultwarden_configured():
        override_item = f"{server.user_vault_item}-user-{user.username}"
        with vaultwarden.session() as sess:
            vaultwarden.delete_item(sess, override_item)

    override_row = UserServerOverride.query.filter_by(
        user_id=user.id, server_id=server.id
    ).first()
    if override_row:
        db.session.delete(override_row)
    _invalidate_cached_secrets(server_id=server.id, user_id=user.id)


def override_key_is_secret(server, key, secret_keys=()):
    """The one place that decides whether a user override key belongs in the
    secret store. Every path that writes an override - the row editor, the
    no-JS textarea, the JSON API, the CLI - must ask this, or the same key
    ends up encrypted on one path and in plain `env_config_json` on another.

    `secret_keys` carries the keys that are *already* stored as secrets.
    A user may mark any key sensitive in the editor, and that choice is
    invisible to the name heuristic, so without it a later CLI or API write
    would silently demote a live credential to plaintext."""
    from .env_detection import looks_sensitive_name

    return (
        key in set(server.env_var_names)
        or key in secret_keys
        or looks_sensitive_name(key)
    )


def split_override_values(server, values, secret_keys=()):
    """Raw {KEY: value} - from the JSON API, the CLI, or the editors' no-JS
    textarea fallback - split into (non_secret, secret), classified by
    override_key_is_secret() so one key is classified identically whichever
    path set it."""
    non_secret, secret = {}, {}
    for key, value in values.items():
        if override_key_is_secret(server, key, secret_keys):
            secret[key] = value
        else:
            non_secret[key] = value
    return non_secret, secret


def load_user_override(server, user):
    """Returns (non_secret_dict, secret_dict) for user's personal overrides."""
    from .models import UserServerOverride

    override_row = UserServerOverride.query.filter_by(
        user_id=user.id, server_id=server.id
    ).first()
    non_secret = dict(override_row.env_config) if override_row else {}
    secret = load_user_override_secrets(server, user)
    return non_secret, secret


def save_user_override(server, user, non_secret, secret):
    """Save user's personal overrides: non-secret config directly in DB,
    and secret config in Vaultwarden or local encrypted store."""
    from .extensions import db
    from .models import UserServerOverride

    # Last line of defence (A-02): the entry points validate on the way in,
    # but whatever calls this must not be able to store a variable that
    # changes how the server process starts.
    try:
        env_policy.require_valid_override(server, {**non_secret, **secret})
    except env_policy.EnvPolicyError as exc:
        raise SecretStoreError(str(exc)) from exc

    override_row = UserServerOverride.query.filter_by(
        user_id=user.id, server_id=server.id
    ).first()

    if not non_secret and not secret:
        if override_row:
            delete_user_override(server, user)
        return

    # Whether a secret could already be stored for this pair. With
    # Vaultwarden the values live there and env_secrets_encrypted stays
    # empty, so an existing row is all we can go on - erring towards the
    # teardown below, which must not leave a stale Vaultwarden item behind
    # when a user clears their last secret.
    had_secrets = override_row is not None and (
        bool(override_row.env_secrets_encrypted) or is_vaultwarden_configured()
    )

    if not override_row:
        override_row = UserServerOverride(user_id=user.id, server_id=server.id)
        db.session.add(override_row)

    override_row.env_config = non_secret or {}

    if secret:
        save_user_override_secrets(server, user, secret)
    elif had_secrets:
        # Only when something was actually stored before: an unlock/lock
        # cycle costs seconds, and deleting an item that never existed is a
        # no-op worth skipping on every non-secret save.
        if is_vaultwarden_configured():
            override_item = f"{server.user_vault_item}-user-{user.username}"
            with vaultwarden.session() as sess:
                vaultwarden.delete_item(sess, override_item)
        override_row.env_secrets_encrypted = None

    _invalidate_cached_secrets(server_id=server.id, user_id=user.id)


def delete_user_override(server, user):
    """Drop every personal override - secret and non-secret - for user+server.
    Deleting the UserServerOverride row takes env_config_json with it, so the
    secret-store teardown is all this needs to do; it exists as its own name
    because callers reverting a user to the admin defaults should not have to
    know that."""
    delete_user_override_secrets(server, user)


# --- Migration actions ------------------------------------------------------


def migrate_local_to_vaultwarden():
    """Move everything currently stored in the local encrypted fallback into
    Vaultwarden. Call this once Vaultwarden has been newly configured and is
    reachable — each write is verified before the local copy is cleared, so
    a failure on one server never loses data. Returns
    {"moved": [label, ...], "failed": [(label, error), ...]}."""
    from .extensions import db
    from .models import McpServer, UserServerOverride

    if not is_vaultwarden_configured():
        raise SecretStoreError("Vaultwarden is not configured — nothing to migrate to.")

    moved, failed = [], []
    with vaultwarden.session() as sess:
        # instances only hold a copy of their parent's defaults
        for server in McpServer.query.filter(
            McpServer.env_secrets_encrypted.isnot(None), McpServer.parent_id.is_(None)
        ).all():
            label = f"server '{server.name}' defaults"
            try:
                values = _decrypt(server.env_secrets_encrypted)
                vaultwarden.set_notes(sess, server.vault_item, values)
                server.env_secrets_encrypted = None
                moved.append(label)
            except (vaultwarden.VaultwardenError, SecretStoreError) as exc:
                failed.append((label, str(exc)))

        for row in UserServerOverride.query.filter(
            UserServerOverride.env_secrets_encrypted.isnot(None)
        ).all():
            server = row.server
            label = f"'{server.name}' override for user #{row.user_id}"
            try:
                values = _decrypt(row.env_secrets_encrypted)
                override_item = f"{server.user_vault_item}-user-{row.user.username}"
                vaultwarden.set_notes(sess, override_item, values)
                row.env_secrets_encrypted = None
                moved.append(label)
            except (vaultwarden.VaultwardenError, SecretStoreError) as exc:
                failed.append((label, str(exc)))

    db.session.commit()
    _invalidate_cached_secrets()
    return {"moved": moved, "failed": failed}


def snapshot_vaultwarden_to_local():
    """Copy everything currently in Vaultwarden into the local encrypted
    store, WITHOUT touching Vaultwarden's copy — preparation for a planned
    Vaultwarden outage. Vaultwarden stays the source of truth until the
    admin deliberately unsets BW_SERVER. Returns
    {"copied": [label, ...], "failed": [(label, error), ...]}."""
    from .extensions import db
    from .models import McpServer, UserServerOverride

    if not is_vaultwarden_configured():
        raise SecretStoreError("Vaultwarden is not configured — nothing to snapshot from.")

    copied, failed = [], []
    with vaultwarden.session() as sess:
        for server in McpServer.query.filter(McpServer.parent_id.is_(None)).all():
            if not server_needs_secrets(server):
                continue
            label = f"server '{server.name}' defaults"
            try:
                values = vaultwarden.get_notes(sess, server.vault_item)
                server.env_secrets_encrypted = _encrypt(values) if values else None
                copied.append(label)
            except (vaultwarden.VaultwardenError, SecretStoreError) as exc:
                failed.append((label, str(exc)))

        for row in UserServerOverride.query.all():
            server = row.server
            label = f"'{server.name}' override for user #{row.user_id}"
            try:
                override_item = f"{server.user_vault_item}-user-{row.user.username}"
                values = vaultwarden.get_notes(sess, override_item)
                row.env_secrets_encrypted = _encrypt(values) if values else None
                copied.append(label)
            except (vaultwarden.VaultwardenError, SecretStoreError) as exc:
                failed.append((label, str(exc)))

    db.session.commit()
    return {"copied": copied, "failed": failed}
