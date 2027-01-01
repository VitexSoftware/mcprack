# MCprack Agent Notes

## Architecture (current)

Clients never spawn stdio binaries themselves and never receive raw backend
URLs or credentials. Every selected server is reached only through mcprack.

**Default client config** is one per-user FastMCP composition URL:

- `/proxy/mcp/aggregate/<token>` — signed user token in the path
- `/proxy/mcp/aggregate` — `Authorization: Bearer` (API token or OAuth)

Optional `?mode=servers` (also CLI `user config … --per-server`) emits one
relay URL per selected server instead:

- `/proxy/mcp/<token>/<server_id>` or `/proxy/mcp/<server_id>` when OAuth is on

The aggregate exposes only the user's currently **selected**, **enabled**, and
**permitted** servers, namespaced by `McpServer.tool_prefix` (tools are
`<prefix>__<tool>`; see below). Individual relay URLs are
also shown on a server card after those same checks.

```text
AI client (Claude / Copilot / …)
        │
        ▼
  /proxy/mcp/aggregate/<token>  ← signed user token in path (default)
  /proxy/mcp/aggregate          ← Authorization: Bearer (API token or OAuth)
  /proxy/mcp/<token>/<id>       ← optional per-server mode / card URL
    │
    ▼
  per-user FastMCP composition (aggregate) or user_proxy (per server)
    ├─ name == mcprack-management → management_mcp, in-process
    ├─ server.command set  → per-user process via user_proxy
    └─ only server.url set → relay to network backend
             (inject auth header from secret_store)
```

### Aggregate (`composition_proxy.py`)

One `python -m mcprack.composition_proxy` process per user, started on demand
and reaped after 15 idle minutes. It mounts every backend through that
server's **signed per-server relay URL** (`_signed_proxy_relay_url`, built on
`PUBLIC_BASE_URL`), so each backend request re-enters
`_serve_user_proxy_mcp` — ACL, selection and credentials are checked there,
not in the composition. Consequences:

- the mcprack host must be able to reach its own `PUBLIC_BASE_URL`;
- the process is restarted when `_composition_fingerprint` changes (server
  set, token version, signing keys); it runs **stateless** (`stateless_http`),
  so that restart - e.g. after `management__mcprack_subscribe` - and the idle
  reap are invisible to clients. A stateful composition answered every later
  request with "Session not found", and Cline 3.0.x never re-initializes;
- a backend that does not list within `MCPRACK_COMPOSITION_BACKEND_TIMEOUT`
  (default 25s - above a cold start, measured at 19s) is left out of that
  response, so one hung server cannot stall `tools/list`. Every outer wait is
  longer than the inner one (`_relay_timeout`, `_composition_request_timeout`,
  `_composition_list_timeout`, `_composition_relay_timeout` in `catalog.py`):
  the relay URL the aggregate calls carries the signed claim `a`, so without a
  server or user value it waits 20s instead of `MCP_PROXY_REQUEST_TIMEOUT`
  (10s). A user's longer value lengthens tool calls, not listings;
- the relay never repeats a request that timed out. It repeats once only when
  it could not connect, or the connection dropped and the method is in
  `_REPEATABLE_METHODS`; keep `tools/call` out of it;
- every aggregate also offers the fixed tools `mcprack__find_tools`,
  `mcprack__call_read_tool` and `mcprack__call_tool` (`stable_tools.py`, off
  with `AGGREGATE_STABLE_TOOLS=false`, passed to the child in its config file),
  for clients that keep an old `tools/list`. `_aggregate_guard` appends them to
  a non-empty list only, answers `find_tools` itself and rewrites a call of the
  other two into the direct call. `readOnlyHint` comes from the backend, so it
  is no security boundary. `tool_prefix` `mcprack` is reserved;
- no usable server → `403`; every backend failing → JSON-RPC error on
  `tools/list` ("None of the N MCP servers … answered"), not an empty list.
  Each backend's client is a `NamespacedClient` (`_namespaced_client`) that
  records its failures per request (`_FAILURES` ContextVar); `_aggregate_guard`
  logs them, raises on an all-failed `tools/list` and turns a `tools/call` on a
  failed backend into `ToolError("MCP server '<ns>' failed: …")` (a backend's
  own tool error passes unchanged). Middleware on a *mounted* server is not
  called by FastMCP 4.x, hence the client subclass. Reasons go through
  `_failure_reason` (strips relay path tokens);
- tool names are `<tool_prefix>__<tool>` (vitex#218): the connector's FastMCP
  namespace is `"<prefix>_"`. `tool_prefix` (`tool_prefix.py`) is set by a
  `before_insert` hook and the `add_server_tool_prefix` migration (rules copied
  into it - keep them frozen there), never on rename; only `PUT
  /api/v1/admin/servers/<id>` changes it. `_aggregate_guard` maps the old
  `<name>_<id>_<tool>` names on `tools/call` while `AGGREGATE_LEGACY_TOOL_NAMES`
  is true, and lists names that break `^[a-zA-Z0-9_-]{1,64}$` shortened with a
  hash (mapped back on call). Prefixes and the flag are in
  `_composition_fingerprint`;
- the relay logs each failed backend request (`_log_relay_failure`: server,
  user id, JSON-RPC method, status/cause - never URL or headers);
- it **needs threaded gunicorn workers** (`gthread`): it re-enters mcprack once
  per backend while the client's request holds a thread. A drop-in with
  `--worker-class sync` on magnymph starved it (2026-12-01, vitex#218:
  `Failed to initialize server session`, `tools/list` = exactly 25 s).
  `_warn_if_single_threaded` logs an ERROR when `wsgi.multithread` is false;
- its stdout/stderr go to `compositions/u<user>-composition.log` (0600,
  truncated at each start; it can quote relay URLs with path tokens).

The child gets no `MCPRACK_*` variable (`user_proxy._child_environment()`
strips them and `MCP_CHILD_ENV_ALLOW` cannot re-admit them), so its settings
travel in its config file: the parent reads
`MCPRACK_COMPOSITION_BACKEND_TIMEOUT` (`configured_backend_timeout()`) and
writes it as `backend_timeout`. Add any new composition setting the same way.

`debian/control` carries `Breaks: python3-httpx2 (<< 2.10.0)`: with
`python3-mcp` 2.3 the composition's streamable-HTTP client needs
`httpx2.EventSource(max_event_size=...)`; an older httpx2 shows up only as
`SSE stream ended without a response` on every backend. Keep it when
touching the dependency list.

With `OAUTH_ENABLED`, mcprack also serves MCP Authorization Spec discovery
(`/.well-known/oauth-protected-resource`, `/.well-known/oauth-authorization-server`)
plus `/oauth/authorize`, `/oauth/token`, `/oauth/register`, `/oauth/revoke`
(see `mcprack/oauth.py`), including aggregate resource metadata. Path-token
URLs remain valid either way.

| Env | Default | Role |
|---|---|---|
| `OAUTH_ENABLED` | `false` | Turn on AS + tokenless `/proxy/mcp/aggregate`; registers the `mcprack-management` catalog server |
| `PUBLIC_BASE_URL` | empty | Issuer / absolute URLs (required for OAuth metadata + CLI configs) |
| `OAUTH_ACCESS_TOKEN_EXPIRES` | `3600` | Access-token lifetime (seconds) |
| `OAUTH_ALLOW_INSECURE_TRANSPORT` | `false` | Allow http:// authorize/token (lab only) |
| `STRICT_SERVER_PERMISSIONS` | `true` | No `UserServerPermission` rows → no servers (fail-closed) |
| `ALLOWED_COMMAND_DIRS` | empty | Optional allowlist for spawned `command` paths |
| `PROXY_BEARER_ENABLED` | `true` | API tokens with `proxy:access` on the tokenless routes even without OAuth |
| `PROXY_TOKEN_MAX_AGE_SECONDS` | empty | Path-token lifetime; empty = never expires |
| `RECOMMENDED_AGENT` | `cline` | Client card shown first / "Recommended"; `GET /api/v1/me/agent` |
| `CHAT_ENABLED` | `true` | Web chat `/chat` (`chat.py`) when an LLM is advertised; per-user `User.chat_allowed` (default true, Admin → Users) |
| `RECOMMENDED_LLM_BASE_URL` / `_MODEL` | empty | LLM advertised to users (both needed); `_PROVIDER` (`openai-compatible`), `_CONTEXT_WINDOW` (= server `-c`; `_MAX_INPUT_TOKENS` / `_MAX_OUTPUT_TOKENS` derived by `config_formats.llm_token_budget`, used by mcprack-sync-cline and the chat's per-request trimming), `_API_KEY` (`none`, given to every user), `_REASONING_EFFORTS` (comma list, web chat sends `reasoning_effort`) and `_THINKING_TOGGLE` (`true` offers "Off" = `chat_template_kwargs.enable_thinking=false`); with the gateway these are per-model columns `llm_models.reasoning_efforts` / `thinking_toggle` |

The `cline` format (`config_formats.render_cline_config`) emits
`type: streamableHttp` entries **without** `${MCPRACK_TOKEN}` headers: Cline
3.0.x does not expand `${VAR}` (verified), so `cline` must stay out of
`BEARER_CLIENTS`. `mcprack-sync-cline` (sibling repo) also writes the
advertised LLM into `~/.cline/data/settings/providers.json`.

The web chat (`chat.py`) is stateless per request: the browser sends the
conversation, `_clean_messages` rebuilds it from known fields (no `system` role
from the browser), and tools run via `probe.rpc()` against the caller's
**path-token aggregate URL** — never in-process, so the relay's
ACL/selection/credential checks apply. The server keeps the saved copy in
`ChatHistory` with a `revision` (`chat.history_item`): `static/chat.js` saves
after every step and resumes the active chat from the server on load, not from
sessionStorage. `ChatHistory.name` (set by Keep, `chat.history_keep`) lists a
chat under Chat in the workspace menu; `excluded_json` restores the strip's
disabled servers when it is reopened. Keep it that way; do not give the chat shell or file access on
the mcprack host.

Config download (`/download/<client>`, `/view/<client>`,
`/api/v1/me/config/<client>`) defaults to one aggregate `url` named `mcprack`
(tokenless when OAuth is on, and always for `claude-code` and `hermes` — `BEARER_CLIENTS`; `hermes` expands `${MCPRACK_TOKEN}` from `~/.hermes/.env`, see `render_hermes_config`). `codex` is one too (`bearer_token_env_var`, `render_codex_config`): JSON inside mcprack, TOML for people (`catalog.client_config_text`).
`config_formats.py` still has a stdio fallback for unit tests / direct calls
with no url — production catalog paths never exercise it.

Path tokens carry the user's `token_version`; `accounts.revoke_tokens()`
(Admin → Users, `mcprack user revoke-tokens`) is the only way to invalidate
them short of rotating `SECRET_KEY`. Re-downloading a config does not.

### Management MCP server (`management_mcp.py`)

`mcprack-management` (`CATALOG_NAME`) is the control plane for AI agents. It
has no logic of its own: every tool in `TOOLS` names a `/api/v1` method and
path and is dispatched to that handler in-process (`_dispatch_api`), so ACL,
validation, audit, demo mode and scopes live in `api.py` only. Add a
capability by adding the REST endpoint first, then a `TOOLS` entry with the
right annotations (`READ_ONLY` / `CREATE` / `ASSIGN` / `DESTRUCTIVE`) and
`"admin": True` where needed — never by writing to the database from a tool.

Configuring a server through an agent (vitex#268):
`mcprack_get_configuration_schema` returns `catalog.get_server_known_keys()`
- the installed `server.json` manifest first, with `format` carried as `type`
(`env_detection._env_vars_from_manifest_dict`), plus `choices` /
`placeholder` - and `_configuration_status()`: `configured`,
`missing_required` (no user value, no admin value, no default), `ready`; key
names only, never values. `env_policy.validate_override` checks submitted
values against `type` / `choices` for keys the manifest declares, and the
override PUT stores JSON booleans/numbers as strings (`_scalar_env_values`;
`null` drops the key). The fix for an agent that cannot configure a server is
usually a complete `environmentVariables` list in that server's `server.json`.

Two ways in:

- **Catalog server** — with `OAUTH_ENABLED`, `ensure_catalog_server()` (called
  from `create_app`) inserts an `McpServer` row named `mcprack-management`
  if none exists. It is an ordinary row afterwards: ACL, access requests
  and subscription apply. **New accounts** are the exception to opting in
  (vitex#440): every path creating a user calls
  `accounts.provision_starter_group()` before its commit (web form, REST, CLI
  `user create`, `create-admin`, first LDAP login) - permission, subscription
  and the private group `MCPRack`; `mcprack user starter-group` does it for
  older accounts, an explicit deny is kept, and `apply_template_to_user` drops
  the subscription only on a template deny. `_serve_user_proxy_mcp` recognises it **by name** after the
  usual enabled/permitted/selected checks and hands the request to
  `relay_selected_server()` instead of relaying to the row's `url`; the
  relay grants read + manage scopes, plus the admin scopes when the user is
  an administrator. Generated configs contain no separate entry for it and
  the catalog page shows no management URL.
- **Direct endpoint** — `POST/DELETE /mcp/management`, Bearer only (browser
  cookies are refused on purpose): an OAuth token with `mcprack:read`,
  `mcprack:manage`, `mcprack:admin:read`, `mcprack:admin:write`, or an API
  token whose scopes cover the tool (`_tool_scopes`).

`_dispatch_api` gives the API request an application context of its own, so
`flask.g` of the request being served never decides who the API sees. The
direct endpoint forwards the client's `Authorization` header. A relay request
has no credential the API understands (a path token, or a bearer good only
for `proxy:access`), so the relay passes the user it authenticated and the
scopes it granted as an `api_auth.InternalGrant` in the WSGI environ — an
object, which nothing arriving over HTTP can be. Administrative scopes are
withheld from an administrator who still owes a second factor
(`MFA_REQUIRED_FOR_ADMINS`), as in `api_admin_required`.

Test the relay with `tools/call`, not only `initialize`, and send each
request in its own `with app.app_context():` — the fixtures keep one context
open for the whole test, so `flask.g` left by an earlier request can make a
broken dispatch look fine.

### Private instances and user icons

An instance (`server_instances.py`) is an ordinary `McpServer` row with
`parent_id` + `owner_user_id`. A `before_flush` listener copies
`INSTANCE_INHERITED_FIELDS` from the parent; ACL is the parent's
(`UserServerPermission` rows for instances are ignored). Queries that list the
*catalog* (permissions, templates, monitoring, CLI) filter `parent_id=None`;
listings shown to a user go through `catalog.visible_servers_query()`. The
user's own secrets live under `McpServer.user_vault_item`, never the parent's
item. Call `server_instances.teardown_all()` before deleting a parent or a
user. `McpServer` has two foreign keys to `users`/itself now: give joins an
explicit `ON` clause. Icons: `user_icons.py`, `server_icon_url()` in templates.

### Access control

- Non-admins: need an allow row when any ACL rows exist; with
  `STRICT_SERVER_PERMISSIONS` and no rows they see nothing.
- A **newly registered** server is allowed for every user existing at that
  moment (`admin.grant_new_server()`, vitex#427): call it in every path that
  inserts a catalog row, never on update. Accounts created later and the
  built-in `mcprack-management` row get nothing from it (new accounts get
  the latter through `provision_starter_group`).
- **Admins** may use every **enabled** server without an explicit allow row;
  an explicit **deny** still wins (so a server registered after their ACL was
  written is usable without requesting access).
- Users can request permission for a denied server from its card;
  administrator approval changes the ACL but **does not subscribe** it.

### Field meaning on `McpServer`

| Field | Role |
|---|---|
| `transport` | How the *backend* speaks (`stdio` / `http` / `sse`) — informational for admins |
| `command` + `args` | Local binary to spawn (wins over `url` when both are set) |
| `url` | Backend network endpoint to relay to (only used when `command` is empty) |
| `env_config` / secrets | Resolved at request time into the spawn env or auth header |

### Validation (admin form + API)

`admin.validate_server_endpoint()` also runs `endpoint_policy.url_errors()` and
`command_policy.command_errors()`:

- **Error** (blocks save): neither command nor url; `http`/`sse` without url;
  command in a volatile path (`/tmp`, …); command outside `ALLOWED_COMMAND_DIRS`
  when that allowlist is set; relative paths with `/`
- **Warning** (save continues): stdio with both command and url (url ignored);
  http/sse with both (command wins); stdio with only a url (relay, no spawn)

Do not paste a shared fastmcp proxy URL onto a stdio+command row — that was
the July 2026 incident (client got `ECONNREFUSED` on a dead `:3100`). Leave
`url` empty for normal stdio servers; mcprack's own proxy is enough.

The same command-policy check runs again when a process is started, so a row
written straight into the database cannot bypass it.

## Per-server proxy child

A stdio server runs behind `python -m mcprack.stdio_proxy`, not `fastmcp run`.
FastMCP refuses to share one stdio transport between clients of different MCP
eras while it is in use, so the child keeps one transport (one server
subprocess) per era and closes those not used lately. It uses two private
FastMCP helpers (`_mirror_front_era_mode`, `_create_client_factory`); run
`tests/test_stdio_proxy.py` after a FastMCP upgrade. On a developer machine
check `which -a fastmcp python3`: an old pipx `fastmcp` hides this behaviour.

## LLM gateway upstreams

`llm_gateway.upstreams()` knows two providers: `local` (`LLM_UPSTREAM_*`) and
`openrouter` (`LLM_OPENROUTER_*`; the key stays server-side). Each `LlmModel`
has a `provider`; `upstream_for(model)` picks its upstream, and a provider
without configuration offers no models. `llm sync` works per provider (an
OpenRouter outage never hides local models); OpenRouter models arrive disabled
with prices = its list + `LLM_OPENROUTER_MARGIN` and `price_auto=True` (any
manual price turns it off). OpenRouter requests carry `usage.include`, so the
ledger keeps `usage.cost` as `upstream_cost_usd` next to our `cost_usd`; the
web chat uses OpenRouter's `reasoning` parameter instead of `chat_template_kwargs`.

`local` can be several machines (`llm_backends.py`): rows in `llm_backends` with
their `llm_backend_models` inventory; the `from_env` row is `LLM_UPSTREAM_*`
(address and key from env, serves every local model until its first sync).
`provider` stays `local` for all of them - billing and training mode depend on
it. Every gateway and web chat call goes through `open_upstream()`, which orders
the candidates (free slot, prompt-cache affinity, loaded model, load,
priority), fails over only when the machine could not take the call (never after
a read timeout) and counts calls in `llm_inflight` - in the database because
each gunicorn worker is a process. Release the `Slot` on every path.

## Billing of generation time (`mcp_billing.py`)

A server with `McpServer.price_gpu_second` (USD; inherited by private
instances) reports the cost of a call in the tool result:
`_meta["com.vitexsoftware/usage"] = {job, queued, state, kind, seconds}`
(mcp-server-invokeai). Only the relay reads it (`_relay_request`, JSON and
SSE), so the aggregate and per-server mode are both covered. Only a call with
`queued` opens an `McpJob` (unique per catalog server and job), and a job turns
into one `LlmUsage` row (`provider="mcp"`, time in `duration_ms`) once it is
`done`. `mcprack billing settle` (`mcprack.billing-settle.timer`) asks for jobs
nobody collected with `get_generation_result` through the chat relay; after 24 h
an open job expires unbilled. A server that does not report `_meta` is free.

## Training mode ("pay with data")

`training.py` gates collection/billing: active only when `User.training_mode_allowed`
is set by an admin and the user consented to the current `TRAINING_CONSENT_VERSION`.
Only local-provider models are collected/free; OpenRouter is billed and never sampled.
Samples keep request/response content only (no auth headers/secrets); `record_sample`
never raises and caps size (`TRAINING_SAMPLE_MAX_BYTES`). Consent/version/audit is in
`training.py`; gateway wiring in `llm_gateway._passthrough/_relay_stream`, web chat in
`chat._record_llm_usage`. New mutating endpoints must be classified in `reauth.py` and
`demo.py`.

## Admin routes and reauth

Sensitive mutating admin/API endpoints require a fresh password (+ MFA code if
enabled) within `ADMIN_REAUTH_SECONDS` — see `mcprack/reauth.py`.
`tests/test_reauth.py` fails if a new mutating admin endpoint is added without
being classified in `SENSITIVE_ENDPOINTS`, `REVIEWED_NOT_SENSITIVE`, or
`CHECKED_IN_THE_VIEW`. Classify every new admin route in the same change.

Demo mode (`mcprack/demo.py`) blocks a separate allowlist of mutating routes;
keep both lists in mind when adding admin features.

Reauth applies to browser sessions only — a request carrying a bearer
credential (`g.api_token`) is skipped. `management_mcp.endpoint` is therefore
listed as `REVIEWED_NOT_SENSITIVE` / `REVIEWED_SAFE`: its mutations reach the
classified REST endpoints, which is where demo mode still blocks them.

## Secrets

`secret_store.py` resolves credentials lazily on first proxy connect (Vaultwarden
when configured, else the local encrypted store — never both for the same value).
Cold-start fan-out is coalesced/cached so parallel client connects do not pile up
as “Vaultwarden is busy” 502s; expired cache may be served briefly on lock timeout.

Never embed secrets in downloaded configs or logs.

## Env-var suggestions

`env_detection.detect_env_vars()` produces *suggestions* only (name, secret/
required guess, optional description, `source`). They are stored on
`McpServer.detected_env_vars` and shown as empty rows on the edit form with
a “suggested from …” hint. Only registry/manifest tiers may mark
`required=True`. Never auto-saved until an admin submits the form.

## MCP server packages / companions

When creating, adapting, upgrading, or packaging an MCP server
(`mcp-server-*`, companion `mcprack-mcp-server-*`), follow
`MCP-SERVER-STANDARDS.md` and `doc/PACKAGING-MCP-SERVERS.md`. Companions
self-register via `mcprack server create` / `delete` in postinst/prerm.

### Isolated Debian smoke probes

For MCP server Jenkins/autopkgtest smoke tests, `server probe` loads MCprack's
Flask app, so it requires an acceptable `SECRET_KEY` even without a catalog
entry. Generate a fresh random key for each test and use an in-memory database:

```sh
set -e
SECRET_KEY=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
export SECRET_KEY
unset SECRET_KEY_FALLBACKS
export SQLALCHEMY_DATABASE_URI=sqlite:///:memory:
export PYTHONPATH=/usr/lib/mcprack
python3 -m mcprack server probe /usr/bin/mcp-server-<name> --set-env <PREFIX>_READ_ONLY=true
```

Replace `<name>` and `<PREFIX>` with the server's actual names. Invoke the
Python CLI directly: the Debian `mcprack` launcher loads `/etc/mcprack/env`
when readable and can overwrite the isolated test settings. Do not disable
secret-key enforcement, retain inherited fallback keys, rotate production
keys with `mcprack-init-config --force`, or restart services to make a smoke
test pass. This setup neither needs nor changes production configuration.

## Debian Suggests

`debian/control` `Suggests:` must list packages that actually resolve on
`repo.vitexsoftware.com` (check with `apt-cache policy`). Prefer real
package names over aspirational renames; update README “MCP server projects”
in the same change — and the other way round: a project added to that README
list goes into `Suggests:` (server + `mcprack-mcp-server-*` companion) as
soon as its packages resolve.

## Documentation

Behaviour changes go into `README.md` and the matching file under `doc/` in
the same change; the user manuals live in the sibling repositories
`../mcprack-doc-en` and `../mcprack-doc-cs`. Run the tests with
`.venv/bin/python -m pytest`.

Browser tests (Selenium, Firefox + geckodriver, `pip install selenium`) live in
`tests/e2e/` and are skipped unless `E2E=1`: `make e2e`. They serve a real app
over a throw-away SQLite DB with fictitious accounts (`e2e_seed.py`) and never
touch a real instance. `make screenshots` (`tests/e2e/test_screenshots.py`)
writes `docs/screenshots/{en,cs,sk}/*.png` for the manuals in
`../mcprack-doc-*`; add a page there by appending to `PAGES`. A failing e2e test
leaves a screenshot in `tests/e2e/failures/`.
