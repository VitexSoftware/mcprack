"""DEMO_MODE write guard.

A public demo instance lets anyone log in (the credentials are even
prefilled on the login page), possibly as an admin. Registering or editing an
MCP server there would let that visitor run an arbitrary `command` as the
service user, so server registration/editing/deletion and package
installation are refused - and so are account and password changes, which
would let one visitor take the shared demo login over from everybody else.

The guard lives in ONE place - a `before_request` hook keyed on endpoint
names - instead of being sprinkled over individual routes. It used to be
called only from the HTML admin routes, which left the REST API
(`/api/v1/admin/servers`) completely unguarded (docs/AUDIT-2026-11.md A-01).
tests/test_admin_demo_mode.py walks the URL map and fails if a new
server-mutating route is added without being listed here.
"""

from flask import current_app, flash, jsonify, redirect, request, url_for

# Endpoints that register, edit, delete or install an MCP server (i.e. define
# what gets executed). Only their mutating methods are blocked: GET stays
# available so the demo can still show the pages read-only.
BLOCKED_ENDPOINTS = frozenset(
    {
        "admin.server_new",
        "admin.server_edit",
        "admin.llm_model_edit",
        "admin.llm_model_state",
        "admin.skills",
        "admin.servers_autodetect",
        "admin.server_delete",
        # private instances and icons: the demo login is shared and public
        "catalog.instance_create",
        "catalog.instance_rename",
        "catalog.instance_delete",
        "catalog.server_icon_upload",
        "catalog.server_icon_delete",
        "api.me_instance_create",
        "api.me_instance",
        "api.me_server_icon",
        "api.admin_instance_delete",
        "admin.install_pip",
        "admin.install_npm",
        "admin.install_docker",
        "admin.install_uninstall",
        "api.admin_servers",
        "api.admin_server_update",
        "api.admin_server_delete",
        # The demo login is shared and public. Whoever changes its password,
        # creates or demotes accounts, or moves the secret store around would
        # take the demo over for everybody else.
        "auth.account_password",
        "auth.account_mfa",
        "admin.user_mfa_reset",
        "api.admin_user_mfa_reset",
        "admin.user_new",
        "admin.user_edit",
        "admin.user_delete_chat",
        "admin.chat_storage_purge",
        "admin.user_training_delete",
        "admin.vaultwarden_migrate_to_vaultwarden",
        "admin.vaultwarden_snapshot_to_local",
        "admin.user_revoke_tokens",
        "admin.access_request_resolve",
        # connects to an arbitrary host with a bind password and echoes the
        # configuration back: not for a public, shared demo
        "admin.ldap_diagnostics",
        "api.admin_users",
        "api.admin_user_update",
        "api.admin_user_delete",
        "api.admin_user_training_delete",
        "api.admin_user_chat_delete",
        "api.admin_user_chats_delete",
        "api.admin_user_revoke_tokens",
        "api.admin_access_request_resolve",
        # chat presets carry names other users see (shared / everyone) and
        # the demo login is shared: saving them is not for a public demo
        "chat.presets",
        "chat.preset",
        "api.groups_create",
        "catalog.server_group_create",
        "api.groups_update",
        "api.groups_delete",
        "server_groups",
        "server_group",
        "server_group_move",
        # the LLM price list is shared by everybody on the demo, and a minted
        # gateway key outlives the visit
        "api.admin_llm_model_create",
        # where the gateway sends prompts
        "admin.llm_backend_add",
        "admin.llm_backend_edit",
        "admin.llm_backend_delete",
        "api.admin_llm_backend_create",
        "api.admin_llm_backend_update",
        "api.admin_llm_backend_delete",
        "api.admin_llm_model_update",
        "api.admin_llm_model_delete",
        "api.me_llm_key",
        "account.llm_key_create",
        "account.llm_key_revoke",
        "account.tokens_create",
        "account.tokens_revoke",
        "chat.history_item",
        "chat.history_active",
        "chat.history_keep",
        "chat.history_pin",
        "chat.history_bulk_delete",
        "chat.history_settings",
    }
)

# Every OTHER mutating route has to be listed here, with the reason it is
# harmless on a public demo. tests/test_admin_demo_mode.py walks the URL map
# and fails for any mutating route that is in neither set, so a new route
# cannot silently skip the review (default-deny, not a name-substring match).
REVIEWED_SAFE = {
    "llm_gateway.passthrough_chat_completions": "bearer-only proxy to the upstream LLM; stores usage counters only",
    "llm_gateway.passthrough_completions": "bearer-only proxy to the upstream LLM; stores usage counters only",
    "llm_gateway.passthrough_embeddings": "bearer-only proxy to the upstream LLM; stores usage counters only",
    # authentication / own account
    "auth.login": "authentication",
    "chat.artifact_upload": "bounded private file upload to the caller's ephemeral chat",
    "chat.artifact_delete": "removes only the caller's artifact",
    "chat.artifact_delete_chat": "removes only the caller's ephemeral chat files",
    "auth.logout": "ends the caller's own sessions",
    "auth.login_mfa": "second step of a login; nobody has a second factor on the demo",
    "auth.reauth_view": "confirms the caller's own password",
    "api.auth_reauth": "confirms the caller's own password",
    "auth.forgot_password": "reset request, rate limited",
    "auth.reset_password": "reset completion with a signed token",
    # per-user catalog state - overrides are constrained by env_policy
    # (DEMO_MODE additionally limits them to keys the server declares)
    "catalog.selection": "chooses among already registered servers",
    "catalog.skill_selection": "chooses among skills an administrator already enabled",
    "api.me_skill_selections_set": "chooses among skills an administrator already enabled",
    "api.me_skill_selection_change": "chooses among skills an administrator already enabled",
    "catalog.override": "per-user env values, validated by env_policy",
    "catalog.request_server_access": "records an access request for administrator review",
    "catalog.server_test_chat": "only remembers, in the caller's session, which server the new chat diagnoses",
    "catalog.server_subscription": "adds or removes the caller's own selection of a permitted server",
    "catalog.server_timeout": "the caller's own request timeout for a permitted server, capped by MCP_PROXY_USER_REQUEST_TIMEOUT_MAX",
    "api.me_server_request_timeout": "the caller's own request timeout for a permitted server, capped by MCP_PROXY_USER_REQUEST_TIMEOUT_MAX",
    "api.me_access_request": "records an access request for administrator review",
    "catalog.user_proxy_mcp": "MCP relay (path token)",
    "catalog.user_proxy_mcp_oauth": "MCP relay (bearer)",
    "catalog.user_proxy_mcp_aggregate_preset": "MCP preset composition relay (path token)",
    "catalog.user_proxy_mcp_aggregate_preset_bearer": "MCP preset composition relay (bearer)",
    "api.me_selections_set": "chooses among already registered servers",
    "api.me_selection_change": "adds or removes the caller's own server selection",
    "api.me_override_set": "per-user env values, validated by env_policy",
    "api.me_override_delete": "removes the caller's own override",
    "api.tokens_create": "caller's own API token",
    "api.tokens_delete": "caller's own API token",
    "api.me_training_consent": "records the caller's own training consent; no effect on others",
    "api.me_training_withdraw": "withdraws the caller's own training consent / deletes their own samples",
    "account.training_consent": "records the caller's own training consent; no effect on others",
    "account.training_withdraw": "withdraws the caller's own training consent / deletes their own samples",
    "account.training_delete": "deletes only the caller's own training samples",
    "management_mcp.endpoint": "dispatches only through the REST API's per-operation demo protections",
    "chat.complete": "asks the advertised LLM on behalf of the caller; nothing is stored",
    "api.chat_complete": "asks the advertised LLM on behalf of the caller; nothing is stored",
    "api.chat_tool": "runs a tool through the caller's own chat relay; the view refuses persistent approvals in demo mode",
    "api.groups_prepare": "starts the servers of a group the caller can already chat with, through their own relay",
    "chat.context": "estimates the caller's context usage; nothing is stored",
    "chat.compact": "asks the advertised LLM to summarize the caller's own conversation; nothing is stored",
    "chat.tool": "runs a tool through the caller's own chat relay; the view refuses persistent approvals in demo mode",
    "chat.revoke_approvals": "removes the caller's own chat tool approvals; never adds any",
    "chat.agent": "asks the configured policy-agent on behalf of the caller; nothing is stored",
    "chat.render_markdown": "renders the caller's own text as HTML; nothing is stored",
    "catalog.user_proxy_mcp_chat": "MCP relay for the web chat (short-lived token minted by the server)",
    # OAuth endpoints (only mounted with OAUTH_ENABLED)
    "oauth.authorize": "consent for the logged-in user",
    "oauth.issue_token": "token endpoint",
    "oauth.register_client": "dynamic client registration",
    "oauth.revoke_token": "token revocation",
    # admin plane that does not define what gets executed
    "admin.server_test_stdio": "starts an already registered command, registers nothing",
    "admin.proxy_instance_stop": "stops a running proxy",
    "admin.llm_models_sync": "adds the upstream's models disabled and hides vanished ones; exposes nothing",
    "admin.otel_wizard_test": "sends a test telemetry signal",
    "admin.llm_backend_test": "read-only connectivity probe of a configured backend",
    "admin.llm_diagnostics": "read-only connectivity probe of the configured LLM upstreams",
    "admin.template_new": "ACL/selection preset",
    "admin.template_edit": "ACL/selection preset",
    "admin.template_delete": "ACL/selection preset",
    "admin.user_apply_template": "ACL/selection preset",
    "admin.user_override": "per-user env values, validated by env_policy",
    "api.admin_templates": "ACL/selection preset",
    "api.admin_template_update": "ACL/selection preset",
    "api.admin_template_delete": "ACL/selection preset",
    "api.admin_user_apply_template": "ACL/selection preset",
    "api.admin_user_selections_set": "chooses among already registered servers",
    "api.admin_user_override_set": "per-user env values, validated by env_policy",
    "api.admin_user_override_delete": "removes a user's override",
}

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

MESSAGE = "This is a public demo instance — registering MCP servers, changing accounts and passwords, and similar actions are disabled."


def guard():
    """`before_request` hook. Returns a response to short-circuit the
    request, or None to let it through."""
    if not current_app.config.get("DEMO_MODE"):
        return None
    endpoint = request.endpoint
    if endpoint not in BLOCKED_ENDPOINTS or request.method in _SAFE_METHODS:
        return None
    if endpoint.startswith("api."):
        return jsonify(error={"code": "demo_mode", "message": MESSAGE}), 403
    # fetch() follows a redirect with the same method, so a PUT/DELETE from a
    # page script would end as "405" on the home page: answer it instead.
    if request.is_json or request.accept_mimetypes.best == "application/json":
        return jsonify(error=MESSAGE), 403
    flash(MESSAGE, "error")
    if endpoint.startswith("admin."):
        return redirect(url_for("admin.servers_list"))
    return redirect(url_for("catalog.index"))
