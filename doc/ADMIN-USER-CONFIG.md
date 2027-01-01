# Configuring users' MCP access as an admin (no user login required)

This guide covers how an administrator can fully configure a non-technical
user's MCP setup — which servers they may use, which of those are actually
included in their generated config, and any individual (per-user)
credentials — entirely from Admin → Users or the `mcprack` CLI. The user
never has to log in, browse the catalog, or set anything themselves.

Every capability described here is available both from the web UI and from
the CLI, backed by the same underlying code (`mcprack/admin.py`,
`mcprack/catalog.py`, `mcprack/secret_store.py`), so the two stay
consistent and either can be scripted or clicked through interchangeably.

## Concepts

- **Server access (ACL)** — allow/deny per user per server
  (`UserServerPermission`). A user with no explicit rows for a server falls
  back to "allowed" (or "denied" if `STRICT_SERVER_PERMISSIONS=true`).
- **Config selection** — which of the *allowed* servers are actually
  included when a config is generated for that user (`UserServerSelection`).
  A server can be allowed but not selected (available but not currently
  wanted in the config).
- **Individual configuration** — per-user override values for one server
  (`UserServerOverride`, resolved through `secret_store.py`). These sit on
  top of the server's admin-set defaults: the user inherits everything the
  admin configured and replaces or adds individual keys, so setting one
  value never drops the rest. Secret values are stored securely in
  Vaultwarden if configured, otherwise in a local Fernet-encrypted column;
  never in plain text, and never in a configuration template. Plain values
  are kept in the row's own `env_config_json`, so a server with no secrets
  at all needs no secret backend. The web editor, the JSON API and the CLI
  all read and write this same state.
- **Configuration template** (`ConfigTemplate` / `ConfigTemplateServer`) —
  a reusable, named preset of ACL + selection state an admin defines once
  and applies to any number of users. Applying a template replaces that
  user's ACL and selection, but **never touches their individual
  credentials** — those survive untouched and can still be fine-tuned
  afterwards.

The server detail page distinguishes **Preconfigured by administrator**
(an endpoint and all required values are available without personal settings),
**Overridden by your settings** (the viewer has applicable personal values),
and **Ready with your effective configuration** (readiness after merging).
Personal values also count when they add a new key or match a default.
Empty overrides and forbidden variable names do not count. A credential-store
failure is shown as **Unknown**, not as missing configuration. Values and
secrets are never displayed in these status indicators. Users with access can
open **User configuration** when self-service overrides are enabled; an
administrator can still manage personal settings when self-service is disabled.

### Web chat tool approval

The chat heading shows the number of tools sent to the model, the number of
servers contributing tools, and the number of selected servers. The default
`CHAT_MAX_TOOLS=128` limits the tools in each chat request. Administrators may
increase it for providers that support more tools. If tools are omitted by
this limit or the pagination limit, the chat displays a warning. The limit
only bounds what the model is offered; a tool call is checked against the
selected servers (or group), not against this limit.
The context meter estimates the next request, including tool definitions and
the draft, against the input budget derived from `RECOMMENDED_LLM_CONTEXT_WINDOW`.
Its QVUMeter-inspired segments warn above 100%: the chat may trim old turns or
tool results, but the request fails if it still cannot fit. When the window
is not configured, the meter displays the estimated tokens without a
percentage. Estimates are approximate, not tokenizer measurements.
After a tool has returned in the current turn, the same tool name with the
same arguments is not executed again. The chat gives the model the previous
result and one opportunity to produce a final answer without that tool.

In the web chat, **Run** approves one tool call and **Deny** refuses it.
**Always run** executes the call and saves a permanent approval in the database
for the signed-in user, the specific server, and the real MCP tool name.
Valid JSON shown in tool arguments and results is syntax-highlighted in the chat.
Future calls to that tool run without prompting, including with different
arguments, in new chats, and on other devices. Other tools and other users
are unaffected. Server access, selection, enabled state and credentials are
still checked on every call. Demo mode refuses saving permanent approvals.

An approval stops counting, and the chat asks again, when:

- the tool changes its input schema, annotations or description, or the
  server's transport, command, args, URL or tool prefix change (the approval
  stores a SHA-256 fingerprint of these; credentials are not part of it);
- it is older than `CHAT_TOOL_APPROVAL_DAYS` (default `90`, `0` = never);
- the user's permission for the server is revoked (the approvals are deleted
  and do not come back when access is granted again).

Tools annotated `destructiveHint: true` can only be approved call by call.
Users review and revoke their approvals under *Always-run tools* on the chat
page. Each grant and revocation is written to the audit log as
`chat_tool_approval`. Approvals saved before the fingerprint existed
(`add_chat_approval_fingerprint` migration) are asked for once more.
Existing installations must run `flask db upgrade` to create the approval table.

### Slow MCP servers

Every server has an optional **Request timeout (seconds)** on its admin edit
form. It overrides `MCP_PROXY_REQUEST_TIMEOUT` for that server's `tools/list`
and `tools/call` traffic, including direct relays, aggregate clients and web
chat. Set this for image generation, report generation or other deliberately
long-running tools; leave it empty to inherit the deployment default. While a
web-chat tool call is waiting, its MCP server icon and the matching icon in the
server strip rotate slowly until the result or error arrives.

Any user allowed to use a server can also set **Your request timeout
(seconds)** on that server's page. The personal value applies only to that user
(relays and web chat), wins over the administrator's value, is capped by
`MCP_PROXY_USER_REQUEST_TIMEOUT_MAX` (default 900 s) and is removed with *Use
default timeout*. The reverse proxy must allow requests at least that long.

The same value can be read, set and reset with
`/api/v1/me/servers/<id>/request-timeout` and the management MCP tools
`mcprack_get_request_timeout`, `mcprack_set_request_timeout` and
`mcprack_reset_request_timeout`; a value above the maximum is refused. It also
applies inside the aggregate endpoint, where it lengthens tool calls but not the
listing of tools. A call that times out is not repeated.

The server strip under the chat shows only the servers the user subscribed to.

### Chat files, quotas and saved chats

Chat files are private MCprack storage, not links to intranet MCP backends.
Files you attach are sent with that message: text files (SVG included) go
into the prompt, raster images to a model marked `supports_vision`, and any
file stays available to tools by `artifact_id`. MCprack resolves an
`artifact_id` (or `artifact:<id>`)
to a same-host path for stdio servers or a short-lived signed download URL for
network servers; `CHAT_ARTIFACT_BACKEND_BASE_URL` sets the base of that URL for
backends that cannot use `PUBLIC_BASE_URL`. Standard MCP image content is
stored as an artifact and shown inline; audio content gets a player and a
download link.

The model also gets a few tools of the chat itself, next to the MCP servers'
tools: `mcprack_files_list`, `mcprack_files_read` and `mcprack_files_write`
(list, read and save files of this chat - a saved file can be downloaded by the
user and passed to tools later) and `mcprack_resources_list` /
`mcprack_resources_read` (pull a resource of a selected MCP server into the
chat). Reads are read-only; saving a file needs the usual approval.

The default total quota is `CHAT_ARTIFACT_DEFAULT_QUOTA_BYTES` (256 MiB) per
user. Admin → Users → edit can override it in MB, leave it blank to inherit the
default, or set `0` to disable files. `CHAT_ARTIFACT_INLINE_MAX_BYTES` bounds how
much of one text file reaches the prompt and
`CHAT_ARTIFACT_INLINE_IMAGE_MAX_BYTES` how large an image may be for a vision
model. Context and quota progress bars share the composer row at equal width.

A stdio server whose environment uses `{MCPRACK_CHAT_FILES}` works on these
files directly: the chat tells the model which folder belongs to the current
chat, and files the server writes there are offered for download. What a tool
call writes outside the chat folders (a music generator with its output
directory set to the root, say) is hard linked into the chat's folder, at most
20 files a call; the original stays where the server expects it, and a
`.json` description next to a media file of the same name is left out. Files are
stored under their real names; their metadata is kept in
`<CHAT_ARTIFACT_DIR>/.meta`, out of the server's reach. The quota does not stop
such a server from writing (the model is warned), and files left outside a
saved chat expire after `CHAT_ARTIFACT_TTL_SECONDS`. `FS_ROOT` and
`FS_READONLY` can only be set by an administrator.

The conversation lives on the server (the browser keeps only UI preferences)
and is saved after every step - the user's message, each assistant reply,
each tool result - so a closed tab or a crash loses at most the reply still in
flight. Chats reopen where the user left them after a new sign-in, in any tab
or device, and a stale tab cannot overwrite a newer version: its save is
refused (HTTP 409, `revision`) and it reloads the server's state. A chat also
remembers its server group and the servers left out of it, so reopening
restores the same working set. **Keep** gives a chat a name (`PUT
/chat/api/history/{chat_id}/keep` with `{"name": ...}`); named chats are listed
under Chat in the Workspace menu and open via `/chat/?chat={chat_id}`. Names
are per user and unique. A chat keeps its files, remembers the server group
it ran with, and can be reopened later. Users choose chat retention and can
delete one chat, several or all chats, or only a chat's files. Administrators
can purge chats from Admin → Chat storage (per user, with the storage each
one uses), the user editor or with
`DELETE /api/v1/admin/users/{id}/chats/{chat_id}` /
`DELETE /api/v1/admin/users/{id}/chats?scope=expired|all`; the history and all
files are removed together. `mcprack chat-cleanup` applies every user's
retention and removes expired files from the command line.

### Which values count as secret

`secret_store.override_key_is_secret()` is the single rule, and every
write path — the row editor, the raw textarea, the JSON API, the CLI —
asks it, so one key is classified the same way whoever set it. A key is
stored as a secret when any of these holds:

1. **The admin declared it a secret** on the server (`env_var_names`).
2. **Its name looks like a credential** — `env_detection.looks_sensitive_name`,
   mirrored for the browser in `static/env-parse.js`.
3. **It is already stored as a secret.** A user may tick *sensitive* on any
   key, including one neither rule above catches. That choice is invisible
   to the name heuristic, so it is carried along explicitly; without it a
   later unrelated `mcprack user override set`, or an API `PUT` that just
   echoes back a `GET`, would silently rewrite a live credential into plain
   `env_config_json`.

Rules 1 and 2 are enforced server-side and cannot be turned off from the
form: the editor's *sensitive* checkbox may move a value **into** the
secret store, never out of it, and such rows render checked and disabled.
An unticked checkbox submits nothing at all and so is indistinguishable
from a client that never sent the field — which is exactly why it cannot
be the only signal.

Rule 3 is a default, not a trap. To move a key back to plain storage, send
an explicit `secret_keys` array on the API `PUT` (an empty array clears
everything rule 3 would have kept), or untick the box in the web editor.
`mcprack user override reset` followed by a fresh `set` also works.

### Configuration macros

A value may be a macro instead of a fixed string (both in the admin's server
configuration and in a user's override):

- `{MCPRACK_CHAT_FILES}` — the folder holding the files of the web chats of the
  user the server instance runs for (`<CHAT_ARTIFACT_DIR>/u<id>`, one
  subfolder per chat). Use it as `FS_ROOT` of `mcp-server-filesystem`. Only
  stdio servers can use it.

- `{MCPRACK_USER_UID}` — identifier of the user the server instance runs for,
  `<id>-<creation time>`; `mcprack user uid <name>` prints it. It is never
  reused, unlike the numeric id. For a server that keeps the data of several
  users apart, as `mcp-server-rea` does with `REA_TENANT=u{MCPRACK_USER_UID}`. Only stdio
  servers can use it. Users cannot set any `REA_*` variable themselves.

- `{MCPRACK_LLM_URL}` — the LLM gateway address, `PUBLIC_BASE_URL` +
  `/llm/v1`. It is expanded every time the configuration is read; the macro
  stays stored, so it follows a change of `PUBLIC_BASE_URL`.
- `{MCPRACK_LLM_KEY}` — a personal LLM gateway key of the user the server
  instance runs for. It is minted at the first spawn of that user's instance
  and reused while the token is valid (the raw key lives only in the private
  proxy state under `/run/mcprack`), so the gateway ledger `llm_usage` counts
  the server's calls to that user. It appears on `/account/llm` as
  `llm:mcp-<server name>` and can be revoked there; the next spawn mints a
  new one. Only stdio servers (started by mcprack as a local command) get it.

Example for an agent tool that speaks the OpenAI API:

```bash
OPENAI_BASE_URL={MCPRACK_LLM_URL}
OPENAI_API_KEY={MCPRACK_LLM_KEY}
LOCAL_MODEL_NAME=qwen3.5-27b
```

An unknown macro is left untouched, so a typo stays visible in the process
environment. `{MCPRACK_LLM_KEY}` needs a configured gateway
(`LLM_UPSTREAM_*` or `LLM_OPENROUTER_*`), and both macros need
`PUBLIC_BASE_URL`.

## Quick path: template + fine-tuning

1. Create a template once for a class of user (e.g. "field-support"):
   allow the servers that role needs, and pre-select the ones that should
   already be in their config.
2. Create the user account and apply the template to them — one action
   sets up their entire server access + selection.
3. If this particular user needs a personal API key/token for one of the
   servers, set their individual credentials for just that server.
4. Hand them their config file, or point their MCP client at the config
   URL — they never need to log in. (If the instance has
   `OAUTH_ENABLED=true`, downloaded configs use `/proxy/mcp/<server_id>`
   and the client will open a browser login/consent the first time it
   connects; path-token configs remain available if you leave OAuth off.)

## Web UI

### Create the user

Admin → All Users → **Create local account**. Set username, password
(they can be told to change it, or never need to log in at all if you only
ever hand them a downloaded/exported config), and admin flag if needed.

### Create a configuration template (optional, recommended for groups)

Admin → Config Templates → **New template**. Give it a name and label,
then tick **Allowed** for every server this template's users may use, and
**Pre-selected** for the subset that should already be included in their
generated config.

### Apply a template to a user

Admin → All Users → edit the user → **Apply a configuration template** →
choose the template → **Apply template**. This replaces the user's
server ACL and selection with the template's. Their individual credentials
(if any were already set) are untouched.

### Fine-tune a user's access and selection directly

Admin → All Users → edit the user → **Server access & config selection**
table: pick **Allow**/**Deny** per server, and tick **Included in config**
for the subset that should be in their generated config. A denied server
is automatically excluded from the saved selection even if it was ticked.
Above the table, the same name search and topic filter as on `/servers` narrow
the list; filtering only hides rows, so hidden servers keep their settings and
are saved with the form.

### Set individual credentials for one user on one server

From the same table, click **Edit values** next to a server. This works
even when that server has self-service override disabled
(`allow_user_override=False`) — the admin can always set it, only the
user's own self-service page respects that flag. Use **Reset to Default**
to revert to the server's admin-set default credentials.

The editor is the same row editor as the server form: it lists every known
configuration key for that server (from the admin's own settings, the
server's declared secrets and required keys, and any package/registry
manifest), offers them as one-click chips and as autocomplete on the key
field, marks each row as inherited / overridden / custom, and can import a
`.env` file. A row left empty keeps inheriting the admin default — that is
what the row's **Revert to admin default** button does. Removing every row
and saving clears the whole override. Rows for keys the server always
stores as secrets (see *Which values count as secret*) show the
*sensitive* box checked and disabled. The user's own self-service page
(`/override/<server_id>`) is identical. If Vaultwarden cannot delete a
personal secret while reverting, the save reports an error instead of
claiming success.

### Hand off the finished config

Admin → All Users → edit the user → **Client configs** → pick a client
(`claude`/`copilot`) to view or download that user's config file directly.

## CLI

All of the above is also available via `mcprack` (or `flask` in
development — see the main README's "Command-line administration"
section for how the launcher resolves to the Flask CLI).

```bash
# Server access (ACL) and config selection
mcprack user server list alice                       # allow/deny + selection state
mcprack user server allow alice jenkins
mcprack user server deny alice grafana                # also drops it from their selection
mcprack user server select alice --server jenkins --server postgres
                                                       # replaces the selection entirely;
                                                       # omit --server to clear it

# Individual (per-user) credentials
mcprack user override set alice jenkins JENKINS_TOKEN=abc123
mcprack user override set alice jenkins LOG_LEVEL=debug   # plain values too
mcprack user override list alice jenkins              # every overridden key
mcprack user override reset alice jenkins             # revert to the server default

# Hand off the finished config
mcprack user config show alice copilot                # print JSON to stdout
mcprack user config download alice claude --out alice-claude.json

# Configuration templates
mcprack template create field-support --label "Field support"
mcprack template set-servers field-support --select jenkins --select grafana --deny admin-tools
mcprack template show field-support
mcprack template apply field-support alice
mcprack template list
mcprack template delete field-support --yes           # users it was applied to are unaffected
```

Every command has `--help` for the full option list.

### `PUBLIC_BASE_URL` and `mcprack user config show/download`

Every server in a generated config points at mcprack's proxy (see the main
README's "Remote access to stdio MCP servers" section), so each entry needs a
real, absolute URL back to this mcprack instance. A browser download can infer
that URL from the actual HTTP request; a CLI invocation has no such request to
infer it from. Set `PUBLIC_BASE_URL` in `/etc/mcprack/env` before using
`mcprack user config show/download`:

```bash
PUBLIC_BASE_URL=https://mcprack.example.com
```

Without it, the command fails with a clear error instead of producing a
config with a broken URL. When `OAUTH_ENABLED=true`,
set `PUBLIC_BASE_URL` anyway: it is also the OAuth issuer advertised in
`/.well-known/oauth-authorization-server` and Protected Resource Metadata,
so clients must see the same origin they will call.
