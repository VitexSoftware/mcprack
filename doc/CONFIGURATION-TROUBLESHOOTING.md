# MCprack Configuration Troubleshooting Guide

## Overview

This guide helps diagnose and fix common MCprack configuration issues, particularly those related to SECRET_KEY, environment variables, and service startup failures.

---

## HTTP 500 After a Database Restart

PostgreSQL restarting closes existing connections. On older releases,
requests such as login or MFA may then fail with
`psycopg2.OperationalError: SSL connection has been closed unexpectedly`
when SQLAlchemy reuses an idle connection from its pool.

MCprack enables `pool_pre_ping` by default through
`Config.SQLALCHEMY_ENGINE_OPTIONS`: each reused connection is checked and
dead connections are replaced before the request's database query. Custom
configuration classes that replace `SQLALCHEMY_ENGINE_OPTIONS` should retain
`"pool_pre_ping": True`.

This handles stale pooled connections, not an ongoing database outage or a
connection lost during a transaction. Such failures still propagate, and
`/health` reports HTTP 503 when its database check fails.

Check the database service and `/var/log/mcprack/error.log`. After deploying
the fix, restart mcprack to load the new engine options; do not rotate
`SECRET_KEY` or change MFA settings for this error.

---

## Worker Failed to Boot After an Upgrade (HTTP 502)

Gunicorn's `Worker failed to boot` message is a summary. Read the underlying
exception in `/var/log/mcprack/error.log`:

```bash
sudo tail -n 150 /var/log/mcprack/error.log
```

An error such as `column mcp_servers.tool_prefix does not exist` means the
installed code is newer than the database schema. Back up the database, then
apply migrations using the service account and its configured environment:

```bash
sudo -u mcprack sh -c 'cd /usr/lib/mcprack && set -a && . /etc/mcprack/env && set +a && FLASK_APP=mcprack.app:create_app python3 -m flask db upgrade'
sudo systemctl restart mcprack
curl --fail https://your-mcprack-host/health
```

Management catalog registration is deferred with a warning while migrations
are pending; it resumes on restart after the upgrade. Startup does not
automatically upgrade an existing Alembic-managed database. Debian package
installation and upgrades do run the migration, but now fail configuration
when it fails instead of continuing on the old schema. After repairing the
database or `/etc/mcprack/env`, rerun `sudo dpkg --configure -a`.

On older releases where OAuth catalog registration itself prevents the
migration command from starting, use `OAUTH_ENABLED=false` immediately before
`FLASK_APP=...` in the command above. This disables OAuth only in that one
migration process; do not change `/etc/mcprack/env`. Restart normally after
the migration succeeds.

---

## Common Issue: Service Won't Start (HTTP 503)

### Symptom
```bash
$ systemctl status mcprack
× mcprack.service - MCprack MCP Catalog Service
     Loaded: loaded (/usr/lib/mcprack/mcprack.service; enabled; preset: enabled)
     Active: failed (Result: exit-code) since Fri 2026-08-09 18:00:00 UTC
     Process: 12345 ExecStart=/usr/bin/gunicorn ... (code=exited, status=1)
```

**Web Access:**
```
curl https://mcprack.mojavoda.sk/
→ HTTP 503 Service Unavailable
```

**Logs Show:**
```
Refusing to start: SECRET_KEY is unset or still the insecure default
```

### Root Cause
The SECRET_KEY configuration is missing or not properly set in `/etc/mcprack/env`. This key is critical for:
- Signing Flask sessions
- Signing per-user proxy path tokens (`/proxy/mcp/<token>/<server_id>`)
- Production security

(When `OAUTH_ENABLED=true`, MCP clients can instead use Bearer tokens from
mcprack's Authorization Server; those do not depend on the path-token
signer, but sessions and remaining path-token URLs still do.)

### Solution (Automated)

**Step 1: Run the initialization script**
```bash
sudo mcprack-init-config
```

This will:
- ✅ Generate a secure SECRET_KEY
- ✅ Store it in `/etc/mcprack/env`
- ✅ Fix file permissions (0640, root:mcprack)
- ✅ Restart the mcprack service automatically

**Step 2: Verify**
```bash
sudo systemctl status mcprack
curl https://mcprack.mojavoda.sk/
```

---

## Manual Configuration (If Automated Script Fails)

### Step 1: Generate a Secure Secret Key
```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

**Output Example:**
```
k1CwS1Olf9gHRvf1g90pg_BpkXTa6TWsFjFtu_R1f4M
```

### Step 2: Add to Configuration File
```bash
# Backup existing config
sudo cp /etc/mcprack/env /etc/mcprack/env.bak

# Add the SECRET_KEY
echo "SECRET_KEY=<paste-the-key-here>" | sudo tee -a /etc/mcprack/env
```

**Example:**
```bash
echo "SECRET_KEY=k1CwS1Olf9gHRvf1g90pg_BpkXTa6TWsFjFtu_R1f4M" | sudo tee -a /etc/mcprack/env
```

### Step 3: Verify Permissions
```bash
ls -la /etc/mcprack/env
# Should show: -rw-r----- 1 root mcprack ... env

# If not, fix it:
sudo chmod 0640 /etc/mcprack/env
sudo chown root:mcprack /etc/mcprack/env
```

### Step 4: Verify mcprack User Can Read
```bash
sudo -u mcprack cat /etc/mcprack/env | grep SECRET_KEY
```

If this fails, go back to Step 3.

### Step 5: Restart Service
```bash
sudo systemctl restart mcprack
sudo systemctl status mcprack

# Check service is running
sudo systemctl is-active mcprack && echo "✅ Running" || echo "❌ Failed"
```

### Step 6: Verify Web Access
```bash
curl -I https://mcprack.mojavoda.sk/
# Should show: HTTP 200 OK (or redirect, not 503)
```

---

## Post-Installation Configuration

When you install MCprack via Debian package on a fresh system:

```bash
sudo apt install mcprack
```

The system will show:
```
ℹ️  mcprack installed with default configuration
🔧 Next steps:
   1. Initialize configuration: sudo mcprack-init-config
   2. Update /etc/mcprack/env with your credentials
   3. Start service: sudo systemctl start mcprack
   4. Check status: sudo systemctl status mcprack
```

**Follow these steps:**

1. **Initialize configuration**
   ```bash
   sudo mcprack-init-config
   ```

2. **Edit configuration if needed**
   ```bash
   sudo nano /etc/mcprack/env
   # Add or update:
   # - VAULTWARDEN_URL=https://...
   # - VAULTWARDEN_ADMIN_TOKEN=...
   # - LDAP settings (if using LDAP auth)
   ```

3. **Start the service**
   ```bash
   sudo systemctl start mcprack
   sudo systemctl enable mcprack
   ```

4. **Verify**
   ```bash
   sudo systemctl status mcprack
   curl https://mcprack.mojavoda.sk/
   ```

---

## Environment File Structure

The `/etc/mcprack/env` file contains KEY=VALUE pairs:

```bash
# Security (Required)
SECRET_KEY=<generated-secret-key>

# Database (Optional, defaults to SQLite)
SQLALCHEMY_DATABASE_URI=sqlite:////var/lib/mcprack/mcprack.db

# Vaultwarden Integration (Optional)
VAULTWARDEN_URL=https://vault.example.com
VAULTWARDEN_ADMIN_TOKEN=<token>

# LDAP Authentication (Optional)
LDAP_SERVER_URI=ldap://ldap.example.com:389
LDAP_BIND_DN=cn=admin,dc=example,dc=com
LDAP_BIND_PASSWORD=password
LDAP_SEARCH_BASE=ou=users,dc=example,dc=com

# MCP Servers Configuration (Optional)
MCPRACK_MCP_SERVERS_PATH=/var/lib/mcprack/servers.json
```

---

## Regenerating SECRET_KEY (Emergency Recovery)

If you suspect the SECRET_KEY has been compromised:

```bash
# 1. Generate a new key
sudo mcprack-init-config --force

# 2. Or manually:
NEW_KEY=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
sudo sed -i "/^SECRET_KEY=/d" /etc/mcprack/env
echo "SECRET_KEY=$NEW_KEY" | sudo tee -a /etc/mcprack/env

# 3. Restart service
sudo systemctl restart mcprack
```

**⚠️ Warning:** Changing SECRET_KEY will invalidate all existing sessions. Users will need to log in again.

---

## Debugging Hints

### Check Service Status
```bash
sudo systemctl status mcprack -l --no-pager
```

### View Recent Logs
```bash
sudo journalctl -u mcprack -n 50
```

### Follow Logs in Real-Time
```bash
sudo journalctl -u mcprack -f
```

### Test Configuration Loading
```bash
sudo su - mcprack -s /bin/sh
cd /usr/lib/mcprack
set -a; source /etc/mcprack/env; set +a
python3 -c "import os; print('SECRET_KEY:', bool(os.environ.get('SECRET_KEY')))"
```

### Verify Flask Application
```bash
sudo FLASK_APP=mcprack.app:create_app python3 -m flask --help
```

---

## Permissions Checklist

| File/Directory | Owner | Perms | Purpose |
|---|---|---|---|
| /etc/mcprack/env | root:mcprack | 0640 | Configuration secrets |
| /var/lib/mcprack/ | mcprack:mcprack | 0755 | Data directory |
| /var/lib/mcprack/mcprack.db | mcprack:mcprack | 0600 | SQLite database |
| /usr/bin/mcprack-init-config | root:root | 0755 | Initialization script |
| /usr/lib/mcprack/ | root:root | 0755 | Application files |

### Fix Permissions
```bash
sudo chown root:mcprack /etc/mcprack/env && sudo chmod 0640 /etc/mcprack/env
sudo chown -R mcprack:mcprack /var/lib/mcprack
sudo chmod -R 0755 /var/lib/mcprack
sudo chmod 0600 /var/lib/mcprack/mcprack.db 2>/dev/null || true
```

---

## Common Error Messages

### "SECRET_KEY is unset or still the insecure default"
→ Run: `sudo mcprack-init-config`

### "mcprack user cannot read config file"
→ Run: `sudo chmod 0640 /etc/mcprack/env && sudo chown root:mcprack /etc/mcprack/env`

### "Database migration failed"
→ Treat this as a failed package configuration; apt did not silently accept
the old schema.
→ Check `/etc/mcprack/env` has SQLALCHEMY_DATABASE_URI (or let it use default SQLite)
→ Run: `sudo su - mcprack -s /bin/sh -c "cd /usr/lib/mcprack && source /etc/mcprack/env && flask db upgrade"`
→ Then: `sudo dpkg --configure -a`

### "Failed to connect to Vaultwarden"
→ Verify VAULTWARDEN_URL and VAULTWARDEN_ADMIN_TOKEN in `/etc/mcprack/env`
→ Test: `curl -H "Authorization: Bearer <token>" https://vault.example.com/admin/users`

---

## MCP OAuth (optional)

### Symptom: `insecure_transport` / "OAuth 2 MUST utilize https"

authlib refuses authorize/token over plain HTTP. Terminate TLS at the reverse
proxy (and set `X-Forwarded-Proto: https`), or for a lab-only HTTP install set
`OAUTH_ALLOW_INSECURE_TRANSPORT=true`. Never enable that on the public internet.

### Symptom: clients discover the wrong issuer / redirect host

Set `PUBLIC_BASE_URL` to the exact origin clients use (e.g.
`https://mcprack.example.com`). It is the OAuth issuer in
`/.well-known/oauth-authorization-server` and Protected Resource Metadata.

### Symptom: tokenless `/proxy/mcp/<id>` returns 404

`OAUTH_ENABLED` is off (default). Path-token URLs
(`/proxy/mcp/<token>/<id>`) still work. Enable OAuth and restart to expose
the tokenless route and discovery endpoints.

### Symptom: `401` with `WWW-Authenticate: Bearer … resource_metadata=…`

Expected for an unauthenticated call when OAuth is on — the client should
complete discovery + authorize. For scripts, send
`Authorization: Bearer` with an OAuth access token or an ApiToken that has
the `proxy:access` scope (or is unrestricted).

---

## Source LLM / LLM gateway

**Admin → System → Source LLM Diagnostics** (`/admin/llm/diagnostics`) is the
first place to look when the LLM gateway (`/llm/v1`) answers 502/503 or the web
chat offers no model. It lists each configured source (`local` from
`LLM_UPSTREAM_BASE_URL`, `openrouter` from `LLM_OPENROUTER_API_KEY[_FILE]`) with
its base URL, whether an API key is set (never the key itself) and the model
inventory of the `llm_models` table. *Test source LLM connectivity* performs a
read-only `GET <base_url>/models` against every source and shows the latency,
the listed model ids or the error.

### Symptom: "the LLM gateway has no upstream configured"

Neither `LLM_UPSTREAM_BASE_URL` nor a readable OpenRouter key is set. Add them
to `/etc/mcprack/env` and restart mcprack.

### Symptom: the test reports `HTTP 401` / `HTTP 403`

The source is reachable but rejects the key. Check `LLM_UPSTREAM_API_KEY` (or
`LLM_UPSTREAM_API_KEY_FILE`) / `LLM_OPENROUTER_API_KEY`; a key file must be
readable by the `mcprack` service user and contain the key on its first line.

### Symptom: the test reports a connection error

`Connection refused`, `timed out` or a TLS error means mcprack cannot reach the
base URL: check the host/port, that the LLM server is running, and firewall or
proxy settings. The diagnostic page runs from the mcprack host, not from your
browser.

### Symptom: the source is reachable but lists no models

The upstream answered without a `data` list. Check that the URL points at the
OpenAI-compatible root (usually ending in `/v1`) and that the LLM server has
models loaded. Then run `mcprack llm sync` and enable/price the models on
**Admin → LLM models**.

### Several backends: calls fail or go to one machine only

`mcprack llm backend list` (or **Admin → LLM Backends**) shows what each machine
offers, how many calls it is working on and the last sync error.

- A new or changed backend offers nothing until `mcprack llm sync` reads its
  models; newly found models arrive disabled.
- Traffic staying on one machine is expected while it has a free slot and the
  same user keeps talking to it (prompt cache). Set `max_parallel` to the
  machine's `--parallel`.
- `llm gateway: backend '<name>' failed (...), trying the next one` in the log:
  that machine refused the connection or answered 502/503/504.
- `503 no enabled LLM backend offers the model`: every machine with it is
  disabled.
- A stored backend key that "cannot be decrypted" means `SECRET_KEY` changed
  without `SECRET_KEY_FALLBACKS`; enter the key again.

---

## Getting Help

If you're still having issues:

1. **Check the logs:**
   ```bash
   sudo journalctl -u mcprack -n 100
   ```

2. **Verify all files exist:**
   ```bash
   ls -la /etc/mcprack/env
   ls -la /var/lib/mcprack/
   ```

3. **Test configuration manually:**
   ```bash
   sudo su - mcprack -s /bin/sh
   cd /usr/lib/mcprack
   set -a; . /etc/mcprack/env; set +a
   python3 -c "from mcprack.app import create_app; app = create_app(); print('✅ App loaded')"
   ```

4. **Report issue with:**
   - Output of `sudo systemctl status mcprack`
   - Last 20 lines of `sudo journalctl -u mcprack`
   - Output of `sudo mcprack-init-config` (sanitized of secrets)
   - Python version: `python3 --version`
   - Debian version: `lsb_release -a`

---

## See Also

- [MCprack README](README.md)
- [Installation Guide](README.md#installation)
- [GitHub Issues](https://github.com/VitexSoftware/mcprack/issues)
