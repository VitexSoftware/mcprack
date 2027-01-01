# mcprack

<div align="center">

![mcprack logo](social-preview.png?raw=true)

<img src="mcprack/static/caterpillar-hero.png" alt="mcprack mascot: a caterpillar hero raising a sword" width="480">

**MCP & LLM Gateway, Server Catalog & Client Configuration**

![OpenTelemetry-enabled](https://img.shields.io/badge/OpenTelemetry-enabled-blueviolet?logo=opentelemetry)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Python 3](https://img.shields.io/badge/python-3-blue?logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-app-black?logo=flask)
![Packaging: deb](https://img.shields.io/badge/packaging-.deb-red?logo=debian&logoColor=white)
![MCP: Model Context Protocol](https://img.shields.io/badge/MCP-Model%20Context%20Protocol-orange)
![Self-hosted](https://img.shields.io/badge/deployment-self--hosted%20%2F%20intranet-informational)
[![wakatime](https://wakatime.com/badge/user/5abba9ca-813e-43ac-9b5f-b1cfdf3dc1c7/project/c5e6dd4e-2729-4ff0-916a-fc9d98fe2d1c.svg)](https://wakatime.com/badge/user/5abba9ca-813e-43ac-9b5f-b1cfdf3dc1c7/project/c5e6dd4e-2729-4ff0-916a-fc9d98fe2d1c)

</div>

mcprack is a self-hosted MCP (Model Context Protocol) gateway and server catalog for your organization. Administrators register MCP servers once; every user gets one aggregate MCP endpoint, relayed through mcprack's built-in per-user proxy, plus a ready-made configuration for their AI client (Cline, Claude Code / Desktop, Cursor, VS Code / GitHub Copilot, OpenAI Codex, Hermes and other MCP-compatible tools). Backend credentials never leave the server — no secrets in client files and no manual setup on each machine.

🔗 **[Try the live demo](https://mcprack.vitexsoftware.com/login?username=demo&password=demo)** (username/password prefilled: `demo` / `demo`)

📖 **Documentation:** [English](https://vitexsoftware.com/mcprack-doc-en/) · [Čeština](https://vitexsoftware.com/mcprack-doc-cs/)
— sources: [mcprack-doc-en](https://github.com/VitexSoftware/mcprack-doc-en), [mcprack-doc-cs](https://github.com/VitexSoftware/mcprack-doc-cs)

![MCP server catalog](docs/screenshots/en/servers.png)

## What mcprack Does

### The Problem
You have multiple MCP servers (tools that connect AI clients to your services: databases, APIs, knowledge bases, etc.). You want users to:
- Easily discover which servers are available
- Self-serve which ones they need
- Get a ready-to-use config file for their client
- Have credentials managed securely without access to raw secrets

### The Solution
mcprack provides:

1. **Admin UI** — Register MCP servers once, define environment variables and defaults, store secrets in Vaultwarden
2. **User Catalog** — See one aggregate MCP URL and its available servers, browse the server registry, subscribe to permitted servers, or request access from an administrator
3. **Config Generator** — Automatically builds a `.json` or `.env` config file with one aggregate MCP endpoint for each user
4. **Credential Management** — Sensitive values live in Vaultwarden (or a locally encrypted store), never in client configs; optional per-user override
5. **HTTP Proxy / MCP Gateway** — Every stdio-based MCP server is exposed over HTTP by default, so remote clients can reach it; there's no local-spawn mode and no separate proxy service to deploy. Optional MCP OAuth for clients such as Claude
6. **LLM Gateway** — OpenAI-compatible `/llm/v1` in front of your local models and, optionally, OpenRouter.ai (`LLM_OPENROUTER_API_KEY`, per-model `provider`, prices from its list + margin): personal gateway keys, per-user model grants, usage and cost ledger, plus a web chat with tool-call approval that uses your MCP servers as tools
7. **Access Control & Audit** — Per-user permissions, access requests, named server groups, two-factor authentication, API tokens, command/URL policies and a tamper-evident audit log
8. **AI-agent management** — A management MCP server lets agents manage subscriptions and, for admins, the catalog

### Typical Workflow

1. **Admin** registers a new server (e.g., `mastodon-mcp`) with its command,
  required environment variables, and defaults in a Vaultwarden secure note.
  Every existing user may use the new server right away.
2. **User** logs into mcprack (local account or Active Directory) and sees the
  aggregate MCP URL with the servers currently available through it.
3. The user opens **MCP servers** to browse the registry and subscribe to
  permitted servers with the **Subscribe / Unsubscribe** switch in each row.
  Under each label the list says what the server is for (the administrator's
  description, else the one from `server.json` or AppStream), and the technical
  name is shown on hover and found by the table search;
  a change is saved immediately (no save button). A user can request administrator approval for a server
  that is not permitted. The name filter suggests technical and display names;
  the topics pillbox narrows the list to servers matching **all** selected
  topics. Filtering does not discard subscriptions hidden from the list.
  Topics come from the installed `server.json` extension, not from backend
  probes; see [MCP server metadata](MCP-SERVER-STANDARDS.md#6-documentation-and-metadata).
4. The user downloads a client configuration containing one aggregate MCP
  endpoint.
5. **AI Client** (Claude) connects to that endpoint and can call namespaced
  tools, resources, and prompts from every subscribed server.

Each server card shows whether its endpoint and required configuration are ready,
whether the administrator permits access, and whether it is in the user's
subscriptions. Individual server URLs are shown only on permitted, enabled,
subscribed cards. A user access request is reviewed by an administrator under
**Admin → Access Requests**; approval grants permission but does not subscribe
the server automatically.

Credentials are never exposed to the user or stored insecurely — they come from Vaultwarden at runtime.

**Non-technical users don't have to do any of this themselves.** An admin
can configure a user's entire server access, config selection, and
individual credentials on their behalf — from the web UI or scripted via
the CLI — so the user never has to log in or make a single choice. See
[`doc/ADMIN-USER-CONFIG.md`](doc/ADMIN-USER-CONFIG.md).

---

## Authentication

**Local accounts** are always available. **LDAP/Active Directory** is optional and disabled by default — enable it during installation if you want users to authenticate with AD credentials instead.

A logged-in local user can change their own password from the user menu
("Change Password"). LDAP-authenticated users can't — their password is
managed by the directory, not mcprack.

MCP *clients* talking to the proxy are separate from this web login: by
default they use a signed path token in the aggregate URL
(`/proxy/mcp/aggregate/<token>`); with `OAUTH_ENABLED=true` they use Bearer
tokens via the MCP Authorization Spec flow (see
[Optional MCP OAuth](#optional-mcp-oauth)).

### Two-factor authentication (TOTP)

Every account — local or LDAP — can protect its sign-in with a time-based
one-time code (RFC 6238: FreeOTP, Aegis, Google Authenticator, any authenticator
app) from the user menu → *Two-factor authentication*. With it on, signing in is
two steps: the password, then the 6-digit code (or one of ten single-use
**recovery codes**, shown once when you turn it on). A code works once, wrong
codes count toward the same lock-out as wrong passwords, and a password reset
does not bypass the second factor. Setup is by scanning the QR code on the setup page (rendered on the server as
SVG, needs `python3-segno`; without it the page shows only the key) or by typing
the key into the app, or importing the displayed `otpauth://` address.

**Administrators must have it** (`MFA_REQUIRED_FOR_ADMINS`, default `true`): an
administrator without it is sent to the setup page instead of the admin area, in
the browser and for the admin REST API alike, and cannot turn it off. API tokens
are not asked for a code — they are created from an already signed-in session.
Set `MFA_REQUIRED_FOR_ADMINS=false` only on a trusted private network. The public
demo (`DEMO_MODE`) is exempt. An administrator who has not yet set it up cannot
create a token that reaches the admin API (an unrestricted one, or any `admin:*`
scope) — the password alone must not buy a credential that outlives the setup.
**Admin API tokens created before the upgrade keep working without a code; review
and rotate them** (Account → API tokens, or `mcprack user revoke-tokens`).
Turning it on, off, or regenerating the recovery codes asks for the current
password again (and, for the last two, a code).

**Dangerous administrator actions ask again.** A stolen administrator session has
already passed the password and the code, so registering or editing a server,
installing a package, creating or changing an account, resetting a second factor
and moving the secret store need a **fresh authentication**: the password (and the
code, for an account with MFA) again, unless the session signed in or confirmed
within the last `ADMIN_REAUTH_SECONDS` (default 600; `0` switches it off). The web
UI sends you to *Confirm your identity* and back; the REST API answers
`403 reauth_required` and takes `POST /api/v1/auth/reauth {"password": ..., "code": ...}`.
Bearer tokens are not affected, and everything that only reads or takes access away
stays one click. A new admin route must be classified in `mcprack/reauth.py`
(a test fails until it is).

A user who has lost both device and recovery codes: an administrator can reset
the factor (Admin → Users → *Reset two-factor authentication*, or
`POST /api/v1/admin/users/{id}/mfa-reset`); a locked-out administrator uses
`mcprack user mfa-reset USERNAME` on the server (`mfa-status` shows the state).
Resetting ends the user's sessions and is audited (`mfa_change`).

The shared secret is stored encrypted with the same keys as the local secret
store, so `SECRET_KEY_FALLBACKS` keeps enrolments valid across a key rotation.
Further options: `MFA_ISSUER` (the name shown in the app), `MFA_PENDING_SECONDS`
(time allowed between password and code, default 300), `MFA_RECOVERY_CODE_COUNT`.

### Forgot-password email

The "Forgot your password?" link on the login page only works if outbound
SMTP is configured in `/etc/mcprack/env` — otherwise it just tells the user
to ask an admin. To enable it:

```
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_USERNAME=notifications@example.com
SMTP_PASSWORD=...
SMTP_USE_TLS=true
SMTP_FROM=mcprack <noreply@example.com>
```

Reset links are signed (`SECRET_KEY`) and expire after `PASSWORD_RESET_MAX_AGE_SECONDS`
(default 3600). Only local accounts with an email on file get a reset link;
the response is identical either way so the endpoint can't be used to
enumerate which usernames/emails exist.

## Demo mode

Set `DEMO_MODE=true` in `/etc/mcprack/env` for a public-facing instance (like the
[live demo](https://mcprack.vitexsoftware.com/login?username=demo&password=demo)).
Everything works normally — browsing the catalog, selecting servers, downloading
configs, and viewing a registered server's configuration (Admin → Servers →
edit) — except actually registering, editing, or deleting one, which is
disabled outright (the edit page renders read-only instead). That's a deliberate restriction, not a
missing feature: a server's `command` is executed as-is whenever any user
connects to it, so letting an untrusted public admin account change it would
be full code execution as the mcprack service account. Restart the service
after changing this.

## Security considerations for public-internet deployments

mcprack ships hardened by default (CSRF protection, rate-limited login,
password reset and OAuth token endpoints, secure session and remember-me
cookies, security headers including CSP without `unsafe-inline`,
`Permissions-Policy` and `Cross-Origin-Opener-Policy`, error pages that leak
no stack traces, a `SECRET_KEY` startup guard, and gunicorn bound to
loopback only — `GUNICORN_BIND`, so nothing can bypass TLS by talking to it
directly) and `debian/mcprack.service`/`debian/apache-mcprack.conf` add
systemd sandboxing and a sample TLS-terminating reverse proxy — see
`debian/README.Debian`'s "Exposing mcprack to the public internet" section
for the concrete configuration. Two risks remain that configuration alone
doesn't close:

- **Proxy path-token revocation**: the default per-user MCP proxy URLs
  (`/proxy/mcp/aggregate/<token>`, and `/proxy/mcp/<token>/<server_id>` in
  per-server mode, minted by `catalog.py`'s `_make_composition_token` /
  `_make_proxy_token`) are signed bearers that **cannot be revoked one by
  one**. By default they never expire (`PROXY_TOKEN_MAX_AGE_SECONDS` empty);
  a leaked config stays valid until all of that user's tokens are revoked
  (Admin → Users → edit → revoke tokens, or `mcprack user revoke-tokens`,
  which also ends their API and OAuth tokens — the user then needs a new
  configuration) or `SECRET_KEY` rotates. Treat a downloaded client config
  as a credential. Prefer [Optional MCP OAuth](#optional-mcp-oauth) on
  internet-facing installs — OAuth access tokens and ApiTokens are
  individually revocable.
- **Admin account compromise = code execution**: a registered MCP server's
  `command` runs as-is (see Demo mode above) as the `mcprack` OS account, so
  a compromised admin account is equivalent to arbitrary code execution as
  that account. Use strong admin passwords, rotate/delete the
  installer-generated `/etc/mcprack/admin-credentials` password after first
  login, and rely on the systemd hardening in `debian/mcprack.service` as
  the containment boundary — it isn't a full per-command sandbox.

**Optional MCP OAuth** (off by default): set `OAUTH_ENABLED=true` to expose
a built-in OAuth 2.1 Authorization Server so MCP clients authenticate with
`Authorization: Bearer` against the stable `/proxy/mcp/aggregate` URL (or
`/proxy/mcp/<server_id>` for a single server) instead of embedding a signed
path token. See
[Optional MCP OAuth](#optional-mcp-oauth) below. (Web-UI SSO / OIDC login
for humans is still a separate future improvement.)

## Key Features

- **Secrets in Vaultwarden, plain config in the DB** — Only the values an admin marks "citlivé"/sensitive (API keys, tokens, passwords) go to Vaultwarden; everything else lives directly in mcprack's own database, no Vaultwarden round-trip needed
- **User-level credential override** — Users can optionally provide their own credentials for any server (stored as `MCP-<server>-user-<username>` in Vaultwarden, or locally encrypted if Vaultwarden isn't configured)
- **Recommended agent: Cline CLI + local LLM** — mcprack recommends the open-source [Cline CLI](#cline-cli-recommended-agent) (package `cline-client`) over Claude Code / Copilot, and advertises the LLM it should use (`RECOMMENDED_LLM_*`, `GET /api/v1/me/agent`); `mcprack-sync-cline` sets both up in one step
- **Web chat** — `/chat`: talk to the recommended LLM in the browser with your selected MCP servers as tools; every tool call is approved like in Cline (read-only tools optionally automatically); administrators allow or deny it per user (allowed by default) — see [Web chat](#web-chat)
- **Multi-client support** — Generate configs for Cline CLI (`cline`), Claude Code (secret-free `.mcp.json`, see [Claude Code](#claude-code)), Cursor, VS Code / GitHub Copilot (`claude`, `claude-code`, `cursor`, `vscode`/`copilot` API clients)
- **LLM gateway keys for any agent** — signed-in users create their own gateway key (scope `llm:access` only) on `/account/llm` (sidebar: *LLM gateway*) and get a ready setup for Cline, OpenCode, Hermes Agent or any OpenAI-compatible client; configs reference `MCPRACK_LLM_KEY`, so no secret lands in them. `/account/tokens` (*API tokens*) mints tokens for `mcprack-sync-*` and the MCP relay with preset scopes that never reach the admin API. The gateway answers only to such keys
- **Gateway macros in an MCP server's environment** — an administrator can write `{MCPRACK_LLM_URL}` (the gateway address, `PUBLIC_BASE_URL` + `/llm/v1`) and `{MCPRACK_LLM_KEY}` (a personal gateway key of the user the server instance runs for) instead of fixed values into a server's environment (Admin → Servers): e.g. `OPENAI_BASE_URL={MCPRACK_LLM_URL}` and `OPENAI_API_KEY={MCPRACK_LLM_KEY}`. The key is minted at the first spawn and reused while valid, so every call of that MCP server lands in the `llm_usage` ledger under the user — per-user token counting for agent tools such as `mcp-server-cc-token-saver`
- **Chat files as an agent's working folder** — `{MCPRACK_CHAT_FILES}` in a server's environment becomes the folder holding the files of the user's web chats (one subfolder per chat). The `mcprack-mcp-server-filesystem` package presets `FS_ROOT={MCPRACK_CHAT_FILES}`, so agents read the attachments and the files they write appear in the chat for download, also those a tool call writes outside the chat's folder. The quota is soft for such writes; unsaved files expire after `CHAT_ARTIFACT_TTL_SECONDS`. Only administrators can set `FS_ROOT` and `FS_READONLY`
- **Per-user identity for a server** — `{MCPRACK_USER_UID}` in a server's environment becomes a never reused identifier of the user the instance runs for (`mcprack user uid <name>` prints it), so a server can keep users' data apart. `mcprack-mcp-server-rea` uses it to show each user only their own directory
- **LLM usage for users** — `/account/usage` (sidebar: *LLM usage*) shows a signed-in user their own calls, input/cached/output tokens and price in USD per month, grouped by model, client or day; it also works without the gateway (the web chat records into the same ledger). The same data is `GET /api/v1/me/llm/usage` and the management MCP tool `mcprack_get_llm_usage` (admins also get `mcprack_admin_get_llm_usage`). What an upstream charged (`upstream_cost_usd`) is shown to administrators only.
- **OpenAI Codex** — `/download/codex`, `/view/codex` and `GET /api/v1/me/config/codex` give secret-free `[mcp_servers]` tables for `~/.codex/config.toml` (`bearer_token_env_var = "MCPRACK_TOKEN"`, read from `~/.codex/.env`; none with OAuth); `mcprack-sync-codex` keeps them and your skills up to date. The LLM gateway is not offered to Codex, which needs the Responses API
- **Hermes Agent** — [NousResearch hermes-agent](https://github.com/NousResearch/hermes-agent) is a first-class client (`/download/hermes`, `/view/hermes`, `GET /api/v1/me/config/hermes`): a secret-free `mcp_servers` block for `~/.hermes/config.yaml` (`Authorization: Bearer ${MCPRACK_TOKEN}` read from `~/.hermes/.env`, no header with OAuth) plus, when the LLM gateway is on, a `providers.mcprack` entry pointing at `/llm/v1` (`discover_models`, `${MCPRACK_LLM_KEY}` minted with `POST /api/v1/me/llm-key`, `X-MCPRack-Client: hermes-agent` for the usage ledger), so Hermes gets your models, their prices and usage tracking
- **Client sync utilities** — Companion packages `mcprack-sync-cline`, `mcprack-sync-claude`, `mcprack-sync-cursor`, `mcprack-sync-codex`, `mcprack-sync-opencode` and `mcprack-sync-vscode` use a personal API token to register the server groups the user chooses and confirms (one entry per group, `?preset=<group>`) and keep the local IDE/desktop config files up to date (optional systemd user timers, offered by the tool)
- **Terminal application** — [mcprack-tui](https://github.com/VitexSoftware/mcprack-tui) controls a local or remote instance over `/api/v1` from the keyboard; users create its token on `/account/tokens` (purpose *Terminal application (mcprack-tui)*); it includes `proxy:access`, because the agents mcprack-tui starts use the same token on the MCP relay
- **Groups and a test chat on a server's page** — the page lists the server groups containing the server and creates a new private one; when a local LLM is available and you subscribe to the server, **New test chat** opens a chat with only that server and says whether the model really called one of its tools (see [doc/WEB-CHAT.md](doc/WEB-CHAT.md))
- **Server groups and tool chat over the API** — `/api/v1/groups` manages named groups of MCP servers and `/api/v1/chat/complete` with `/api/v1/chat/tool` runs a chat with the tools of one group (used by mcprack-tui). `POST /api/v1/groups/<id>/prepare` starts the group's servers ahead of the chat and reports which are starting, ready or failed. A token needs the `chat:access` scope, and `llm:access` for the chat step, and must name a group. Listing groups also works with `servers:read` (with `config:read` alone, as used by `mcprack-sync-*`, it returns only `id` and `name`) and changing them with `selections:manage`, except groups shared with everybody. Agents manage groups with the management MCP tools `mcprack_list_groups`, `mcprack_create_group`, `mcprack_update_group` and `mcprack_delete_group`. Persistent tool approvals cannot be given through the API, and asking the user before a tool runs is up to the client
- **Admin config hand-off** — Admins can view and download any user's client config from Admin → Users, for users who never log into the web UI themselves
- **Per-user proxy** — Every user connects remotely; stdio servers are spawned on demand, one isolated instance per (user, server) pair, with credentials resolved at spawn time — never embedded in a downloaded config
- **One aggregate endpoint per user** — A downloaded config holds a single URL that exposes every subscribed server, with tools, resources and prompts namespaced by server; one URL per server is still available on request (`?mode=servers`, `mcprack user config … --per-server`)
- **Optional MCP OAuth** — When `OAUTH_ENABLED=true`, clients use `/proxy/mcp/aggregate` (or `/proxy/mcp/<server_id>`) with a Bearer token (OAuth access token or ApiToken `proxy:access`) instead of a signed path secret; discovery + DCR + PKCE included
- **Management MCP server** — With OAuth on, `mcprack-management` is a built-in catalog server: an AI agent can manage subscriptions, personal configuration and (for administrators) the whole catalog — see [MCPRack management MCP server](#mcprack-management-mcp-server)
- **Vaultwarden integration** — Leverages the same `bw-cli` / Secure Note pattern used by the `mcp_rack` Ansible role
- **Works without Vaultwarden too** — If it's not configured, sensitive values fall back to a local Fernet-encrypted column instead; admins can migrate between the two deliberately from Admin → Vaultwarden diagnostics
- **LDAP/AD support** — Optional directory authentication for enterprise deployments
- **JSON REST API** — Full `/api/v1` API (servers, users, selections, overrides, client configs, audit log) for scripts/CI, authenticated with session cookies or personal API tokens, documented with an OpenAPI 3 spec

## Architecture

![mcprack architecture](mcprack/static/mcprack-architecture.svg?raw=true)

**Components:**
- **Flask App**: Core web service, handles auth, server management, config generation, and the per-user proxy (plus the optional MCP OAuth Authorization Server)
- **Database**: Server registry, users, selections, non-secret server config, and (when OAuth is used) OAuth clients / codes / tokens (SQLite, PostgreSQL, or MySQL)
- **Vaultwarden**: Stores sensitive credentials only, when configured — see `secret_store.py`
- **Local encrypted fallback**: Used instead of Vaultwarden when it isn't configured; never both at once for the same value

## Use Cases

**Scenario 1: Team with shared MCP servers**
- Your team has built MCP servers for PostgreSQL, internal APIs, Slack, Jira, etc.
- Developers use Claude Desktop or GitHub Copilot on their own machines
- They need access to different subsets of these servers based on their role
- Solution: Deploy mcprack once, register each server, let users self-serve their configs

**Scenario 2: Enterprise deployment**
- Multiple teams, each with different access controls
- Need to integrate with Active Directory for SSO
- Credentials managed centrally in Vaultwarden
- Solution: mcprack with LDAP enabled, per-team server configurations

**Scenario 3: Remote teams**
- MCP servers hosted on internal network
- Users on different networks/VPNs need to access them
- Solution: this is the default and only mode — every user connects remotely through mcprack's built-in per-user proxy, no extra service to deploy

**Scenario 4: Multi-client support**
- Some users prefer Claude Desktop, others use GitHub Copilot
- Different clients have different config formats
- Solution: mcprack generates client-specific configs automatically

## Quick start (development)

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt

cp .env.example .env   # edit as needed
export $(grep -v '^#' .env | xargs)

flask db upgrade
flask create-admin
flask run
```

Open http://127.0.0.1:5000, log in with the admin account you just created,
register a server under **Servers**, then visit the catalog to select it and
download a config.

### Mascot / branding

The caterpillar mascot can be replaced without touching templates:

```bash
MASCOT_IMAGE=/static/my-mascot.png        # auth/empty-state mascot (default: /static/caterpillar-small.png)
MASCOT_HERO_IMAGE=/static/my-hero.png     # login and error page hero (default: /static/caterpillar-hero.png)
```

Set them in `.env` for development or `/etc/mcprack/env` in production (then
restart mcprack). The value is used directly as the `<img src>`, so it can be
any path the deployment serves; put custom artwork in `mcprack/static/` and
reference it as `/static/<file>`. Empty values fall back to the bundled
images.

### Local preview with the LLM server

`make` targets run a preview instance on http://localhost:18765 against a
throw-away database (`instance/mcprack-preview.db`, fresh `SECRET_KEY` per run)
and the LLM server at `http://10.11.182.105:8080/v1`:

```bash
make run           # start the preview (MFA for admins is off)
make view          # open it in the browser
make sync-models   # discover the models the LLM upstream offers
```

`make sync-models` is for working on the LLM server: after you add, remove or
change presets in `/etc/llama-server/models.ini`, run it to bring the preview
catalog in step. It first applies `flask db upgrade` to the preview database,
then runs `llm sync`: new models arrive **disabled** with no price, models the
upstream no longer lists are marked unavailable. A local model without a context
window gets the one llama.cpp serves (`--ctx-size` divided by the `--parallel`
slots, the smallest among the backends); a value you set is kept. Vision is
ticked or unticked when llama.cpp starts or stops accepting images for the
model. A local model with **automatic price** is repriced once a day from its
measured speed (`mcprack.llm-price.timer`, at least 10 measured calls). Enable and price a model in the web UI (**Admin → LLM models → Edit**; needs a
fresh password like other sensitive admin changes), or on the command line with
`mcprack llm model set <alias> --enable --price-input … --price-output …`.

| Variable | Role |
|---|---|
| `LLM_BASE_URL` | Another LLM endpoint, e.g. `make sync-models LLM_BASE_URL=http://host:8080/v1` (also used by `make run`) |
| `PROVIDER` | Sync one provider only (`local`, `openrouter`), e.g. `make sync-models PROVIDER=local` |

Production uses `mcprack llm sync` instead; see the *LLM gateway* how-to in
the manuals.

### Several LLM servers

The `local` models can run on several llama.cpp machines, each with its own set
of models. `LLM_UPSTREAM_*` stays the backend named `local`; add more on
**Admin → LLM Backends**, over `GET`/`POST /api/v1/admin/llm/backends` and
`PUT`/`DELETE …/backends/<name>`, or on the command line:

```bash
mcprack llm backend add gpu2 --url http://10.0.0.2:8080/v1 --max-parallel 4 --api-key-file -
mcprack llm sync                  # or: llm sync --backend gpu2
mcprack llm backend list          # models, running calls, last error
mcprack llm backend test gpu2
mcprack llm backend set gpu2 --disable
```

A model offered by several backends is **one** entry with one price. For each
call mcprack picks, in this order: a backend with a free slot (`max_parallel`,
use the `--parallel` of llama-server), the one that answered the same user and
client in the last 10 minutes (prompt cache), one with the model already
loaded, then the least busy one and the lower `priority`. When a backend cannot
be reached or answers 502/503/504, the call goes to the next one and the failed
one is avoided for 30 s. A request that was refused, or timed out while being
computed, is not repeated.

- Under one model id every machine must run the same model and quantization;
  mcprack cannot check that. A backend with a smaller context is used only when
  no other can take the call (**LLM Models** shows a warning).
- One call runs on one machine: more machines mean more calls at once, not a
  faster answer or a larger model.
- Each call in progress holds a gunicorn thread; with more machines raise
  `GUNICORN_THREADS`.
- The usage ledger records the backend (`llm usage --group-by backend`,
  administrators only). Keys are stored encrypted and never shown again.
- Redirects from an LLM server are not followed: give its final base URL.
- Moving a backend with a stored key to another scheme, host or port requires
  entering the key again (or removing it).

When the gateway cannot reach its upstream, **Admin → System → Source LLM
Diagnostics** (`/admin/llm/diagnostics`) lists every configured source
(`local`, `openrouter`) with its base URL and whether a key is set, plus the
model inventory. *Test source LLM connectivity* asks each source for its
model list and reports latency or the error; the API key is never shown.

## Installation via pip

mcprack is also [published on PyPI](https://pypi.org/project/mcprack/) as a
standalone package, for trying it out or running it outside of Debian/Ubuntu:

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install mcprack

export SECRET_KEY=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
mcprack db upgrade        # bootstraps the schema on first run
mcprack create-admin
mcprack --host 0.0.0.0 --port 8913
```

The `mcprack` console script forwards to the same Flask management CLI as
the Debian package (`mcprack user list`, `mcprack server show ...`, etc. —
see "Command-line administration" below) and to the same `/api/v1` REST API.
For production use, prefer the Debian package below — it wires up gunicorn,
systemd hardening, and dbconfig-common, none of which pip installs for you.

## Billing image and video generation

Set **Price per GPU second (USD)** on a server (Admin → Servers → edit, or
`price_gpu_second` in `PUT /api/v1/admin/servers/<id>`) and generations made
through it are charged by their run time. The server has to report the time
in the tool result, as
[mcp-server-invokeai](https://github.com/VitexSoftware/mcp-server-invokeai)
does; other servers stay free. The charges show up with LLM usage (web "Usage"
page, `/api/v1/me/llm/usage`, `mcprack_get_llm_usage`) with `gpu_seconds`.

Each job is billed once, at the price valid when it was queued; failed and
canceled jobs are not billed. Jobs whose result nobody fetched are collected by
`mcprack billing settle` (the `mcprack.billing-settle.timer` unit). Users who
can point a private instance at their own InvokeAI are charged there as well.

## Command-line administration

Besides the web UI, users, MCP catalog servers, and per-server credentials
can all be managed from the command line via `cli.py`, registered onto
mcprack's Flask CLI. Use the `mcprack` launcher (e.g. `mcprack user list`);
in development, invoking the same commands via `flask <command>` still works.
On a Debian install, the `mcprack` launcher script forwards any non-flag
first argument the same way, so
`mcprack user list` works too (see "Installation (Debian/Ubuntu package)"
below) — run it as root (e.g. `sudo mcprack user list`), since it needs to
read the real `SECRET_KEY` out of `/etc/mcprack/env`, which is `0640
root:mcprack` and unreadable by other users. With no arguments, or
arguments starting with `-`, `mcprack` runs
the dev server instead (`mcprack --host 0.0.0.0 --port 8913`).

**`user`** — manage mcprack accounts:

```bash
mcprack user list
mcprack user create --username alice --admin   # prompts for password if omitted
mcprack user passwd alice
mcprack user enable alice
mcprack user disable alice                     # blocks login without deleting
mcprack user promote alice
mcprack user demote alice
mcprack user revoke-tokens alice               # proxy URLs, API and OAuth tokens; stops their MCP servers
mcprack user token create alice --name ci --scope proxy:access --scope llm:access \
    --expires-in-days 365 --output /root/alice.token   # one token; raw value only in the 0600 file
mcprack user token list alice                  # --all includes revoked/expired
mcprack user token revoke alice 42
mcprack user mfa-status alice
mcprack user mfa-reset alice
mcprack user delete alice --yes
mcprack user starter-group --all              # the "MCPRack" group for accounts that predate it
```

**`server`** — manage MCP catalog servers:

```bash
mcprack server list
mcprack server show jenkins                    # non-secret config only
mcprack server edit jenkins --label "Jenkins CI" --disabled
mcprack server enable jenkins
mcprack server disable jenkins
mcprack server delete jenkins --yes             # also clears stored secrets

# test one server: MCP handshake + print its tools/resources/prompts;
# exit status is 0 only when the server answers (catches broken deps too)
mcprack server test jenkins
mcprack server test jenkins --json

# same probe for a raw stdio command, no catalog entry needed — this is the
# form used by autopkgtest smoke tests of mcp-server-* deb packages
mcprack server probe /usr/bin/mcp-server-jenkins --set-env JENKINS_READ_ONLY=true

# edit env/key metadata in one command
mcprack server edit multiflexi \
  --set-env MULTIFLEXI_HOST=https://flexibee-dev.spoje.net:5434/api/VitexSoftware/MultiFlexi/1.0.0 \
  --set-env MULTIFLEXI_USERNAME=admin \
  --add-secret-key MULTIFLEXI_PASSWORD \
  --add-required-key MULTIFLEXI_HOST

# fill a server's config from a .env file (credential-looking keys become secrets)
mcprack server import-env multiflexi /root/multiflexi.env

# check a package's server.json manifest, or convert a legacy lhm.plugin.json
mcprack server manifest-validate server.json
mcprack server manifest-convert lhm.plugin.json --package mcp-server-netbox -o server.json
```

`mcprack server create` registers a new catalog server; it is what the
`mcprack-mcp-server-*` companion packages call from their `postinst` — see
[`doc/PACKAGING-MCP-SERVERS.md`](doc/PACKAGING-MCP-SERVERS.md) for its
reference and for the `server.json` manifest.

**`secret`** — manage a server's credential (secret env var) values:

```bash
mcprack secret backend                          # Vaultwarden or local encrypted fallback?
mcprack secret list jenkins
mcprack secret set jenkins JENKINS_TOKEN
mcprack secret unset jenkins JENKINS_TOKEN
```

Every command and option has `--help` (e.g. `mcprack user create --help`),
generated automatically, so it's not duplicated here in full — on a
Debian install, `man mcprack` also covers the full command reference.

**`user server`**, **`user override`**, **`user config`**, and
**`template`** — let an admin fully configure a non-technical user's
server access, config selection, individual credentials, and generated
config without that user ever logging in; see
[`doc/ADMIN-USER-CONFIG.md`](doc/ADMIN-USER-CONFIG.md) for the full guide
(web UI and CLI side by side).

This CLI does not cover the pip/npm/docker server installer subsystem
below, which stays UI-only; `server show` only surfaces a server's
`install_method`/`installed_version` read-only.

For debugging a per-user proxy URL end to end — rather than administering
the catalog — see `mcprack-mcp-probe` under "Diagnosing a proxy URL" below.

## REST API

Training mode ("pay with data") endpoints: `GET/PUT/DELETE /api/v1/me/training`,
admin export `GET /api/v1/admin/training/export?since=YYYY-MM-DD` and
`DELETE /api/v1/admin/users/<id>/training-samples`. See
[doc/TRAINING-MODE.md](doc/TRAINING-MODE.md).


Besides the web UI and CLI, mcprack exposes a JSON REST API at `/api/v1`,
for scripts, CI pipelines, or any external integration. It's authenticated
the same way as the rest of the app — a session cookie from `/login` — plus
a new bearer-token option for callers that can't hold a browser session:

```bash
# session-cookie flow (browser-like)
curl -c cookies.txt -d "username=admin&password=..." http://localhost:5000/login
curl -b cookies.txt http://localhost:5000/api/v1/me

# personal API token flow (scripts/CI — mint once, reuse anywhere)
TOKEN=$(curl -b cookies.txt -X POST http://localhost:5000/api/v1/tokens \
  -H 'Content-Type: application/json' -d '{"name":"ci-script"}' | jq -r .data.token)
curl -H "Authorization: Bearer $TOKEN" http://localhost:5000/api/v1/servers
curl -H "Authorization: Bearer $TOKEN" http://localhost:5000/api/v1/me/config/claude
```

The raw token is shown exactly once, at creation — only its hash is stored,
so it can't be recovered later. Revoke a token with
`DELETE /api/v1/tokens/{id}`, done as the same user who created it.

Tokens can optionally expire and be scope-restricted at creation
(`expires_in_days` or `expires_at`, and `scopes`, in the POST body). An
expired token is rejected with `401`; a token whose scopes don't cover an
endpoint is rejected with `403 insufficient_scope`. A token created without
a scope list is unrestricted, so existing tokens keep working unchanged.
Known scopes: `profile:read`, `tokens:manage`, `servers:read`,
`selections:manage`, `overrides:manage`, `config:read`, `proxy:access`,
`admin:read`, `admin:write` (`proxy:access` authenticates the tokenless
`/proxy/mcp/aggregate` and `/proxy/mcp/<server_id>` routes, with or without
OAuth, unless `PROXY_BEARER_ENABLED=false`; `admin:write` also
covers GETs; scopes never grant admin — the token's user must still be an
admin). A scoped token can only create tokens whose scopes are a subset of
its own, and which don't outlive it.
The client sync utilities only need `config:read`:

```bash
# a read-only config-sync token, valid for 90 days
curl -b cookies.txt -X POST http://localhost:5000/api/v1/tokens \
  -H 'Content-Type: application/json' \
  -d '{"name":"claude-sync","scopes":["config:read"],"expires_in_days":90}'
```

**Coverage:** `/me` (profile), `/tokens` (self-service API tokens),
`/servers` + `/admin/servers` (catalog, admin CRUD), `/me/catalog` (the
catalog with the caller's permission and subscription state),
`/servers/{serverId}/configuration-schema` (which values a user may set, with
type, default and choices, and which required ones are still missing),
`/me/selections` (+ `/me/selections/{serverId}` to subscribe or unsubscribe
one server), `/me/access-requests` (+ `/me/access-requests/{serverId}` to
ask for a server), `/admin/access-requests` (review and approve or deny),
`/me/overrides/{serverId}`, `/me/config/{client}` (`?mode=servers` for one
URL per server instead of the aggregate), `/admin/users`, and
`/audit-log` (admin, same filters as the web UI). Every response is a JSON
envelope — `{"data": ...}` on success, `{"error": {"code", "message"}}` on
failure — and list endpoints are paginated (`?page=`, `?per_page=`).

**Admin-managed user configuration:** everything an admin can do for a
non-technical user from Admin → Users or the `mcprack` CLI (see
[`doc/ADMIN-USER-CONFIG.md`](doc/ADMIN-USER-CONFIG.md)) is also available
as JSON API calls, so third-party applications can drive mcprack directly:
`/admin/users/{userId}/selections`,
`/admin/users/{userId}/overrides/{serverId}`,
`/admin/users/{userId}/config/{client}`, `/admin/templates` (+
`/admin/templates/{templateId}`), and
`/admin/users/{userId}/apply-template`.

**OpenAPI 3 spec:** served live at `/api/v1/openapi.json` (source in
`openapi/openapi.yaml`), so it can be imported into Postman, fed to a
codegen tool (e.g. `openapi-generator-cli generate -i
http://localhost:5000/api/v1/openapi.json -g <language>-client` to build a
client SDK), or validated with `openapi-spec-validator`. Every operation
declares a stable `operationId` specifically so codegen tools produce
clean method names.

### MCPRack management MCP server

mcprack has a built-in control-plane MCP server, `mcprack-management`, that
lets an AI agent do what a user — or an administrator — does in the web UI.

**As a catalog server.** With `OAUTH_ENABLED=true`, mcprack registers
`mcprack-management` ("MCPRack Management", category `mcprack`) in the
catalog at start-up, unless a server of that name is already there. From
then on it is an ordinary catalog entry:

- an administrator can disable it or restrict it per user like any other
  server (with `STRICT_SERVER_PERMISSIONS` a non-admin needs an allow row,
  or asks for access from the server card);
- every **new account** gets it ready to use: permission, subscription and a
  private server group **MCPRack** holding it, whose URL (**Server groups**) is
  all an AI agent needs to manage mcprack for its owner. The user may edit or
  delete the group and it does not come back. A configuration template removes
  the subscription only when it denies the server. Existing accounts get the
  same with `mcprack user starter-group USERNAME` or `--all`; an explicit deny
  is always kept;
- once subscribed, it is reached the same way as every other subscribed
  server: through the user's aggregate endpoint, or through its own relay
  URL shown on the server card. Generated client configurations contain no
  separate `mcprack-management` entry, and the overview page shows no
  management URL;
- personal overrides are switched off for it — there is nothing to
  configure.

Through the relay the tools act as the user the proxy credential belongs
to: the user's own tools, plus the administrative ones when that user is an
administrator (one who still has to set up two-factor authentication under
`MFA_REQUIRED_FOR_ADMINS` gets only the user's own tools until they do). An
administrator who subscribes to it therefore puts
administrative operations behind their MCP proxy credential — treat that
client configuration as an administrator credential, and prefer OAuth over
a path-token URL for it.

**As a direct endpoint.** The same server also answers at

```text
https://mcprack.example.test/mcp/management
```

for a client that connects to it on its own. It uses the same OAuth client
login as the MCP proxy, but asks for management scopes instead of only
`mcp`:

- `mcprack:read` — profile, catalog, subscriptions, and generated configs
- `mcprack:manage` — subscriptions and personal server configuration
- `mcprack:admin:read` — administrator read-only operations
- `mcprack:admin:write` — administrator mutations

OAuth never turns a normal user into an administrator. Administrative tools
are listed only for an administrator and the existing user role is checked
again when every tool is called.

Either way, the server exposes explicit, annotated MCP tools for:

- browsing the catalog and requesting access;
- subscribing, unsubscribing, and viewing user selections;
- reading the permitted configuration schema and setting personal values;
- generating an MCP client configuration;
- administering servers, users, permissions, access requests, selections,
  overrides, templates, and the audit log.

Mutating tools dispatch through the same `/api/v1` handlers as the web UI.
They therefore retain ACL checks, server endpoint validation, environment
policy, demo-mode restrictions, audit records, and administrator re-use of
the bearer credential model. Browser cookies are intentionally not accepted
by the control endpoint. Secret values are never returned by its standard
read tools; only key names and secret classification are available.

If OAuth is disabled, no catalog entry is registered, but the direct
endpoint can still be used by an MCP client that supports a fixed bearer
header. Mint a dedicated, expiring, scope-limited
personal API token in Account → API tokens. Do not put an unrestricted
administrator token in a client configuration committed to source control.
Prefer separate tokens with the minimum required scopes.

## Service logo and package icon

A server has two icons with different meanings. The **package icon** is the
AppStream stock icon of its Debian package; it stands for "an MCP server for
service X" and often carries the Model Context Protocol mark. The **service
logo** is the logo of the target service itself, named by `serviceIcon` in the
server's `server.json` (`_meta` → `…/publisher-provided` →
`cz.vitexsoftware.mcp`) and installed into the hicolor theme. Listings show the
service logo; the server page adds the package icon as a small badge. Without
`serviceIcon` the package icon is used as before. `/icon/server/<id>` serves
the service logo, `?kind=package` the package icon.

## Several instances of a server, your own icons

Anybody who may use a server that allows user overrides can create a private
**instance** of it on its page, for example `mcp-server-email` once for
`sales@` and once for `finance@`. The short name becomes part of the tool
prefix (`email_finance__…`). An instance is visible only to its owner, takes
the endpoint and the administrator's defaults from the parent, follows the
parent's permissions, and has its own configuration and secrets.

On the same page every user can upload their **own icon** for a server (PNG,
JPEG, GIF, WebP or SVG up to 256 KB); only they see it.

Agents can do both through `mcprack-management` (`mcprack_create_instance`,
`mcprack_set_server_icon`, …) or the REST API (`/api/v1/me/instances`,
`/api/v1/me/servers/<id>/icon`). Administrators list and delete instances with
`/api/v1/admin/instances`. Both features are blocked in demo mode.

## Database

`SQLALCHEMY_DATABASE_URI` defaults to SQLite but PostgreSQL
(`postgresql+psycopg2://...`, needs `psycopg2-binary` /
`python3-psycopg2`) and MySQL (`mysql+pymysql://...`, needs `PyMySQL` /
`python3-pymysql`) both work — see `requirements-db.txt`.

Pooled database connections are checked before reuse (`pool_pre_ping`), so
connections closed by a database restart are replaced before a request uses
them. This does not retry transactions interrupted by an outage or hide an
unavailable database; see [Configuration troubleshooting](doc/CONFIGURATION-TROUBLESHOOTING.md#http-500-after-a-database-restart).

## Credentials (Vaultwarden)

In the server edit form, each environment variable row has a "citlivé"
(sensitive) checkbox. Only rows marked sensitive — API keys, tokens,
passwords, and the HTTP auth token key, which is always forced sensitive —
ever leave mcprack's own database. Non-sensitive config (base URLs, regions,
log levels, ...) stays directly in the DB and never touches Vaultwarden.

Sensitive values (a server's defaults, and any personal override a user
sets) live in Vaultwarden — mcprack talks to it the same way the `mcp_rack`
Ansible role does (`bw-cli`, Secure Notes named `MCP-<server-name>` /
`MCP-<server-name>-user-<username>`, plain `KEY=value` lines) — *when
Vaultwarden is configured*. If `BW_SERVER` is unset, the same sensitive
values are stored instead in a local Fernet-encrypted column, keyed off a
subkey derived from `SECRET_KEY`. Which backend is authoritative is decided
purely by configuration, never by live reachability — an unreachable but
configured Vaultwarden is a hard error, not a silent fallback. Admins can
move data between the two deliberately from Admin → Vaultwarden diagnostics
(e.g. after configuring Vaultwarden for the first time, or before a planned
Vaultwarden outage). A failed Vaultwarden deletion is reported instead of
claiming a credential reset succeeded.

### 1. Get an API key from Vaultwarden

1. Log in to the Vaultwarden web vault you want mcprack to use (e.g. the same
   instance `mcp_rack` already uses, such as
   `https://vaultwarden-dev.proxy.spojenet.cz`).
2. Go to **Account Settings → Security → Keys** (or **API Key**) and
   generate/view the API key. Note the **client_id**, **client_secret**, and
   your account's **master password** — these three plus the server URL are
   everything mcprack needs.

### 2. Set the connection variables

Set these four (plus optionally `BW_ITEM_PREFIX`, default `MCP-`) in your
environment — `.env` for local development, `/etc/mcprack/env` in
production (see `debian/README.Debian`):

```bash
BW_SERVER=https://vaultwarden-dev.proxy.spojenet.cz
BW_CLIENTID=user.xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
BW_CLIENTSECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
BW_PASSWORD=your-vaultwarden-account-master-password
```

`BW_BIN` (default `/usr/bin/bw`) and `BITWARDENCLI_APPDATA_DIR` (where `bw`
keeps its login/session state) rarely need changing from their defaults.

### Faster reads: native API client (experimental)

With `BW_BACKEND=api` (default `cli`) mcprack reads Secure Notes directly
through the Vaultwarden HTTP API, using the same four `BW_*` connection
variables. Saving and deleting secrets and the diagnostics wizard still use
`bw`, so it remains required. If an API read fails, a warning is logged and
`bw` is used instead. Accounts with Argon2id key derivation need
`python3-argon2` or a `python3-cryptography` with Argon2id. Set the variable
in `/etc/mcprack/env` and restart `mcprack.service`.

### 3. Verify the connection

Log in as an admin and open **Vaultwarden diagnostics** in the nav bar (or
go straight to `/admin/vaultwarden/wizard`). It checks each prerequisite in
order — `bw` installed, `BW_SERVER` set and reachable, API key valid,
master password unlocks the vault — and stops at the first failing step
with a specific fix, instead of just showing `bw`'s raw error text. Re-run it
after editing `/etc/mcprack/env` and restarting `mcprack.service` so the
updated environment is loaded.

Once every step is green, admins can save server credentials (they're
written straight to a `MCP-<server-name>` Secure Note) and users can
download/view configs (which read those notes back and merge in any
personal override).

## Audit log

mcprack keeps an append-only audit trail so a problem (a broken server, a
credential issue, an unexpected proxy) can be traced back to which MCP
server and which user caused it. It is **always on** — there is no
opt-in/opt-out flag, since this is a security feature, not an optional
convenience.

### What's logged

Each event records: timestamp (UTC), the acting user (if any — some events
are system-initiated, e.g. idle proxy cleanup), the MCP server involved, the
action, whether it succeeded, a short error code/message on failure, the
client's source IP/hostname, how long it took, and a `request_id` UUID that
correlates multiple events from a single incoming request (e.g. a
credential lookup followed by a proxy start).

Events currently logged:

- `login` / `login_failed` — every login attempt (`auth.py`)
- `config_download` — a user downloading their client config (`catalog.py`)
- `credential_access` — a server's secrets being resolved from Vaultwarden
  (`vaultwarden.py`) — logs *that* access happened, never the values
- `proxy_start` / `proxy_stop` — a per-user FastMCP proxy instance starting,
  being stopped by an admin, or reaped for being idle (`user_proxy.py`)
- `admin_change` — admin actions: server/user create/edit/delete, and audit
  archival runs themselves (`admin.py`, `flask audit-archive`)

### What's NOT logged

Request or response bodies, tool call arguments/results, and credential
values are never written to the audit log — only the fact that an access or
call happened. `error_message` is a short description, never raw request
content.

Registering or editing an MCP server defines what the service user *executes*,
so those entries say what changed: the old and new **command** and **URL**
(host and port only; the path appears as a fingerprint, since webhook-style URLs keep a secret in it), the argument **count and a fingerprint**
(`sha256:…`, never the arguments — they sometimes carry a `--token`), and the
**names** — not values — of added or removed environment keys.

### Viewing it

Admins can browse the trail at **Admin → Audit Log**
(`/admin/audit-log`), filterable by server, user, time window, and
errors-only. Click the 🔗 on a row to see every event sharing its
`request_id`. There is no way to edit or delete individual entries from the
UI — the table is append-only by design (by convention: see the next section for
what happens when somebody with database access ignores it).

### Tamper evidence: the audit mirror

Whoever can write to the database can edit or delete audit rows, and nothing in
the table would show it. So every event is **also** written, as one line with an
HMAC, somewhere the database does not control:

- to standard error — the systemd journal of the service
  (`journalctl -u mcprack | grep AUDIT`), which you can ship off the host; and
- to a file, `/var/log/mcprack/audit.log` by default when that directory is
  writable (`AUDIT_LOG_FILE=/other/path`, or `off`), rotated by logrotate.

A line holds the row's id and the same fields as the row (never bodies or
credentials) and a MAC keyed from `SECRET_KEY` (`SECRET_KEY_FALLBACKS` keeps old
lines verifiable after a rotation). An event whose row could not be written —
database down, or sabotaged — is still logged, with `"id": null`.

```bash
flask audit-verify                         # check the table against /var/log/mcprack/audit.log (+ rotated copies)
flask audit-verify --log /srv/shipped/audit.log --days 30
flask audit-verify --strict                # rows without a log line fail too
```

It reports **DELETED** (a line with no row), **ALTERED** (a row that differs from
its line, with the fields), **TAMPERED LOG** (a line whose MAC is wrong) and rows
**without any line** (inserted, or written while the mirror was off — a warning,
a failure with `--strict`). Exit status 1 on the first three. Lines older than
`AUDIT_RETENTION_DAYS` are not checked, because `audit-archive` legitimately
removes those rows. **REUSED ID** means two different events carry the same id —
a row was deleted and the next event was given its id (SQLite re-uses the highest
id), which would otherwise hide the deletion. After *restoring a database backup*
this is expected (new events reuse the ids of the ones the backup lost): rotate
the log when you restore, and verify the new one. A deleted *user* blanks the reference in old rows
(`ON DELETE SET NULL`); that is not reported as tampering.

This is tamper-**evidence**, not prevention, and it only means something if the
attacker cannot also rewrite the log: ship the journal off the host
(`systemd-journal-upload`, rsyslog `imjournal`) or make the file append-only
(`chattr +a /var/log/mcprack/audit.log`; logrotate then needs `nocreate`-style
handling or `chattr -a` in a prerotate step). Run `audit-verify` periodically
(cron) and alert on a non-zero exit. `AUDIT_MIRROR_ENABLED=false` switches the
mirror off; `AUDIT_MIRROR_STDERR=false` only the journal copy.

### Retention & archival

`AUDIT_RETENTION_DAYS` (default `90`) controls how long entries are kept.
Nothing deletes automatically — run the CLI command periodically (e.g. from
cron) to export old entries and then purge them:

```bash
flask audit-archive                       # archive entries older than AUDIT_RETENTION_DAYS, as JSON
flask audit-archive --format csv          # export as CSV instead
flask audit-archive --days 30             # override the retention window for this run
flask audit-archive --output /path/to.json
flask audit-archive --dry-run             # just report how many entries would be archived
```

The export always happens before anything is deleted, and the archival run
itself creates one more `admin_change` audit entry (who/when ran it, how
many rows were purged) — so even the cleanup of old rows leaves a trace.

## Observability (OpenTelemetry)

mcprack can export distributed traces and metrics over OTLP to any
self-hosted OpenTelemetry Collector (Grafana Alloy, the vanilla OTEL
Collector, Jaeger, Tempo, ...). Like the audit log, this is about an
intranet deployment being able to see what's happening — but unlike the
audit log, it is **opt-in**: with `OTEL_ENABLED` unset/false, `telemetry.py`
is a complete no-op (no spans, no metrics, no network calls), and none of
the `opentelemetry-*` packages even need to be installed.

![Grafana Scrrenshot](grafana/grafana-dashboard-screenshot.png?raw=true)

### Architecture

```
mcprack (Flask + SQLAlchemy + FastMCP proxy)
   │  OTLP (grpc or http/protobuf)
   ▼
OTEL Collector / Grafana Alloy
   │
   ├──▶ Jaeger / Tempo   (traces)
   └──▶ Prometheus / Loki (metrics)
```

### Enabling it

Install the optional dependencies (`pip install -r requirements-otel.txt`,
or the `python3-opentelemetry-*` Debian packages — see `debian/control`),
then set:

| Variable | Default | Notes |
|---|---|---|
| `OTEL_ENABLED` | `false` | Master switch. Everything below is ignored while this is off. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | *(empty)* | Base URL of the Collector, e.g. `http://10.11.56.226:4318`. |
| `OTEL_SERVICE_NAME` | `mcprack` | `service.name` resource attribute. |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | `http/protobuf` | See table below. |
| `OTEL_TRACES_SAMPLER` | `parentbased_always_on` | Passed through as a resource/env hint; not itself validated. |
| `OTEL_TRACE_UI_URL_TEMPLATE` | *(empty)* | URL template for the "View trace" link on an audit log entry's detail page — see below. |

### Supported `OTEL_EXPORTER_OTLP_PROTOCOL` values

| Value | Supported? | Notes |
|---|---|---|
| `http/protobuf` | ✅ (default) | Uses `opentelemetry-exporter-otlp-proto-http`, typically port `4318`. |
| `grpc` | ✅ | Uses `opentelemetry-exporter-otlp-proto-grpc`, typically port `4317`. Whatever port is in `OTEL_EXPORTER_OTLP_ENDPOINT` is used as-is — mcprack never rewrites it. |
| `http/json` | ❌ | **Not supported.** The Python OTLP SDK, unlike the JS SDK, ships no JSON-over-HTTP exporter — only protobuf-over-HTTP and gRPC exist. Setting this logs a startup warning and mcprack transparently falls back to `http/protobuf`; it never fails to start over this. |
| anything else | ❌ | Same fallback-with-warning behavior as `http/json`. |

Check **Admin → OTEL Diagnostics** (`/admin/otel/wizard`) to see the
effective (post-fallback) protocol, whether a fallback happened, and to
fire a one-off test span/metric at the configured endpoint.

If multiple mcprack instances share one Collector, that test signal tags
itself `server_name="otel-diagnostics@<hostname>"` (plus explicit
`mcprack.diagnostics.hostname` / `mcprack.diagnostics.service_name`
attributes) so you can tell which instance it came from directly from the
signal itself — it deliberately does not rely on the Collector correctly
propagating OTLP resource attributes (`service.name`, `host.name`), since
a `prometheus` exporter without `resource_to_telemetry_conversion` enabled
never turns `service.name` into a per-series label, and a Collector's own
`resourcedetection` processor stamps `host.name` with *its own* hostname,
not the origin's.

### Example `.env` — testing against the shared 10.11.56.226 stack

```bash
OTEL_ENABLED=true
OTEL_SERVICE_NAME=mcprack-demo
OTEL_EXPORTER_OTLP_ENDPOINT=http://10.11.56.226:4318
OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
```

Grafana itself is at `http://10.11.56.226:3000`; `4318` is the OTLP
http/protobuf receiver in front of it (Alloy or an OTEL Collector — verify
with your platform team which signals it currently forwards to
Loki/Tempo).

### Trying it locally instead

`docker-compose.otel.yml` brings up a local Jaeger (with its own built-in
OTLP receiver) so you can see traces end to end without touching the shared
instance:

```bash
docker compose -f docker-compose.otel.yml up -d
# then run mcprack with OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
# Jaeger UI: http://localhost:16686
```

Add `--profile collector --profile grafana` to also get a Collector, Prometheus,
and a provisioned local Grafana (`http://localhost:3001`, anonymous
viewer access) for trying out the metrics dashboard below — see the
comments at the top of `docker-compose.otel.yml` for the exact ports and
`OTEL_EXPORTER_OTLP_ENDPOINT` to use in that mode.

### Grafana dashboard

`grafana/mcprack-otel-dashboard.json` is a ready-to-import dashboard
covering the three custom metrics above: MCP call rate (success vs error)
and p50/p95/p99 duration by server, config downloads by client type, and a
trace search panel scoped to mcprack's service name. Import it via
**Dashboards → Import** in any Grafana that has a Prometheus datasource
fed by the OTEL Collector's metrics exporter (e.g. the shared
`http://10.11.56.226:3000` instance, or the local one from
`--profile grafana` above) — you'll be prompted to pick that datasource
for `${DS_PROMETHEUS}` (and, optionally, a Tempo datasource for
`${DS_TRACES}`, if your Collector forwards traces there).

To jump straight from one specific audit log entry to its trace instead of
browsing the dashboard, use the "View trace" button described below —
that's the `audit.request_id`-correlated path, not this dashboard.

### What gets traced

Automatic: every Flask request/response (via
`opentelemetry-instrumentation-flask`) and every SQLAlchemy query (via
`opentelemetry-instrumentation-sqlalchemy`).

Custom spans around the operations that actually matter for troubleshooting
an MCP problem:

- `mcp.server.call` — a request forwarded through a user's per-user proxy to
  a stdio MCP server (`server_name`, `transport` attributes)
- `vaultwarden.lookup` — a Vaultwarden Secure Note read (`secret_name_hash`
  attribute only — a one-way hash of the item name, never the name or the
  secret value)
- `catalog.generate_config` — building a client config for download/view
- `mcp.proxy.start` / `mcp.proxy.stop` — per-user FastMCP proxy lifecycle

Metrics (OTEL Meter, not just traces):

- `mcp_server_calls_total` (counter; labels `server_name`, `result`)
- `mcp_server_call_duration_seconds` (histogram; label `server_name`)
- `config_downloads_total` (counter; label `client_type`)

**Credential and audit content never reaches a span or metric** — the same
rule the audit log follows (see above). Span/metric attributes are limited
to identifiers (server names, hashed secret names), outcomes, and
durations; request/response bodies and secret values are never attached.

### Correlating a trace with an audit log entry

The audit trail already generates a per-request UUID (`audit.py`,
`flask.g`) to tie together everything that happened during one incoming
request. mcprack does not overwrite OpenTelemetry's own (SDK-generated)
trace ID with that UUID — instead, every custom span tags itself with the
UUID as the `audit.request_id` **span attribute**, so you look a trace up
by that attribute rather than by trace ID. On the audit log's request
detail page (`/admin/audit-log/request/<id>`), the "View trace" button
builds its link from `OTEL_TRACE_UI_URL_TEMPLATE`, substituting
`{request_id}` (and the identical `{trace_id}` alias, for templates that
read more naturally that way) — point it at a saved search/query in your
trace UI that filters on that attribute, e.g. for Grafana/Tempo using
TraceQL:

```bash
OTEL_TRACE_UI_URL_TEMPLATE="http://10.11.56.226:3000/explore?left=%7B%22datasource%22:%22tempo%22,%22queries%22:%5B%7B%22query%22:%22%7B%20.audit.request_id%20%3D%20%5C%22{request_id}%5C%22%20%7D%22%7D%5D%7D"
```

Leave it unset and the button just says "not configured" instead of
linking anywhere.

## Monitoring (Zabbix)

`/health` (unauthenticated) only reports that the app and its database are up.
To catch a broken MCP server before users do, mcprack also offers
`GET /health/servers`: it performs a real MCP handshake (`initialize` +
`tools/list`) against every enabled server and returns one entry each
(`ok`, `tools`, `latency_ms`, `error`). A backend that crashed on startup
reports `ok: false` even though the relay itself still answers 200.

Enable it in `/etc/mcprack/env` (the endpoint returns 404 while the token is unset):

```
MONITORING_TOKEN=<long random string>
MONITORING_USER_ID=<id of a normal mcprack user used for probing>
MONITORING_CACHE_TTL=120        # optional, seconds between background refreshes
```

Probes run as `MONITORING_USER_ID` (its credentials and overrides apply);
servers that need configuration this user lacks are reported as
`ok: null, error: "unconfigured"` and are not alerted on. Results come from
a background refresh, never from inside the request, so the first call after
a restart returns `{"pending": true}`.

A probe only contacts Vaultwarden where it genuinely needs credentials: a
cold stdio spawn (a server start) or a network handshake carrying an auth
header. An already-running instance is probed on its port directly, with no
credential resolution at all — the refresh runs every couple of minutes and
must not be a periodic Vaultwarden client (a single failing `bw unlock` would
otherwise mark every credential-backed server broken at once).

```
curl -H "Authorization: Bearer $MONITORING_TOKEN" https://mcprack.example.org/health/servers
```

The same report has an `llm` list with every configured LLM engine: each
enabled backend, OpenRouter, and the recommended LLM when it is a different
server (a loopback address is skipped, it means the client's machine). Each
is checked with `GET <base_url>/models` and reported with `ok`, `models`,
`latency_ms` and `error`, never with a key. An engine stopped on purpose
should be disabled in mcprack, otherwise it is reported as down.

The package ships a Zabbix 7.4 template in `/usr/share/doc/mcprack/zabbix/template_mcprack.yaml`:
**MCPrack by HTTP** (health, per-server discovery with status/tools/latency/last error,
LLM engine discovery with an engine-unavailable trigger,
stale-report and endpoint-down triggers; set `{$MCPRACK.URL}` and the secret macro
`{$MCPRACK.MONITOR_TOKEN}` on the host) and **MCPrack service by Zabbix agent**
(systemd unit state, TLS certificate expiry; Zabbix agent 2). `mcprack-mcp-probe --tools URL` also exits non-zero when a
server returns no tools, for ad-hoc checks.

## Tests

```bash
pytest
```

## Installation (Debian/Ubuntu package)

mcprack is published as a `.deb` on the VitexSoftware APT repository.

```bash
sudo apt install lsb-release wget
sudo wget -O /usr/share/keyrings/vitexsoftware.gpg https://repo.vitexsoftware.com/KEY.gpg
sudo wget -O /etc/apt/sources.list.d/vitexsoftware.sources https://repo.vitexsoftware.com/vitexsoftware.sources
sudo apt update

sudo apt install mcprack
```

The postinst wizard sets up the database via `dbconfig-common` (SQLite,
PostgreSQL, or MySQL), writes `/etc/mcprack/env`, runs migrations, and
creates an initial `admin` account (random password saved to
`/etc/mcprack/admin-credentials`). See `debian/README.Debian` for the
full post-install configuration steps, and [repo.vitexsoftware.com](https://repo.vitexsoftware.com/)
for other available packages.

The package maintainer script runs `mcprack db upgrade` automatically on every
install and upgrade. If a migration fails, package configuration fails with the
database error and must be retried after the problem is fixed; apt does not
silently continue with the old schema. The service remains compatible with
manual recovery by running `mcprack db upgrade` before restarting it.
With OAuth enabled, management catalog registration is deferred with a warning
until the database reaches the bundled migration head, so it cannot block
the migration command itself. See
[startup and migration troubleshooting](doc/CONFIGURATION-TROUBLESHOOTING.md).

## Ansible Collection

For unattended/repeatable deployments, mcprack can also be installed and
managed with the [`vitexsoftware.mcprack`](https://github.com/VitexSoftware/mcprack-ansible-collection)
Ansible collection instead of running `apt install` by hand.

It provides:

- **`vitexsoftware.mcprack.app`** — a role that installs the `.deb`
  package above, configures `/etc/mcprack/env` (database, LDAP,
  Vaultwarden, `DEMO_MODE`/`STRICT_SERVER_PERMISSIONS`, ...), optionally
  fronts it with an nginx reverse proxy and UFW firewall rules, waits for
  `/health`, and provisions local admin accounts and catalog servers.
- **Idempotent modules** wrapping this project's own command-line
  administration surface (see [Command-line
  administration](#command-line-administration) above) —
  `mcprack_server`, `mcprack_user`, `mcprack_secret`, `mcprack_template`,
  `mcprack_template_apply`, and the `mcprack_user_access` /
  `mcprack_user_selection` / `mcprack_user_override` / `mcprack_user_config`
  family for per-user server access, pre-selection, credential overrides,
  and generated client configs.

```bash
ansible-galaxy collection install vitexsoftware.mcprack
```

```yaml
- hosts: mcprack_servers
  become: true
  roles:
    - role: vitexsoftware.mcprack.app
      vars:
        mcprack_domain: mcprack.example.com
        mcprack_admin_users: [alice]
        mcprack_catalog_servers:
          - name: netbox
            label: NetBox
            transport: http
            url: "https://netbox.example.com/mcp"
            category: infra
```

Note this collection manages the mcprack *application* itself — it does
not install or run individual MCP servers' own runtime (e.g. as systemd
services); see [Remote access to stdio MCP
servers](#remote-access-to-stdio-mcp-servers) below for that.

## Packaging

See `debian/` — builds a `.deb` following the same conventions as other
VitexSoftware Flask apps (e.g. `abraflexi-yearend`): system Python packages,
no virtualenv, `gunicorn` + systemd. See `debian/README.Debian` for the
post-install configuration steps.

## Remote access to stdio MCP servers

Users always connect remotely — mcprack never assumes a user's Claude/Copilot
client runs on the same machine as mcprack itself. So a stdio server is never
handed to a client as a raw local spawn command: the downloaded config always
points at a per-user proxy URL served by `mcprack.service` itself — no
separate proxy service to install or enable.

By default that is **one aggregate URL** for everything the user has
subscribed to (`/proxy/mcp/aggregate/<token>`, or `/proxy/mcp/aggregate`
with a Bearer credential when [Optional MCP OAuth](#optional-mcp-oauth) is
on). Behind it mcprack runs a per-user FastMCP composition that mounts each
subscribed, enabled and permitted server under its own namespace, so the
client sees all their tools, resources and prompts through a single
connection; a backend that does not list within 25 seconds — long enough
for a cold start, which takes 15–20 s for a typical stdio server
(`MCPRACK_COMPOSITION_BACKEND_TIMEOUT` in `/etc/mcprack/env`; a server with its
own [request timeout](#request-timeouts) gets that plus 5 s) — is left out of
that response instead of holding up the others. Failures are logged by name:

- the relay logs every failed backend request in mcprack's error log —
  `MCP relay to '<server>' failed for user <id> (<method>): HTTP 502` or
  `no answer within 10s: …` (INFO for 400/404, the usual "unknown session"
  a client recovers from; never the URL or headers, which carry tokens);
- the composition logs `aggregate backend <prefix>: <operation> failed:
  <reason>` and, per `tools/list`, `N of M MCP servers did not answer: …` in
  that user's log, `user-proxies/compositions/u<user>-composition.log` in the
  proxy state directory (`/run/mcprack/` under the packaged systemd unit, else
  `/var/lib/mcprack/`);
- when **every** backend fails, `tools/list` answers a JSON-RPC error
  ("None of the N MCP servers of this aggregate answered: …") instead of an
  empty list, and a `tools/call` whose server failed returns
  `MCP server '<prefix>' failed: <reason>`. A tool's own error is passed on
  unchanged.

A change of subscriptions shows up on the same URL the next time the client
connects — nothing to download again. The composition lists its backends
live on every request (no cache), so it sends no
`notifications/tools/list_changed`; a client sees a backend that came back
the next time it lists tools.

The composition is restarted when the subscriptions change and after 15 idle
minutes. It runs stateless (no `Mcp-Session-Id`), so a client connected
before the restart - for instance an agent that has just subscribed a server
through `mcprack-management` - keeps working without reconnecting instead of
getting `Session not found`.

### Tool names in the aggregate

Every server's tools are named `<tool_prefix>__<tool>`, e.g.
`cnb_cache__get_rate` or `management__mcprack_list_subscriptions` (resources
and prompts likewise). `tool_prefix` is assigned once, when the server is
registered, from its name without `mcp-server-` / `mcprack-` and similar
noise (`mcp-server-cnb-cache` → `cnb_cache`; a clash gets `_2`, `_3`), and is
**kept** when the server is renamed - unlike the database id, so deleting and
re-registering a server, or moving to another mcprack, does not rename the
tools clients have stored in permissions or workflows. Existing servers got
theirs from their name during the upgrade (`add_server_tool_prefix`).

- It is shown as `tool_prefix` in `GET /api/v1/admin/servers/<id>` and can be
  changed with `PUT` (`^[a-z][a-z0-9_]{0,23}$`, no `__`, not ending in `_`,
  unique; `409` on a clash; `mcprack` is reserved). Changing it renames every tool of that server for
  all clients - the answer carries a warning and the change is audited.
- A tool name longer than 64 characters or with characters clients refuse
  (`^[a-zA-Z0-9_-]{1,64}$`) is listed shortened, with 6 hex characters of its
  hash (stable), and still callable under that name.
- **Transition**: before vitex#218 the names were `<name>_<id>_<tool>`
  (`mcp_server_cnb_cache_2_get_rate`). `tools/list` shows only the new names;
  `tools/call` still accepts the old ones (logged at INFO as `legacy tool name
  … used`) while `AGGREGATE_LEGACY_TOOL_NAMES=true` (default). Turn it off in
  `/etc/mcprack/env` once the clients have moved.
- The per-server URLs (`?mode=servers`) and the web chat are unaffected.

### Stable tools of the aggregate

A group keeps its URL while its servers change, but some clients remember the
`tools/list` they got first, and the aggregate cannot tell them to ask again
(it has no notification stream). So next to the servers' tools every aggregate
offers three that never change:

| Tool | Annotations | What it does |
|---|---|---|
| `mcprack__find_tools` | read-only | Searches the tools the aggregate has now, by name and description (`query`, `server` = tool prefix, `limit`: default 10, at most 50). Returns name, description, `inputSchema` and annotations, how many matches were `omitted` and which servers were `unavailable`. When it finds something, `how_to_call` says to run it with one of the two tools below. |
| `mcprack__call_read_tool` | read-only | Calls a tool (`name`, `arguments`) only if its server marks it `readOnlyHint: true` - a tool without the annotation counts as writing. |
| `mcprack__call_tool` | destructive | Calls any tool of the aggregate. |

There are two call tools because clients grant permissions per tool name:
allowing reads for good must not allow changes. The annotations come from the
MCP servers themselves, so they guide permission prompts but are **not a
security boundary** - every call still goes through the server's own relay
(ACL, subscription, credentials, time limit, audit), exactly as a direct call,
and its result (images, `structuredContent`, `isError`) is passed on unchanged.
A client that allows `mcprack__call_tool` allows every tool of the aggregate,
whatever it decided for the single tools.

After the upgrade, refresh an already connected connector **once**, so that it
learns about these three tools. `AGGREGATE_STABLE_TOOLS=false` in
`/etc/mcprack/env` switches them off. The `mcprack` tool prefix is reserved for
them: a server that already had it gets another one (`mcprack_2`) when its
aggregate is next used, which renames its tools for all clients (logged as a
warning).

### Aggregate presets (several aggregate URLs per user)

The aggregate exposes **every** server a user has subscribed to. A capable
agent copes with hundreds of tools; a small local model, or an unattended
agent with one job (e.g. a daily briefing), works better with a few servers.
A **preset** - the same named server set the web chat offers - is therefore
also an aggregate endpoint of its own:

```
/proxy/mcp/aggregate/p/<preset_id>          # Authorization: Bearer (OAuth token or ApiToken proxy:access)
/proxy/mcp/aggregate/<token>/p/<preset_id>  # signed path token, as the full aggregate
```

- It serves the preset's servers that the user **has subscribed to** and may
  use (ACL, enabled). A member that is not subscribed is inactive and left
  out. A group never changes the subscription. No usable server in it → `403`.
- A preset someone else owns is usable when it is shared with the user
  (`users`) or with everybody (`all`); otherwise `404`.
- Tool names are the same `<tool_prefix>__<tool>` as in the full aggregate,
  so allowlists work with either URL.
- Each preset in use gets its own composition process (state files
  `u<user>p<preset>-composition.*`), stopped when idle like the full one and
  together with it when the user's tokens are revoked.
- The chat's preset list (`GET /chat/api/presets`) carries each preset's
  `aggregate_url`. Administrators manage presets of any user with
  `mcprack user preset list|set|delete`:

- On **/servers** a group is loaded into the table of checkboxes, edited and
  saved (the subscription is put back untouched); an administrator can make
  a group predefined for everybody (`scope=all`). The web chat starts with
  one group and, when it is switched, compacts the conversation so the new
  group's tools load into an empty context. `/view/cline?preset=<id|name>`
  (and `GET /api/v1/me/config/cline?preset=`) gives one `mcprack-<group>` entry per group with only the
  chosen one switched on, plus the prices for Cline's `models.json`.
  `mcprack-sync-cline` keeps only the groups you chose and confirmed; an
  unknown `?preset=` is answered with 404.
- **/groups** manages groups and their members. **My groups** come first,
  **Predefined and shared** ones below; every card lists its servers by icon
  and name with their count (servers the user may not use are only counted).
  A group the user may edit has **×** on each server and **Add server**;
  every card offers **Chat** (when available), **Copy URL** and **Edit**
  (`/groups?group=<id>`). Subscribed servers without a group are listed in
  **Not in any group** beside the groups (at the bottom on a narrow window).
  Servers can also be dragged with the mouse: from one group to another (move;
  Ctrl copies, and a read-only group is always copied from), from **Not in any
  group** into a group and back, and onto **New group**, which asks for the
  name. Emptying a group offers to delete it.

```bash
mcprack user preset set vitex "Ranni prehled" --server mcp-server-redmine --server mcp-server-zabbix
mcprack user preset list vitex   # id, name, scope, servers, aggregate URL
```

### Gunicorn workers and the aggregate

The aggregate **needs threaded workers** (`--worker-class gthread`, as in the
packaged unit: 4 workers × `GUNICORN_THREADS`, default 8). The composition
reaches every backend through mcprack's own relay (`PUBLIC_BASE_URL`), so one
client request to `/proxy/mcp/aggregate` occupies a worker thread *and* needs
further threads for every backend at once — a client typically asks for
tools, prompts and resources together, i.e. about 1 + 3 × (number of servers)
threads per user at the same moment.

With `sync` workers (one request per worker) those inner requests queue
behind the outer one until `MCPRACK_COMPOSITION_BACKEND_TIMEOUT` runs out.
Symptoms: `tools/list` takes exactly that long (25 s) and some servers are
missing, `tools/call` fails with `Client failed to connect: Failed to
initialize server session`, the composition log shows `Request 'prompts/list'
timed out`. mcprack logs `the aggregate endpoint needs a threaded WSGI server`
(ERROR, once per worker) when it is served that way. This happened on a
production host whose drop-in had replaced `ExecStart` with `--worker-class
sync` (vitex#218).

- **Do not override `ExecStart`** in `/etc/systemd/system/mcprack.service.d/`.
  Change the packaged command line through its variables instead:

  ```ini
  # /etc/systemd/system/mcprack.service.d/override.conf
  [Service]
  Environment=GUNICORN_THREADS=16
  Environment="GUNICORN_CMD_ARGS=--max-requests 500 --max-requests-jitter 50"
  MemoryMax=6G
  ```

  then `systemctl daemon-reload && systemctl restart mcprack`.
- Check: `ps -o args -C gunicorn` shows `--worker-class gthread --threads N`.
- **Admin → System → Source LLM Diagnostics** warns when the running gunicorn
  has fewer threads than: the `max_parallel` of all enabled LLM backends
  + 1 + 3 × the most servers any user has selected + 4 for the web UI, and
  says which `GUNICORN_THREADS` to set. It is a minimum for one aggregate user
  at a time.
- Size: total threads (workers × `GUNICORN_THREADS`) ≥ concurrent aggregate
  users × (1 + 3 × their servers), plus the web UI.

A relayed event stream holds its thread until it ends. mcprack therefore
refuses `subscriptions/listen` (the notification stream of MCP 2026-07-28;
clients do not learn of a changed tool list until they ask again) and closes a
stream that carries nothing but keep-alive comments for
`MCP_PROXY_STREAM_SILENCE_TIMEOUT` seconds (default 300). A tool call that runs
longer without sending progress needs a higher request timeout on its server,
which also extends this limit.

One URL per server is still available (`/proxy/mcp/<token>/<server_id>`, or
`/proxy/mcp/<server_id>` with a Bearer credential): add `?mode=servers` to
`/download/<client>`, `/view/<client>` or `GET /api/v1/me/config/<client>`,
or pass `--per-server` to `mcprack user config show|download`. The same
per-server URL is shown on each subscribed server's card.

The first time a user's client reaches a stdio server, mcprack spawns a
dedicated proxy subprocess (`python3 -m mcprack.stdio_proxy`) for that (user, server) pair on demand,
resolving that user's credentials at that exact moment. Each user gets their
own isolated instance, even for a server several users have selected at once;
idle instances are cleaned up automatically after 15 minutes. This needs
`python3-fastmcp` installed (`apt install python3-fastmcp`) — see Admin →
Proxy instances for a live list of what's running.
Clients of both MCP eras may use one instance at once: each era gets its own
server subprocess, and one not used lately is closed after a minute.

Each instance listens on a loopback port derived from the (user, server)
pair. If that port is already taken — a stale instance, or an unrelated
local service — the spawn walks up to the next nine ports and records the
one it actually bound, which is what Admin → Proxy instances shows.

Two env vars in `/etc/mcprack/env` tune the cold-spawn path, if the defaults
don't fit your hardware:

- `MCP_PROXY_HANDSHAKE_TIMEOUT` (default `15` seconds) — how long to wait for
  a freshly spawned `fastmcp` process to bind its port and answer a real MCP
  `initialize` request before giving up and reporting it as broken. Cold
  starts (fresh Python interpreter, heavy imports) commonly take several
  seconds; if your proxy instances routinely fail with "failed its startup
  handshake" even though the registered command is fine, raise this.
- `MCP_PROXY_LOCK_WAIT_TIMEOUT` (default `22` seconds) — how long a second
  concurrent request for the same (user, server) pair waits for the first
  one's spawn to finish before giving up, instead of racing it. Should stay
  comfortably above `MCP_PROXY_HANDSHAKE_TIMEOUT` plus spawn overhead, and
  under gunicorn's own 30s worker timeout (`--timeout 30` in
  `debian/mcprack.service`).

#### Request timeouts

A request on a server's own URL uses `MCP_PROXY_REQUEST_TIMEOUT` (default `10` seconds).
Administrators can override that deployment default for an individual server
under **Admin → Servers → edit → Request timeout (seconds)**. The value applies
to direct, aggregate, stdio and network-backed relays; leave it empty to inherit
the global setting. Web chat also uses the same effective value for tool calls.

Users of a slow server (image generation on a weak GPU, long reports) can set
their own **Your request timeout (seconds)** on the server's page. It wins over
the administrator's and the deployment value for that user only, is capped by
`MCP_PROXY_USER_REQUEST_TIMEOUT_MAX` (default `900` seconds) and can be reset
to the inherited value. Keep the reverse proxy's timeout (Apache
`ProxyTimeout`, nginx `proxy_read_timeout`) at least as high as the longest
timeout you allow, otherwise the proxy ends the request first.

The same personal value is available as `GET`/`PUT`/`DELETE
/api/v1/me/servers/<id>/request-timeout` (scope `selections:manage`) and as the
management MCP tools `mcprack_get_request_timeout`,
`mcprack_set_request_timeout` and `mcprack_reset_request_timeout`. Administrators
set a server's value also with `request_timeout` of
`mcprack_admin_create_server` / `mcprack_admin_update_server`.

Behind the aggregate every outer wait is longer than the one inside it
(seconds; T = the server's or the user's own value, B =
`MCPRACK_COMPOSITION_BACKEND_TIMEOUT`, default 25):

| Value | Server relay | Aggregate, per server | Relay in front of the aggregate |
| --- | --- | --- | --- |
| none | B − 5 = 20 (or the deployment default if larger) | B = 25 (at least relay + 5) | 30 |
| T | T | T + 5 | T + 5 + B |

Listing tools, prompts and resources does not wait for a user's longer value:
it is bounded by the server's value (+5) or B, and by the user's value when that
is shorter, so one hung server does not delay the whole list.

A request that timed out is **never sent again**: the server may still be
working on it, and a repeated `tools/call` could, say, publish a post twice.
The relay repeats a request once only when it could not connect at all, or when
the connection dropped and the method has no side effects (`initialize`, `ping`,
`*/list`).

The relay's value limits silence on the connection, not the total duration. A
stdio server that streams its answer sends a keep-alive about every 15 seconds,
so a value above that does not cut its call off on the server's own URL; there
`MCP_PROXY_STREAM_SILENCE_TIMEOUT` ends a stream that carries nothing else.
Through the aggregate the per-server wait of the table bounds the whole call.

The aggregate reaches each of its backends through that server's own relay
URL on `PUBLIC_BASE_URL` (the request's own address when it is unset), so
the mcprack host has to be able to connect to its own public address. It
does so with fastmcp's streamable-HTTP client, which with `python3-mcp` 2.3
needs `httpx2` 2.10.0 or newer (the Debian package declares
`Breaks: python3-httpx2 (<< 2.10.0)`); with an older one the only symptom
is `SSE stream ended without a response` and no backend can be reached.

The path-token URLs (`/proxy/mcp/aggregate/<token>` and
`/proxy/mcp/<token>/<server_id>`) embed a signed token.
`PROXY_TOKEN_MAX_AGE_SECONDS` in `/etc/mcprack/env` controls how long it
stays valid before the proxy starts rejecting it with `403`:

- Empty/unset (default) — the token never expires on its own; only revoking
  that user's tokens (Admin → Users → edit → *Revoke all tokens*, or
  `mcprack user revoke-tokens USERNAME`) or rotating `SECRET_KEY`
  invalidates it. This is what most deployments want: a config URL handed
  to a client (e.g. wired into `claude_desktop_config.json`) should keep
  working indefinitely.
- A positive integer (e.g. `86400` for 24h) — re-enables time-limited
  tokens, for an internet-facing instance where a leaked config URL should
  stop working on its own after a while.

### Optional MCP OAuth

Set `OAUTH_ENABLED=true` in `/etc/mcprack/env`, set `PUBLIC_BASE_URL` to the
externally-reachable origin, run migrations if needed, and restart:

```bash
# /etc/mcprack/env
OAUTH_ENABLED=true
PUBLIC_BASE_URL=https://mcprack.example.com
# OAUTH_ACCESS_TOKEN_EXPIRES=3600          # seconds (default 1h)
# OAUTH_REFRESH_TOKEN_EXPIRES=2592000      # seconds (default 30d; stored for refresh)
# OAUTH_ALLOW_INSECURE_TRANSPORT=true      # lab HTTP only — never on the public internet

sudo systemctl restart mcprack
```

That turns on a built-in OAuth 2.1 Authorization Server so MCP clients can
skip the path token:

| Endpoint | Role |
|---|---|
| `GET /.well-known/oauth-protected-resource` | RFC9728 Protected Resource Metadata |
| `GET /.well-known/oauth-protected-resource/proxy/mcp/<id>` | Per-server resource metadata |
| `GET /.well-known/oauth-protected-resource/proxy/mcp/aggregate` | Aggregate resource metadata |
| `GET /.well-known/oauth-protected-resource/mcp/management` | Management endpoint resource metadata |
| `GET /.well-known/oauth-authorization-server` | RFC8414 AS metadata |
| `POST /oauth/register` | RFC7591 Dynamic Client Registration (open) |
| `GET/POST /oauth/authorize` | Authorization-code + PKCE (S256); user logs in and consents |
| `POST /oauth/token` | Access + refresh tokens (`scope=mcp` for the proxy; `mcprack:*` scopes for the management endpoint) |
| `POST /oauth/revoke` | Token revocation |
| `GET/POST/DELETE /proxy/mcp/<server_id>` | Tokenless individual MCP relay (Bearer required) |
| `GET/POST/DELETE /proxy/mcp/aggregate` | Tokenless aggregate MCP endpoint (Bearer required) |
| `POST/DELETE /mcp/management` | [Management MCP server](#mcprack-management-mcp-server), direct endpoint (Bearer required) |

Flow:

1. Config downloads emit `/proxy/mcp/aggregate` (no signed segment).
2. An unauthenticated call gets `401` with
   `WWW-Authenticate: Bearer … resource_metadata="…/.well-known/oauth-protected-resource/…"`.
3. The client discovers the AS, optionally registers via `/oauth/register`,
   and completes the authorization-code + PKCE flow at `/oauth/authorize`.
4. Subsequent MCP requests send `Authorization: Bearer <access_token>`.

If a hosted connector (claude.ai) reports that it "couldn't register", the
server most likely no longer knows the client ID the connector cached (owner
deleted, database reset, client cleaned up). Remove the connector and add it
again. Refused token requests are audited as `oauth_token_issued`/`error`
with the OAuth error code, and clients removed by the cleanup as
`oauth_client_removed`.

Personal API tokens with the `proxy:access` scope (or unrestricted tokens)
also work as Bearer credentials on the tokenless URL — useful for scripts
that already hold an `mcpk_…` token. Path-token URLs keep working either
way, so existing configs do not break when you flip the flag.

Requires HTTPS in production (authlib enforces it). `PUBLIC_BASE_URL` must
match what clients see, or discovery metadata advertises the wrong issuer.

A request to a running proxy instance waits as long as
[Request timeouts](#request-timeouts) says, so one slow backend cannot hold a
gunicorn thread forever. The error then reads `Upstream MCP server did not
respond within <n>s`.

See `debian/README.Debian` for more detail.

### Client configuration page

`/client-config` shows one application at a time: find it by typing (or click
its logo), then either set it up **automatically** with its `mcprack-sync-*`
tool or **manually** (copy or download the file, with the path for your OS).
Each application links to its project homepage. `?app=<client>` is a deep link
and the last one picked is remembered in a cookie. `/view/<client>` still works.

**Windows.** The page has a Linux / macOS and a Windows view, chosen from the
`User-Agent` or by `?os=windows|linux`. Windows commands install `uv` with
winget and the `mcprack-sync-*` tools from PyPI; the manual commands and the
LLM gateway setup are written for PowerShell. The mcprack server itself stays
Linux only.

Logos belong to their owners and only identify the client
(`mcprack/static/client-logos/`); add one there with every new client in
`mcprack/client_apps.py`.

### Cline CLI (recommended agent)

mcprack recommends [Cline CLI](https://github.com/cline/cline) (Debian package
`cline-client`, command `cline`) together with a self-hosted LLM as the agent
for its users. The catalog page lists it first, marked *Recommended*
(`RECOMMENDED_AGENT`, default `cline`; set another client name to change it).

The web page `/view/cline` shows a ready-to-copy `mcprack-sync-cline` example
(`apt install`, `configure --url <this instance>`, `sync --set-default`, timer)
above the JSON and the manual `cline mcp add` commands.

Server side, advertise the LLM in `/etc/mcprack/env`:

```sh
RECOMMENDED_LLM_BASE_URL=http://10.11.182.105:8080/v1   # OpenAI-compatible (llama.cpp)
RECOMMENDED_LLM_MODEL=/var/lib/llm/Qwen3.5-9B-Q6_K.gguf
RECOMMENDED_LLM_CONTEXT_WINDOW=131072                   # the server's real -c; strongly advised
#RECOMMENDED_LLM_MAX_INPUT_TOKENS=65536                 # default: half the window
#RECOMMENDED_LLM_MAX_OUTPUT_TOKENS=16384                # default: min(16384, window / 8)
#RECOMMENDED_LLM_PROVIDER=openai-compatible             # default
#RECOMMENDED_LLM_API_KEY=none                           # handed to every user!
#RECOMMENDED_LLM_REASONING_EFFORTS=low,medium,high      # web chat: effort picker
#RECOMMENDED_LLM_THINKING_TOGGLE=true                   # web chat: "Off" (enable_thinking=false)
#RECOMMENDED_LLM_SUPPORTS_VISION=true                   # web chat: send attached images
```

**Context budget.** Set `RECOMMENDED_LLM_CONTEXT_WINDOW` to exactly what the
LLM server was started with (llama.cpp `-c`), not a smaller "safe" value -
mcprack derives the margins itself and advertises them as `max_input_tokens`
and `max_output_tokens`:

- Clients estimate tokens from characters (Cline about 4 per token), while
  the Qwen tokenizer measures 2.1 (JSON) to 3.9 (Python) characters per token,
  so their estimate can be half the real size. Cline compacts the conversation
  at 90 % of `maxInputTokens`; `mcprack-sync-cline` writes `contextWindow`,
  `maxInputTokens` (half the window) and `maxTokens` into
  `~/.cline/data/settings/models.json`, so the compaction runs before the
  server refuses a request. With only `contextWindow` = the server limit, Cline
  compacted only after `request (N tokens) exceeds the available context size`.
- The web chat cuts each request to `(window - max_output_tokens) × 0.9`
  estimated at 2.5 characters per token: it leaves out the oldest turns
  (a turn starts with a user message, so a tool call keeps its result), then
  shortens the oldest tool results, and says so in a note. It sends
  `max_tokens = max_output_tokens`. If the server still reports an overflow,
  the request is retried once with the budget scaled by the token count the
  server reported; a second overflow answers `413` ("start a new chat").

`GET /api/v1/me/agent` (scope `config:read`; management MCP tool
`mcprack_get_recommended_agent`) returns
`{"recommended_client": "cline", "config_path": "/api/v1/me/config/cline", "llm": {...}, "relay": {...}}`
(`llm` is `null` without `RECOMMENDED_LLM_BASE_URL` + `_MODEL`).
`relay` is `{"auth": "bearer" | "url", "token_ok": true | false | null}`:
with `bearer` (OAuth enabled) the relay URLs carry no credential and a token
sent as `Authorization` header needs `proxy:access`; `token_ok` says whether
the calling token has it.

The **`cline`** client format (`/download/cline`, `/view/cline`,
`GET /api/v1/me/config/cline`) is Cline's
`~/.cline/data/settings/cline_mcp_settings.json`:

```json
{ "mcpServers": { "mcprack": {
    "type": "streamableHttp",
    "url": "https://mcprack.example.com/proxy/mcp/aggregate/<token>",
    "disabled": false } } }
```

Cline (3.0.x) does **not** expand `${VAR}` in a server's `url` or `headers`,
so — unlike `claude-code` — the entry carries the self-contained path-token
URL: keep the file private. With OAuth on the URL is tokenless;
`mcprack-sync-cline` then adds `Authorization: Bearer <your token>` itself
(the token needs `proxy:access`).

User side, one step:

```sh
sudo apt install cline-client mcprack-sync-cline
mcprack-sync-cline configure --url https://mcprack.example.com   # asks for the API token
mcprack-sync-cline sync --set-default    # MCP servers + the advertised LLM as Cline's default
cline "what MCP tools do you have?"
```

Without the sync tool, the *Manual* way on the Client configuration page shows the equivalent commands
(`cline mcp add mcprack <url> --transport streamableHttp --yes` and
`cline auth -p openai-compatible -b <base_url> -m <model> -k none`).
`mcprack user config verify USERNAME cline` checks the generated URL.

### Web chat

As soon as an LLM is advertised (`RECOMMENDED_LLM_BASE_URL` + `_MODEL`),
every user gets **Chat** in the navigation (`/chat`): a simple browser
counterpart of Cline. The assistant's tools are the MCP servers the user
selected — reached through the user's chat-only per-server relays, so selection, ACL
and credentials apply exactly as for any MCP client. The chat does not execute
skill files or expose arbitrary files from the mcprack host; it reads selected
skills as guidance. Give the assistant other files through a filesystem MCP
server or an explicit chat attachment.

When Agent Skills are installed under `SKILLS_DIR` (default
`/usr/share/agent-skills`), users can select up to five in the chat's **Skills**
menu. Only selected `SKILL.md` instructions are added to the model context;
skills are not executed on the mcprack host. See [Web chat](doc/WEB-CHAT.md)
for the directory layout and configuration.

While the LLM is answering, the pixel inchworm (a looper caterpillar) crawls
across the chat. It is also the mcprack logo (`mcprack/static/mcprack-app-icon.svg`,
the favicon, the AppStream icon and `social-preview.png`).

- Every tool call is shown with its arguments and runs only after the user
  clicks **Run** (or **Deny**). Tools annotated `readOnlyHint` can be approved
  automatically with *Auto-approve read-only tools*. **Always run** executes
  the call and permanently approves that specific tool on that server for
  the signed-in user, with any arguments, including in new chats and on other
  devices. This does not bypass server access, selection or credential checks.
  An approval is bound to a fingerprint of the tool (name, input schema,
  annotations, description) and of how its server is reached (transport,
  command, args, URL, tool prefix): when any of it changes, the chat asks
  again. Approvals also lapse after `CHAT_TOOL_APPROVAL_DAYS` (default 90,
  `0` = never) and are deleted when the user loses access to the server.
  Tools annotated `destructiveHint: true` get no **Always run** button and the
  server refuses it. *Always-run tools* on the chat page lists the approvals
  with **Revoke** / **Revoke all** (`GET /chat/api/approvals`,
  `POST /chat/api/approvals/revoke`); granting and revoking is audited
  (`chat_tool_approval`). Persistent approvals cannot be saved in demo mode. The strip directly above
  the composer shows the user's available servers with links to their cards:
  unselected servers are grey, subscribed servers with missing configuration
  are orange, and subscribed servers that cannot answer are red. The same
  small server icon is shown next to its tool calls in the conversation.
  Valid JSON in tool arguments, tool results, and fenced `json` replies is
  syntax-highlighted; other output remains plain text.
- Message times are displayed in the browser. **Download Markdown**,
  **Download HTML** and **Download JSON** export the current tab's
  conversation without uploading it to mcprack. The HTML export is one
  self-contained file that works offline: a snapshot of the conversation as
  shown, with images embedded as `data:` URIs, styles and script inline
  (`static/chat-export.css`, `static/chat-export-viewer.js`; a strict
  Content-Security-Policy forbids any network access) and JSON in tool
  arguments/results and `json` replies as a collapsible tree (raw text and
  expand/collapse-all available). Other chat files are listed by name only. While the model is answering, a small pixel caterpillar of
  the Larentiinae subfamily (a geometrid looper) walks across the chat: legs
  only at the front and rear, so it pulls its back end up into a loop and
  then stretches its front forward. It rests stiffly like a twig and
  celebrates when the response arrives.
- The conversation is kept on the server, not in the browser, and is saved
  after every step (your message, each assistant reply, each tool result), so
  a closed tab or a crash loses at most the reply that was still in flight.
  Signing in again - in the same browser or on another device - resumes the
  last chat where it stopped. A tab that was left behind cannot overwrite a
  newer version of the same chat: its save is refused and it reloads the
  server's version. Saved chats sit in a sidebar next to the conversation
  (a drawer on narrow screens), the way ChatGPT and Claude Desktop list them:
  searchable, grouped by date (Today, Yesterday, Previous 7 days, Previous 30
  days, Older), with pinned chats on top. Each entry has its own menu to
  rename it, pin or unpin it, export it as Markdown or JSON, or delete it; a
  Select mode ticks several chats for bulk deletion, and the retention
  setting applies to all of them. Opening a chat restores its server group
  (or the exact servers if the group was changed or deleted since) and the
  servers that were left out of it. **Keep** (the floppy-disk button) asks
  for a name and lists the chat under **Chat** in the Workspace menu;
  clicking that name reopens the same session. The server separately stores
  persistent tool approvals and the audit entry (`tool_call`,
  `chat: <tool>`) for each executed tool. The system
  prompt is set by the server and the LLM key never reaches the browser.
  If a model requests an identical tool call after that call already returned
  in the current turn, mcprack retries the answer once with that tool omitted
  and the previous result available. This prevents a model from looping over
  a large Zabbix/API response instead of summarizing it.
- The heading shows how many tools the model receives, how many servers
  contribute them, and how many servers are selected. The chat warns when
  tools are omitted by the tool or pagination limit.
- The context meter estimates the next request, including the system prompt,
  tool definitions, conversation and draft, against the input budget. Above
  100% the chat may trim old turns or tool results; if it still cannot fit
  the request, it fails. The segmented meter is inspired by QVUMeter and
  shows an unknown limit when `RECOMMENDED_LLM_CONTEXT_WINDOW` is not configured.
- **Chat files and history:** attachments and MCP-generated files are held
  privately by MCprack, so an intranet-only backend never has to be reachable
  by the browser. A file you attach is sent with that message: text files
  (SVG included) go into the prompt, raster images to a vision model
  (`supports_vision`), other binary files stay available by `artifact_id`.
  Downloads are served inline only for types a browser renders safely (PNG,
  JPEG, GIF, WebP, BMP, common audio types, plain text, PDF); SVG, HTML and the rest are
  attachments, never script running in MCprack's origin. Tools receive an `artifact_id`
  resolved on the server (a path for stdio servers, a short-lived signed URL
  for network servers; `artifact:<id>` is accepted too), and standard MCP
  `image` outputs are displayed inline and `audio` outputs get a player. The model can list, read and save chat
  files with the `mcprack_files_*` tools, and pull a server's MCP resources
  into the chat with `mcprack_resources_*`. Chats keep their files; users may
  delete one chat, several or all chats, or just a chat's files to free space.
  Administrators can purge a user's chats from Admin → Chat storage, the user
  editor or the REST API. The quota meter sits beside the context meter.
- **Permission:** Admin → Users → *May use the chat* (API: `chat_allowed` on
  `/api/v1/admin/users/<id>`). Allowed by default, so the chat is ready for
  everybody as soon as a working LLM is configured; untick it to take it away
  from a user.
- **Markdown:** the assistant's replies are rendered from Markdown on the
  server (`markdown-it-py`, CommonMark + tables): HTML the model writes is
  escaped, only `http(s)`/`mailto` links are kept and images are shown as
  links (an image would load without a click and could leak data). The text
  sent back to the LLM stays Markdown; tool results and your own messages are
  shown as plain text. Replies restored from the tab are rendered again via
  `POST /chat/api/render`.

| Env | Default | Role |
|---|---|---|
| `CHAT_ENABLED` | `true` | `false` hides the chat for everybody |
| `CHAT_SYSTEM_PROMPT` | built in | System prompt sent with every request |
| `SKILLS_DIR` | `/usr/share/agent-skills` | Root directory containing Agent Skills under `skills/<name>/SKILL.md` |
| `CHAT_LLM_TIMEOUT` / `MCP_PROXY_REQUEST_TIMEOUT` | `100` / `10` s | LLM wait; default MCP request timeout (servers may override it) |
| `MCP_PROXY_USER_REQUEST_TIMEOUT_MAX` | `900` s | Upper bound for the request timeout a user sets (page, API, MCP) |
| `CHAT_MAX_TOOLS` | `128` | Maximum tools sent to the model (does not stop an approved call to a tool in the chat scope); set a positive value supported by the LLM provider |
| `CHAT_TOOLS_LIST_TIMEOUT` | `30` s | Wait for one server's tool list (a cold stdio proxy needs 10-15 s to start) |
| `CHAT_TOOLS_LIST_CONCURRENCY` | `3` | Servers whose tools the chat lists at the same time; more cold starts at once miss their startup handshake |
| `CHAT_TOOLS_CONTEXT_SHARE` | `0.5` | Share of the input budget tool definitions may take before the model picks servers per message |
| `CHAT_PRICE_INPUT_PER_MTOK` / `CHAT_PRICE_OUTPUT_PER_MTOK` | `0` / `0` | LLM price per million input / output tokens; with a price the chat shows the cost of a conversation |
| `CHAT_CREDIT_UNIT` | `credits` | Unit the cost is shown in (e.g. `USD`, `Kč`, `credits`) |
| `CHAT_RATE_LIMIT` / `CHAT_TOOL_RATE_LIMIT` | `60` / `120 per minute` | Per-client rate limits |
| `CHAT_RENDER_RATE_LIMIT` | `60 per minute` | Re-rendering stored replies |
| `CHAT_ARTIFACT_DIR` | `/var/lib/mcprack/chat-artifacts` | Private filesystem root for chat files |
| `CHAT_ARTIFACT_MAX_BYTES` | `16777216` | Maximum size of one artifact |
| `CHAT_ARTIFACT_DEFAULT_QUOTA_BYTES` | `268435456` | Default total quota per user |
| `CHAT_ARTIFACT_TTL_SECONDS` | `86400` | Expiry for files in chats that were not saved |
| `CHAT_ARTIFACT_INLINE_MAX_BYTES` | `65536` | Text of one file the chat puts into the prompt |
| `CHAT_ARTIFACT_INLINE_IMAGE_MAX_BYTES` | `8388608` | Largest image sent to a vision model |
| `CHAT_ARTIFACT_BACKEND_BASE_URL` | `PUBLIC_BASE_URL` | Base URL MCP backends fetch chat files from |
| `CHAT_ARTIFACT_BACKEND_TOKEN_TTL` | `300` | Lifetime of a signed file URL handed to a backend |

Saved chats and their files can be freed from the command line with
`mcprack chat-cleanup`: it applies every user's retention setting and then
removes expired files (`--dry-run` only reports what would go). Admin →
*Chat storage* does the same per user and shows the storage each account uses.

Long conversations are cut to the LLM's context window per request (the tab
keeps the whole history) - see *Context budget* under
[Cline CLI](#cline-cli-recommended-agent).

When the subscribed servers' tool definitions do not fit their share of a
small context window (a 32k local model cannot take a dozen servers), the
chat first shortens the tool descriptions and then sends one short routing
request: the model sees only server names and tool names and answers which
servers the message needs; only their tools are sent for that turn. Clients
with large windows (Claude, Copilot) are not affected.

In the chat, `/compact` (or the *Compact* button) replaces the conversation
with a summary written by the LLM, `/clear` starts a new chat and `/help`
lists the commands; both ways out are offered under a "does not fit" error.
Under the message box the chat shows the tokens the conversation used (as the
LLM reported them) and, when a price is configured, their cost. The icons of
the subscribed servers appear at once in grey and turn green, orange or red
once their tool list was checked. A click on an icon leaves that server out of the chat
in this browser tab (and a second click brings it back) to free room in a
small context window; the icon's tooltip says roughly how many tokens its
tools take. Ctrl+click opens the server's page. When the chat runs through
the LLM gateway, the cost uses the price list of the user's model (USD).

Thinking models (Qwen3.x on llama.cpp) sometimes leave the answer in
`reasoning_content` when tools are offered; the chat shows it as the answer,
and otherwise shows the reasoning collapsed next to it.

**Model and reasoning.** When the user may use more than one model (the LLM
gateway with several granted `llm_models`), the chat header shows a model
picker; the choice is kept in the browser and sent with every request
(`model`, refused with `400` when the model is not available to the user).
The cost then adds up each call at the price of the model that answered it.
A model can also offer reasoning control, shown as a second picker:

- `reasoning_efforts` (e.g. `low,medium,high`) - the choice is sent as
  `reasoning_effort`;
- `thinking_toggle` - adds "Off", sent as
  `chat_template_kwargs: {"enable_thinking": false}` (llama.cpp, vLLM).

"Model default" sends neither. Set them with `mcprack llm model add|set
--reasoning-efforts low,medium,high --thinking-toggle`, the admin API
`/api/v1/admin/llm/models` (`reasoning_efforts` as a list or a comma-separated
string), or, without the gateway, `RECOMMENDED_LLM_REASONING_EFFORTS` and
`RECOMMENDED_LLM_THINKING_TOGGLE=true`. A model that can view images is marked
with `supports_vision` (admin API/`mcprack llm model set --vision`), or
`RECOMMENDED_LLM_SUPPORTS_VISION=true` without the gateway; attached images
are then sent as image parts instead of being only listed.

### Claude Code

Claude Code (the CLI) has its own format, separate from Claude Desktop's
`claude_desktop_config.json`. mcprack generates it as the **`claude-code`**
client (`/download/claude-code`, `/view/claude-code`,
`GET /api/v1/me/config/claude-code`):

```json
{
  "mcpServers": {
    "mcprack": {
      "type": "http",
      "url": "https://mcprack.example.com/proxy/mcp/aggregate",
      "headers": { "Authorization": "Bearer ${MCPRACK_TOKEN}" }
    }
  }
}
```

The file contains **no secret** — the URL is the plain relay route and the
credential is read by Claude Code from the `MCPRACK_TOKEN` environment
variable (`${VAR}` is expanded in `url` and `headers`). That makes it safe to
save as `.mcp.json` in a project and commit (project scope; Claude Code asks
each person to approve a project-scoped server before first use). The name is
deliberately `MCPRACK_TOKEN`: Claude Code reads credential-looking variables
such as `ANTHROPIC_API_KEY`, `NPM_TOKEN` or `HTTPS_PROXY` as empty inside the
`url`/`headers` of a remote server.

1. Create a token: Account → API tokens (or `POST /api/v1/tokens`) with the
   scope **`proxy:access`**. Tokens expire after `API_TOKEN_DEFAULT_EXPIRY_DAYS`
   (90) unless you ask for another lifetime.
2. `export MCPRACK_TOKEN=<token>` (shell profile, direnv, a secret manager —
   not the repository).
3. Either save the download as `.mcp.json`, or use the copyable commands on the
  *Client configuration* page, which adds the aggregate MCP server for all your projects:

  ```sh
  claude mcp add --transport http --scope user mcprack https://mcprack.example.com/proxy/mcp/aggregate --header "Authorization: Bearer $MCPRACK_TOKEN"
  ```

   (`--scope local` is the default of `claude mcp add` and keeps it to the
   current project in `~/.claude.json`; `--scope project` writes `.mcp.json`.)
4. In Claude Code run `/mcp` to see the status. To check the setup *before* a
   user tries it, run on the server

       mcprack user config verify USERNAME claude-code

  It does what the client will do — `initialize`, then `tools/list` — against
  the aggregate endpoint (through the reverse proxy and TLS, the relay, and the
  selected MCP servers behind it), prints the number of tools and negotiated
  protocol version, and exits non-zero if the probe fails. For this format it
  creates a 15-minute token for the check and removes
   it again. `--base-url http://127.0.0.1:8912` probes mcprack itself without the
   reverse proxy in front (to tell which hop is broken). A server that is `failed`
   in Claude Code can also be diagnosed with `mcprack-mcp-probe --bearer` (below).

With [Optional MCP OAuth](#optional-mcp-oauth) enabled the generated file has
**no `headers` at all**: Claude Code starts the OAuth login itself (`/mcp` →
authenticate, or `claude mcp login`); `?auth=token` asks for the token header
anyway. The tokenless routes (`/proxy/mcp/aggregate`, `/proxy/mcp/<id>`)
accept an API token with `proxy:access` even when OAuth is off
(`PROXY_BEARER_ENABLED=false` switches that off). The path-token URL
(`/proxy/mcp/aggregate/<token>`, which the Claude Desktop, Cursor and VS Code
downloads use while OAuth is off) carries a signed secret in the URL — do
not commit those files.

### Diagnosing a proxy URL — `mcprack-mcp-probe`

When a client reports a broken server it usually says only something like
`Transport creation error: Unexpected status code: 502 Bad Gateway`. That
hides the useful part: mcprack sends a JSON-RPC error body along with its
502s, naming the actual reason (a failed startup handshake, credentials that
couldn't be resolved, missing required config) — and MCP clients discard it.

`mcprack-mcp-probe` performs the same handshake a real client does
(`initialize`, session negotiation, `notifications/initialized`) and reports
which step failed and why:

```bash
# does this URL work at all?
mcprack-mcp-probe 'https://mcprack.example.com/proxy/mcp/<token>/7'

# what does the server actually expose?
mcprack-mcp-probe --tools 'https://mcprack.example.com/proxy/mcp/<token>/7'

# exercise a real tool call end to end
mcprack-mcp-probe --call list_dir --args '{"path": "."}' URL

# anything else in the protocol
mcprack-mcp-probe --method resources/list URL
```

Take the URL straight from a downloaded client config (`/view/claude`,
`/view/copilot`). With the default path-token configs the URL already
carries that user's signed token, so the probe exercises exactly what that
user's client would do. That URL is the aggregate one
(`/proxy/mcp/aggregate/<token>`); to test a single server, take its URL from
the server card or from a `?mode=servers` config. For a tokenless URL
(`/proxy/mcp/aggregate`, `/proxy/mcp/<id>` — what a Claude Code `.mcp.json`
and every config uses when OAuth is enabled) pass `--bearer`: the probe then
sends `Authorization: Bearer` with an API token (scope `proxy:access`) read
from the `MCPRACK_TOKEN` environment variable.

The path token (`/proxy/mcp/aggregate/<token>`, `/proxy/mcp/<token>/<id>`)
is redacted from all output, so probe results can be pasted into a bug
report as-is. Exit status is `0` only when every
step succeeded, so it also works as a smoke test from monitoring or CI. It's
stdlib-only, so it runs on any mcprack host with nothing extra installed.
The default per-request timeout is 120s — deliberately well above
`MCP_PROXY_HANDSHAKE_TIMEOUT`, so a slow cold spawn shows up as a real
result instead of as a probe timeout; override it with `--timeout`.

Reading the outcome:

- `initialize: OK` but the tool call returns a JSON-RPC error or
  `isError: true` — mcprack and the spawned backend are both fine; the
  failure is inside that backend server's own logic.
- `FAIL initialize: server returned a JSON-RPC error` — the transport works,
  but mcprack could not start or reach the backend. The same message is in
  Admin → Audit log as a `proxy_start` failure, and the backend's own output
  is at `/var/lib/mcprack/user-proxies/u<user>-s<server>.log`.
- `FAIL initialize: HTTP 403` — the token is no longer accepted (the user's
  tokens were revoked, the account was disabled, `SECRET_KEY` was rotated,
  or `PROXY_TOKEN_MAX_AGE_SECONDS` is set and has passed), or the user no
  longer has that server subscribed or permitted (on the aggregate URL: no
  usable server at all). Download a fresh config, or subscribe to a server
  first.
- `FAIL initialize: HTTP 404` — the server was disabled or deleted, or has
  neither a command nor a URL. (On a tokenless URL: `PROXY_BEARER_ENABLED`
  is off and so is OAuth.)
- `FAIL initialize: could not connect` — nothing answered at that host, so
  the problem is DNS, TLS, or the reverse proxy in front of mcprack, not
  mcprack itself.

### Trying it out — mcp-server-filesystem

To verify a fresh mcprack install actually spawns, proxies, and tears down
stdio MCP servers correctly, register
[mcp-server-filesystem](https://github.com/VitexSoftware/mcp-server-filesystem)
as a test server. It has no external dependencies or credentials to wire
up — just `python3-fastmcp` — and is read-only by default (`FS_READONLY=true`),
so it's safe to point at any directory:

```bash
sudo apt install mcp-server-filesystem   # from repo.vitexsoftware.com
```

Register it with:

- Command: `mcp-server-filesystem`
- Env: `FS_ROOT=/path/to/sandbox` (optional; defaults to the spawned
  process's cwd), `FS_READONLY=false` only if you also want to exercise
  the write/delete/move/copy tools

The `mcprack-mcp-server-filesystem` companion registers it already, with
`FS_ROOT={MCPRACK_CHAT_FILES}` (the user's web chat files) and
`FS_READONLY=false`.

Once registered, download its config from the catalog and confirm your
client can list its tools (`list_dir`, `read_file`, `stat`, `exists`,
`glob_search`, plus the gated mutating ones) through the per-user proxy —
this exercises the same cold-spawn/handshake/proxy path as any other
stdio server, without needing a real backend to configure first.

## Installing new MCP servers (pip / npm / docker)

Admin → Install (`/admin/install`) lets an admin install a new MCP server
straight from PyPI, npm, or a Docker image — no shell access to the host
needed. This is on top of, not instead of, autodetection and manual
registration: once installed, a server behaves exactly like any other
registered `McpServer` row (same catalog, health checks, per-user proxy).

- **Python (pip)**: each server gets its own isolated venv (pipx-style)
  under `/var/lib/mcprack/installs/<name>/venv` — never a shared venv, so
  one server's dependencies can never conflict with another's.
- **npm**: each server gets its own local (non-`-g`) install directory
  under `/var/lib/mcprack/installs/<name>/npm` — same isolation rationale.
- **Docker**: a server is run ephemerally as `docker run --rm -i <image>`
  once per user session — there is no persistent container to manage. The
  only "install" step is `docker pull` plus a sanity check.

For pip and npm you must supply the **exact expected binary/entry-point
name** the package installs (e.g. a package named `foo-mcp-server` might
install a console script called `foo-mcp`) — mcprack verifies this exact
name exists after install and fails loudly, with the full install log
shown, rather than guessing at an alternate name. Guessing wrong here has
been a real, documented problem for this app's autodetection in the past
(see `detection.py`), so the installer deliberately never does it.

Because `pip install`/`npm install`/`docker pull` can each take well over
the 30s gunicorn worker timeout, installs always run as a detached
background process; the Install page polls install status every few
seconds until it reaches `success` or `failed`.

Env vars configured at install time work exactly like a manually
registered server's — non-secret values in mcprack's own database, secret
ones in Vaultwarden (or the encrypted local fallback). For Docker servers
specifically, `docker run` does **not** forward the host process's
environment into the container on its own — mcprack computes `-e <NAME>`
flags for each configured env var automatically, every time the container
starts, so adding/removing an env var later via the credentials form takes
effect on the next session with nothing else to keep in sync.

Uninstalling a pip/npm-installed server stops any running per-user proxy
first, then deletes its venv/npm directory from disk. Docker images
pulled during install are left in place on uninstall (they may be shared
or reused, and Docker has its own garbage collection via
`docker image prune`).

**Docker security note:** running the `docker` CLI from the unprivileged
`mcprack` service account requires that account to be a member of the
host's `docker` group (or otherwise have access to the Docker socket) —
this is well-known to be equivalent to root access, since a `docker` group
member can trivially bind-mount the host filesystem. mcprack never grants
this itself; it only detects whether it's already usable (`docker ps`
succeeds) and shows a clear diagnostic with the exact manual command
otherwise:

```
sudo usermod -aG docker mcprack && systemctl restart mcprack
```

Treat this as a deliberate, opt-in tradeoff for hosts that specifically
want Docker-based MCP servers — not something to enable by default.

`python3-venv`, `npm`, `nodejs`, and `docker.io` are `Suggests`-level
dependencies in `debian/control` (not hard `Depends`), since not every
mcprack deployment needs every installer backend.

## Packaging MCP servers to self-register in mcprack

Separately from the Admin → Install runtime installer above, an MCP server
that ships as its own Debian package can **self-register in mcprack at
`apt install` time**, with no manual admin step: the server's own repo
builds a small companion package (`mcprack-mcp-server-<name>`) whose
`postinst`/`prerm` call `mcprack server create`/`mcprack server delete`.

See [`doc/PACKAGING-MCP-SERVERS.md`](doc/PACKAGING-MCP-SERVERS.md) for the
full convention: package naming, the `postinst`/`prerm` template, the
`mcprack server create` CLI reference, a pybuild pitfall that silently ships
an empty package if missed, and how to rename an existing package into this
convention with a clean `apt upgrade` path.

## MCP server projects

Debian-packaged MCP servers listed in `Suggests:` in `debian/control`.
Those with a `mcprack-mcp-server-<name>` companion self-register into
the catalog on `apt install`.

- [AbraFlexi](https://github.com/VitexSoftware/mcp-server-abraflexi) — AbraFlexi accounting: invoices, contacts, bank, price list (`mcp-server-abraflexi` + companion)
- [Background Music](https://github.com/VitexSoftware/mcp-server-bgmusic) — compose instrumental background music and lay it under videos (`mcp-server-bgmusic` + companion; Python; NumPy synthesis, offline)
- [Blender](https://github.com/Vitexus/mcp-server-blender) — drive Blender scenes and assets (`mcp-server-blender`)
- [Sculta](https://github.com/Vitexus/mcp-server-sculta) — headless 3D modelling and CAD export (`mcp-server-sculta`)
- [Casebook](https://github.com/VitexSoftware/mcp-server-casebook) — shared case memory for agents: observations, hypotheses, actions, outcomes, approved playbooks (`mcp-server-casebook` + companion; Python; SQLite or PostgreSQL; read-only by default via companion)
- [CC Token Saver](https://github.com/Vitexus/mcp-server-cc-token-saver) — offload small tasks to a local LLM to save tokens (`mcp-server-cc-token-saver` + companion)
- [CNB Cache](https://github.com/Spoje-NET/mcp-server-cnb-cache) — Czech National Bank exchange rates, conversions and history from a [cnb-cache](https://github.com/Spoje-NET/CNB-Cache) instance (`mcp-server-cnb-cache` + companion; Python; read-only)
- [Date and Time](https://github.com/VitexSoftware/mcp-server-datetime) — current date and time, working days, public holidays and time-zone conversion for agents (`mcp-server-datetime` + companion; Python; read-only, offline)
- [Datovka (Czech ISDS Data Box)](https://github.com/VitexSoftware/mcp-server-datovka) — read and send Czech ISDS data box messages (+ companion)
- [Email](https://github.com/Vitexus/mcp-server-email) — read, search and send email over IMAP/SMTP (`mcp-server-email` + companion)
- [Filesystem](https://github.com/VitexSoftware/mcp-server-filesystem) — sandboxed local file access (+ companion)
- [Google Workspace](https://github.com/VitexSoftware/mcp-server-googleoffice) — Gmail, Drive, Calendar, Docs and Sheets (`mcp-server-googleoffice` + companion; fork of taylorwilsdon/google_workspace_mcp)
- [Grafana](https://github.com/Vitexus/mcp-server-grafana) — Grafana dashboards, Prometheus/Loki queries, alert rules, incidents and annotations (`mcp-server-grafana` + companion; Go, fork of grafana/mcp-grafana; read-only by default via companion)
- [Graphiti](https://github.com/Vitexus/mcp-server-graphiti) — temporal knowledge-graph memory and hybrid search (`mcp-server-graphiti` + companion; read-only by default)
- [Graylog](https://github.com/VitexSoftware/mcp-server-graylog) — search Graylog logs and streams (`mcp-server-graylog` + companion)
- [GroupOffice](https://github.com/VitexSoftware/mcp-server-groupoffice) — GroupOffice groupware: contacts, calendars, tasks, notes, projects and files (`mcp-server-groupoffice` + companion; read-only by default)
- [InvokeAI](https://github.com/Vitexus/mcp-server-invokeai) — image generation via InvokeAI (`mcp-server-invokeai` + companion)
- [IPEX](https://github.com/Spoje-NET/mcp-server-ipex) — IPEX B2B VoIP/mobile API: customers, numbers, calls, invoices (`mcp-server-ipex` + companion; read-only by default)
- [ISPConfig](https://github.com/Spoje-NET/mcp-server-ispconfig) — ISPConfig 3 hosting: DNS, mail, websites, databases, clients, migration between instances (`mcp-server-ispconfig` + companion; Node.js, fork of DayZAnder/ispconfig-mcp; read-only by default via companion)
- [LibreNMS](https://github.com/VitexSoftware/mcp-server-librenms) — network monitoring: devices, ports, alerts (`mcp-server-librenms` + companion; fork of mhajder/librenms-mcp)
- [Magento 2](https://github.com/Vitexus/mcp-server-magento) — Magento 2 store catalog and orders (`mcp-server-magento` + companion)
- [Mastodon](https://github.com/VitexSoftware/mcp-server-mastodon) — read and post on Mastodon (+ companion)
- [Microsoft 365](https://github.com/Spoje-NET/mcp-server-ms-365) — Outlook, Calendar, OneDrive and Teams via Microsoft Graph (`mcp-server-ms-365` + companion; upstream Softeria)
- [MultiFlexi](https://github.com/VitexSoftware/mcp-server-multiflexi) — manage MultiFlexi jobs, apps and run templates (+ companion)
- [NetBox](https://github.com/Spoje-NET/netbox-mcp-server) — query NetBox DCIM/IPAM inventory (`mcp-server-netbox` + companion; GitHub repo name unchanged)
- [Ollama](https://github.com/Vitexus/mcp-ollama-python) — local Ollama models as tools: list/show/ps, chat, generate, embeddings, pull/delete, opt-in code execution (`mcp-server-ollama` + companion; Python, fork of pblagoje/mcp-ollama-python; read-only by default via companion)
- [Patreon](https://github.com/Vitexus/mcp-server-patreon) — Patreon campaigns, patrons and posts (`mcp-server-patreon` + companion; upstream kyurish)
- [Phone / ADB](https://github.com/Vitexus/mcp-server-adb) — control an Android phone over ADB (`mcp-server-adb` + companion)
- [Pohoda](https://github.com/VitexSoftware/mcp-server-pohoda) — Stormware Pohoda accounting via mServer XML API: invoices, orders, stock, contacts (`mcp-server-pohoda` + companion; PHP, fork of dg/pohoda-mcp; read-only by default)
- [Raynet CRM](https://github.com/Vitexus/mcp-server-raynet) — Raynet CRM companies, contacts and deals (`mcp-server-raynet` + companion)
- [REA](https://github.com/Vitexus/mcp-server-rea) — static reverse engineering of binaries, packages and firmware files (`mcp-server-rea` + companion; Node.js, fork of morluto/rea; the companion runs it outside mcprack in a per-user sandbox without network)
- [Redmine](https://github.com/Vitexus/mcp-server-redmine) — Redmine issues, projects and time entries (+ companion)
- [Relate](https://github.com/Vitexus/relate) — embedded Cypher property graph database, read-only by default (`mcp-server-relate` + companion; fork of relatedb/relate)
- [Chrome DevTools](https://github.com/Vitexus/mcp-server-chrome-devtools) — debug and profile web pages in headless Chromium (`mcp-server-chrome-devtools` + companion)
- [Selenium WebDriver](https://github.com/VitexSoftware/mcp-server-webdriver) — browser automation and devtools diagnostics (+ companion)
- [Semaphore UI](https://github.com/VitexSoftware/mcp-server-semaphore) — Semaphore Ansible projects, templates and tasks (+ companion)
- [Snipe-IT](https://github.com/Spoje-NET/mcp-server-snipeit) — Snipe-IT asset management (`mcp-server-snipeit` + companion; fork of jameshgordy/snipeit-mcp, MIT)
- [Subreg.cz](https://github.com/VitexSoftware/mcp-server-subreg) — Subreg domain and DNS management (+ companion)
- [UniFi Network](https://github.com/Spoje-NET/mcp-server-unifi) — UniFi Network controller: devices, clients, WLANs, switch ports, firewall, vouchers, statistics; UniFi OS and classic Network Application (`mcp-server-unifi` + companion; Python, fork of sirkirby/unifi-mcp; read-only by default via companion)
- [Vaultwarden/Bitwarden](https://github.com/Vitexus/mcp-server-warden) — Vaultwarden/Bitwarden vault access (`mcp-server-warden` + companion)
- [WakaTime](https://github.com/Vitexus/mcp-server-wakatime) — WakaTime coding activity stats (`mcp-server-wakatime` + companion)
- [Wazuh](https://github.com/VitexSoftware/mcp-server-wazuh) — Wazuh agents, alerts and vulnerabilities (`mcp-server-wazuh` + companion)
- [Zabbix](https://github.com/Vitexus/mcp-server-zabbix) — Zabbix hosts, triggers and problems (+ companion)

Projects not in the APT repository yet (so not in `Suggests:` either):

- [Facebook Page](https://github.com/Vitexus/mcp-server-facebook) — manage Facebook Page posts and comments (`mcp-server-facebook` + companion; fork of HagaiHen/facebook-mcp-server)
- [LinkedIn](https://github.com/Vitexus/mcp-server-linkedin) — LinkedIn profile and post access (`mcp-server-linkedin` + companion)
- [Nextcloud](https://github.com/Vitexus/mcp-server-nextcloud) — Nextcloud files, notes, calendar, contacts and Deck (`mcp-server-nextcloud` + companion)
- [Twitter / X](https://github.com/Vitexus/mcp-server-twitter) — post and read on Twitter / X (`mcp-server-twitter` + companion; fork of rafaljanicki/x-twitter-mcp-server)
