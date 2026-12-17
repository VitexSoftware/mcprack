"""Thin subprocess wrapper around the `bw` (Bitwarden/Vaultwarden) CLI.

Mirrors the exact mechanism already used by the `mcp_rack` Ansible role
(`mcp-rack-run.sh.j2`, `mcp_store_credentials.yml`): configure server, log in
with an API key, unlock with the master password to get a session token, then
read/write a Secure Note's `notes` field as plain `KEY=value` lines.

No secret value is ever written to mcprack's own database — this module is
the only place mcprack talks to Vaultwarden, and callers pass resolved dicts
around in memory only for the lifetime of a single request.
"""

import base64
import contextlib
import fcntl
import json
import logging
import os
import subprocess
import time

from flask import current_app

from . import audit
from . import health
from . import telemetry
from . import vaultwarden_api

logger = logging.getLogger(__name__)


# What an end user is told when the credential store misbehaves. The detail
# (command, stderr, host names) goes to the log and, redacted, to admins; it
# must not reach somebody who merely clicked "save".
PUBLIC_MESSAGE = (
    "The credential store (Vaultwarden) is not responding properly right now. "
    "Try again in a moment; if it keeps failing, contact an administrator."
)


class VaultwardenError(RuntimeError):
    pass


def _env():
    cfg = current_app.config
    return {
        "BW_CLIENTID": cfg["BW_CLIENTID"],
        "BW_CLIENTSECRET": cfg["BW_CLIENTSECRET"],
        "BW_PASSWORD": cfg["BW_PASSWORD"],
        "BITWARDENCLI_APPDATA_DIR": cfg["BITWARDENCLI_APPDATA_DIR"],
        # bw needs a PATH/HOME to run at all
        "PATH": "/usr/bin:/bin",
        "HOME": cfg["BITWARDENCLI_APPDATA_DIR"],
        # Fail fast instead of blocking on stdin if something we didn't
        # anticipate makes `bw` want to prompt interactively (e.g. a stale
        # session from a concurrent request leaving the vault locked) — a
        # hung subprocess under gunicorn just burns a worker until its
        # request timeout kills it, with no useful error at all.
        "BW_NOINTERACTION": "true",
    }


def _lock_file_path():
    appdata_dir = current_app.config["BITWARDENCLI_APPDATA_DIR"]
    os.makedirs(appdata_dir, exist_ok=True)
    return os.path.join(appdata_dir, ".mcprack-bw.lock")


def _bw_lock_timeout_seconds():
    return float(current_app.config.get("BW_LOCK_TIMEOUT", 8.0))


@contextlib.contextmanager
def _serialized():
    """Cross-process mutex around a chunk of `bw` CLI calls.

    The `bw` CLI's local state directory is not safe for concurrent
    unlock/lock cycles: `bw lock` clears the encryption key for *all* local
    state in `BITWARDENCLI_APPDATA_DIR`, not just one session. With multiple
    gunicorn workers sharing one appdata dir, one worker finishing its
    request (and locking) can yank the vault out from under a different
    worker that's still mid-request with an earlier session — which is
    exactly what caused a worker to hang waiting on an unexpected
    interactive prompt. Serializing access here trades a little latency
    under concurrency for correctness.
    """
    deadline = time.monotonic() + _bw_lock_timeout_seconds()
    with open(_lock_file_path(), "w") as lock_file:
        while True:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    wait = _bw_lock_timeout_seconds()
                    raise VaultwardenError(
                        f"Vaultwarden is busy (lock wait exceeded {wait:.1f}s)"
                    )
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def _bw_bin():
    return current_app.config["BW_BIN"]


def _bw_timeout_seconds():
    # Reduced from 12s to 8s to prevent gunicorn worker timeouts (30s default)
    # If bw commands consistently timeout, the Vaultwarden configuration or network
    # connectivity needs to be investigated
    return float(current_app.config.get("BW_COMMAND_TIMEOUT", 8.0))


def _item_name(item_name):
    return item_name


def _redactor(session):
    """A function that masks everything secret in a piece of text: the
    session key, the master password and the API client secret."""
    cfg = current_app.config
    secrets_ = [s for s in (session, cfg.get("BW_PASSWORD"), cfg.get("BW_CLIENTSECRET")) if s and len(s) > 3]

    def redact(text):
        for secret in secrets_:
            text = text.replace(secret, "***")
        return text

    return redact


def _run(args, input_text=None, check=True, session=None):
    """Run `bw`. The session key (if any) is handed over in BW_SESSION, never
    on the command line - argv is visible to every local user through ps and
    /proc, and used to end up in exception messages (docs/AUDIT-2026-11.md
    B-01). Everything that is logged or raised is redacted."""
    timeout = _bw_timeout_seconds()
    redact = _redactor(session)
    cmd_str = " ".join(args)
    logger.debug(f"Running: bw {cmd_str} (timeout={timeout}s)")

    env = _env()
    if session:
        env["BW_SESSION"] = session

    try:
        result = subprocess.run(
            [_bw_bin(), *args],
            input=input_text,
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
        )
        logger.debug(f"bw {cmd_str}: returncode={result.returncode}")
    except subprocess.TimeoutExpired as exc:
        logger.error(f"bw {cmd_str} timed out after {timeout:.1f}s")
        raise VaultwardenError(
            f"bw {cmd_str} timed out after {timeout:.1f}s"
        ) from exc

    if check and result.returncode != 0:
        error_msg = redact(result.stderr.strip() or result.stdout.strip())
        logger.error(f"bw {cmd_str} failed: {error_msg}")
        raise VaultwardenError(
            f"bw {cmd_str} failed: {error_msg}"
        )
    return result


_configured_servers = set()


def _ensure_server(server):
    """Point `bw` at `server`, once per process.

    `bw config server` is persisted in the appdata dir, so repeating it on
    every request only costs a node startup (and, on newer CLIs, a network
    round trip). A timeout here is tolerated and retried next time: if the
    server is genuinely unreachable, the following login/unlock reports it.
    """
    key = (current_app.config["BITWARDENCLI_APPDATA_DIR"], server)
    if key in _configured_servers:
        return
    try:
        result = _run(["config", "server", server], check=False)
    except VaultwardenError as exc:
        logger.warning(f"bw config server not confirmed, continuing: {exc}")
        return
    if result.returncode == 0:
        _configured_servers.add(key)


def unlock():
    """Configure server, log in with API key (idempotent), unlock the vault.
    Returns a session token string."""
    cfg = current_app.config
    
    # Validate configuration
    if not cfg.get("BW_SERVER"):
        raise VaultwardenError("BW_SERVER is not configured")
    if not cfg.get("BW_PASSWORD"):
        raise VaultwardenError("BW_PASSWORD is not configured")
    
    try:
        _ensure_server(cfg["BW_SERVER"])

        status = _run(["status", "--raw"], check=False)
        if '"unauthenticated"' in (status.stdout or ""):
            _run(["login", "--apikey", "--quiet"])

        result = _run(["unlock", "--passwordenv", "BW_PASSWORD", "--raw"])
        session = result.stdout.strip()
        if not session:
            raise VaultwardenError("bw unlock returned an empty session token")
        return session
    except subprocess.TimeoutExpired:
        raise VaultwardenError("Bitwarden CLI operation timed out (is the server reachable?)")
    except Exception as exc:
        # Catch any other unexpected errors and wrap them
        if isinstance(exc, VaultwardenError):
            raise
        raise VaultwardenError(f"Bitwarden CLI error: {str(exc)}")


def lock(session):
    """Lock the vault. This always succeeds silently, even if the vault is already locked."""
    try:
        _run(["lock"], check=False)
    except VaultwardenError as exc:
        # Lock failures should not fail the whole operation - the vault might already be locked
        logger.warning(f"Failed to lock vault: {exc}")
        pass


@contextlib.contextmanager
def session():
    """Preferred entry point for callers: unlock, yield a session token, and
    always lock again on the way out — the whole thing serialized against
    other requests (see _serialized()) so concurrent gunicorn workers can't
    race each other's unlock/lock cycles.

    Usage:
        with vaultwarden.session() as sess:
            vaultwarden.get_notes(sess, "MCP-jenkins")
    """
    with _serialized():
        sess = unlock()
        try:
            yield sess
        finally:
            lock(sess)


def _api_snapshot():
    """Notes fetched over the HTTP API when BW_BACKEND=api; None when the
    CLI is configured or the API could not deliver."""
    cfg = current_app.config
    if str(cfg.get("BW_BACKEND", "cli")).strip().lower() != "api" or not cfg.get("BW_SERVER"):
        return None
    try:
        return vaultwarden_api.client_for(
            cfg["BW_SERVER"], cfg["BW_CLIENTID"], cfg["BW_CLIENTSECRET"],
            cfg["BW_PASSWORD"], timeout=_bw_timeout_seconds(),
        ).fetch_notes()
    except Exception as exc:
        # Only ApiError messages are known to be free of vault content.
        detail = str(exc) if isinstance(exc, vaultwarden_api.ApiError) else type(exc).__name__
        logger.warning(f"Vaultwarden API read failed, falling back to bw: {detail}")
        return None


@contextlib.contextmanager
def opened_for_reading():
    """What get_notes()/list_notes() read from. The caller holds
    _serialized(); everyone else wants read_session()."""
    snapshot = _api_snapshot()
    if snapshot is not None:
        yield snapshot
        return
    sess = unlock()
    try:
        yield sess
    finally:
        lock(sess)


@contextlib.contextmanager
def read_session():
    """Like session(), for callers that only read: the value yielded must not
    be handed to set_notes() or delete_item()."""
    with _serialized():
        with opened_for_reading() as source:
            yield source


def _find_item_id(session, item_name):
    # `--search` avoids scanning and parsing the whole vault for each save.
    result = _run(["list", "items", "--search", item_name], check=False, session=session)
    if result.returncode != 0:
        result = _run(["list", "items"], session=session)

    items = json.loads(result.stdout or "[]")
    for item in items:
        if item.get("name") == item_name:
            return item["id"]
    return None


def parse_notes(notes):
    """KEY=value lines (blank lines, comments and non-identifier keys
    ignored) -> dict."""
    values = {}
    for line in (notes or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if key.isidentifier():
            values[key] = val
    return values


def get_notes(session, item_name, item_id=None):
    """Fetch the Secure Note for `item_name` and parse KEY=value lines into a
    dict. Returns {} if the item doesn't exist.

    `item_id` (a cached, non-secret Vaultwarden item id) is tried first: a
    lookup by id decrypts one cipher instead of the whole vault. A stale id
    simply falls back to the name lookup.

    Traced as "vaultwarden.lookup" with only a one-way hash of the item
    name as an attribute — never the item name itself (it can embed a
    username) and never any resolved value."""
    with telemetry.span(
        "vaultwarden.lookup", {"secret_name_hash": telemetry.hash_secret_name(item_name)}
    ):
        if isinstance(session, vaultwarden_api.NoteSnapshot):
            return parse_notes(session.get(item_name, item_id))
        result = None
        if item_id:
            result = _run(["get", "notes", item_id], check=False, session=session)
            if result.returncode != 0:
                result = None
        if result is None:
            result = _run(["get", "notes", item_name], check=False, session=session)
        return parse_notes(result.stdout)


def list_notes(session):
    """One `bw list items` round trip -> {item name: (item id, notes text)}
    for every Secure Note in the vault. Lets a caller resolve many servers
    from a single vault decrypt instead of one per server. Entries that
    aren't well-formed notes are skipped."""
    if isinstance(session, vaultwarden_api.NoteSnapshot):
        return session.by_name()
    result = _run(["list", "items"], session=session)
    try:
        items = json.loads(result.stdout or "[]")
    except ValueError as exc:
        raise VaultwardenError(f"bw list items returned invalid JSON: {exc}") from exc
    notes = {}
    for item in items:
        if not isinstance(item, dict) or item.get("type") != 2:
            continue
        name = item.get("name")
        if isinstance(name, str) and isinstance(item.get("id"), str):
            notes[name] = (item["id"], item.get("notes") or "")
    return notes


def _render_notes(values):
    return "\n".join(f"{k}={v}" for k, v in values.items())


def set_notes(session, item_name, values):
    """Create or update the Secure Note named `item_name` with KEY=value
    lines built from `values`."""
    notes_text = _render_notes(values)
    existing_id = _find_item_id(session, item_name)

    if existing_id:
        item_json = _run(["get", "item", existing_id], session=session).stdout
        item = json.loads(item_json)
        item["notes"] = notes_text
        encoded = base64.b64encode(json.dumps(item).encode()).decode()
        _run(["edit", "item", existing_id, "--quiet"], input_text=encoded, session=session)
    else:
        item = {
            "type": 2,
            "name": item_name,
            "notes": notes_text,
            "secureNote": {"type": 0},
        }
        encoded = base64.b64encode(json.dumps(item).encode()).decode()
        _run(["create", "item", "--quiet"], input_text=encoded, session=session)


def delete_item(session, item_name):
    existing_id = _find_item_id(session, item_name)
    if existing_id:
        _run(["delete", "item", existing_id, "--quiet"], session=session)


def missing_credential_keys(server, values):
    """Which of a server's *declared* required keys (its env_var_names hints
    plus, for http/sse, its auth_env_key) are absent or empty in `values`.
    A server with no declared keys is never flagged — we only know a key is
    "missing" if the admin said it should exist."""
    expected = set(server.env_var_names or [])
    if server.url and server.auth_env_key:
        expected.add(server.auth_env_key)
    return sorted(key for key in expected if not values.get(key))


def resolve_env_layers(session, server, user=None):
    """Fetch a server's secrets as two separate layers: (admin defaults,
    the user's own override). Keeping them apart is what lets secret_store
    withhold the admin's shared credentials from a user who re-points an
    endpoint (docs/AUDIT-2026-11.md A-09).

    Logs only that a credential access happened (server + user) — never the
    resolved values themselves."""
    try:
        defaults = get_notes(session, server.vault_item, item_id=server.vault_item_id)
        overrides = {}
        if user is not None:
            override_item = f"{server.user_vault_item}-user-{user.username}"
            overrides = get_notes(session, override_item)
    except VaultwardenError as exc:
        audit.log_audit_event(
            "credential_access", "error", user=user, server=server, error_message=str(exc)[:500]
        )
        raise
    audit.log_audit_event("credential_access", "success", user=user, server=server)
    return defaults, overrides


def resolve_env(session, server, user=None):
    """The two layers of resolve_env_layers() merged — override keys win
    per-key, not all-or-nothing."""
    defaults, overrides = resolve_env_layers(session, server, user=user)
    return {**defaults, **overrides}


def diagnose():
    """Step-by-step live diagnosis of the Vaultwarden connection, for the
    admin-facing "fix this" wizard. Runs the same checks unlock() does, one
    at a time, so a failure points at exactly which prerequisite is broken
    (binary missing / server unset / unreachable / bad API key / bad master
    password) instead of just surfacing `bw`'s raw stderr. Steps after the
    first failure are marked "skipped" rather than attempted, so a
    misconfigured BW_SERVER doesn't also produce a confusing failed login
    attempt right below it."""
    cfg = current_app.config
    steps = []
    blocked = False

    def add(key, label, ok, detail):
        nonlocal blocked
        if blocked:
            steps.append(
                {"key": key, "label": label, "status": "skipped", "detail": "Not checked — fix the step above first."}
            )
            return
        steps.append({"key": key, "label": label, "status": "ok" if ok else "fail", "detail": detail})
        if not ok:
            blocked = True

    bw_bin = cfg["BW_BIN"]
    bin_ok = os.path.isfile(bw_bin) and os.access(bw_bin, os.X_OK)
    add(
        "bw_binary",
        "bw CLI is installed",
        bin_ok,
        f"Found at {bw_bin}."
        if bin_ok
        else f"'{bw_bin}' was not found or is not executable. Install the bw-cli package, "
        "or set BW_BIN in /etc/mcprack/env to the correct path.",
    )

    server = cfg["BW_SERVER"]
    add(
        "bw_server_set",
        "BW_SERVER is configured",
        bool(server),
        f"Set to {server}."
        if server
        else "BW_SERVER is empty. Set it in /etc/mcprack/env to your Vaultwarden URL, "
        "e.g. https://vaultwarden-dev.proxy.spojenet.cz",
    )

    reachable = bool(server) and health.check_http_reachable(server)
    add(
        "bw_server_reachable",
        "Vaultwarden server is reachable",
        reachable,
        f"Connected to {server}."
        if reachable
        else f"Could not open a network connection to {server or '(not set)'}. Check the URL, DNS, "
        "firewall rules, and that Vaultwarden is actually running there.",
    )

    client_id, client_secret = cfg["BW_CLIENTID"], cfg["BW_CLIENTSECRET"]
    creds_set = bool(client_id) and bool(client_secret)
    add(
        "bw_api_key_set",
        "BW_CLIENTID / BW_CLIENTSECRET are configured",
        creds_set,
        "Both are set."
        if creds_set
        else "BW_CLIENTID and/or BW_CLIENTSECRET are empty. Get them from your Vaultwarden account: "
        "Account Settings -> Security -> API Key, then set them in /etc/mcprack/env.",
    )

    login_ok, login_detail = False, "Not attempted."
    if not blocked:
        try:
            with _serialized():
                _ensure_server(server)
                status_result = _run(["status", "--raw"], check=False)
                current_status = "unknown"
                if status_result and status_result.stdout:
                    try:
                        current_status = json.loads(status_result.stdout).get("status", "unknown")
                    except ValueError:
                        pass

                if current_status == "unauthenticated":
                    login_result = _run(["login", "--apikey", "--quiet"], check=False)
                    login_ok = login_result is not None and login_result.returncode == 0
                    if login_ok:
                        login_detail = "Logged in successfully with the configured API key."
                    else:
                        stderr = (login_result.stderr.strip() or login_result.stdout.strip()) if login_result else ""
                        login_detail = stderr or (
                            "Login failed — double check BW_CLIENTID/BW_CLIENTSECRET are correct for this "
                            "Vaultwarden server (Account Settings -> Security -> API Key)."
                        )
                else:
                    login_ok = True
                    login_detail = f"Already authenticated (status: {current_status})."
        except VaultwardenError as exc:
            login_ok, login_detail = False, str(exc)
    add("bw_api_login", "API key login succeeds", login_ok, login_detail)

    password_set = bool(cfg["BW_PASSWORD"])
    add(
        "bw_password_set",
        "BW_PASSWORD is configured",
        password_set,
        "Set." if password_set else "BW_PASSWORD is empty. Set it in /etc/mcprack/env to the "
        "Vaultwarden account's master password.",
    )

    unlock_ok, unlock_detail = False, "Not attempted."
    if not blocked:
        try:
            with _serialized():
                unlock_result = _run(["unlock", "--passwordenv", "BW_PASSWORD", "--raw"], check=False)
                unlock_ok = bool(unlock_result and unlock_result.returncode == 0 and unlock_result.stdout.strip())
                if unlock_ok:
                    _run(["lock"], check=False)
                    unlock_detail = "Vault unlocked successfully — Vaultwarden is fully configured."
                else:
                    stderr = (
                        (unlock_result.stderr.strip() or unlock_result.stdout.strip()) if unlock_result else ""
                    )
                    unlock_detail = stderr or (
                        "Unlock failed — double check BW_PASSWORD is the correct master password for this account."
                    )
        except VaultwardenError as exc:
            unlock_ok, unlock_detail = False, str(exc)
    add("bw_unlock", "Vault unlocks with BW_PASSWORD", unlock_ok, unlock_detail)

    return steps
