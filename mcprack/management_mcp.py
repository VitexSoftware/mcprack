"""Authenticated MCP control plane for an mcprack user.

The transport is deliberately thin: every tool dispatches to the existing
JSON API in-process, so ACL, validation, audit, demo-mode and reauth policies
cannot drift between the web application and an AI agent.
"""

import json

from flask import Blueprint, Response, current_app, g, jsonify, request
from flask_login import current_user
from jsonschema import Draft202012Validator

from .extensions import csrf
from .models import McpServer
from .version import get_version


bp = Blueprint("management_mcp", __name__)

PROTOCOL_VERSION = "2025-06-18"
CATALOG_NAME = "mcprack-management"

READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
CREATE = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}
ASSIGN = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
DESTRUCTIVE = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": True,
    "openWorldHint": False,
}


def _schema(properties=None, required=()):
    properties = properties or {}
    properties = {
        name: _describe_parameter(name, dict(schema))
        for name, schema in properties.items()
    }
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def _describe_parameter(name, schema):
    schema.setdefault(
        "description",
        f"{name.replace('_', ' ').capitalize()} parameter.",
    )
    nested = schema.get("properties")
    if isinstance(nested, dict):
        schema["properties"] = {
            child_name: _describe_parameter(child_name, dict(child_schema))
            for child_name, child_schema in nested.items()
        }
    items = schema.get("items")
    if isinstance(items, dict):
        schema["items"] = _describe_parameter("item", dict(items))
    return schema


TOOLS = [
    {
        "name": "mcprack_get_profile",
        "title": "Get Profile",
        "description": "Get the authenticated user's profile and role.",
        "inputSchema": _schema(),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/me",
    },
    {
        "name": "mcprack_list_catalog",
        "title": "List MCP Catalog",
        "description": "List every catalog entry with permission, selection, and configuration state.",
        "inputSchema": _schema(),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/me/catalog",
    },
    {
        "name": "mcprack_list_subscriptions",
        "title": "List Subscriptions",
        "description": "List the authenticated user's selected MCP servers.",
        "inputSchema": _schema(),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/me/selections",
    },
    {
        "name": "mcprack_get_training_status",
        "title": "Get Training Mode Status",
        "description": (
            "Training mode ('pay with data'): whether it is offered to you, whether you have consented, and how many samples were kept."
        ),
        "inputSchema": _schema(),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/me/training",
    },
    {
        "name": "mcprack_withdraw_training_consent",
        "title": "Withdraw Training Consent",
        "description": "Stop collecting your prompts for training. Set delete_data to also remove what was already collected.",
        "inputSchema": _schema({"delete_data": {"type": "boolean"}}),
        "annotations": DESTRUCTIVE,
        "method": "DELETE",
        "path": "/api/v1/me/training",
        "query": ("delete_data",),
    },
    {
        "name": "mcprack_list_instances",
        "title": "List My Server Instances",
        "description": (
            "List your private instances of MCP servers (the same server with a different personal configuration)."
        ),
        "inputSchema": _schema({"parent_id": {"type": "integer", "description": "Only instances of this server."}}),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/me/instances",
        "query": ("parent_id",),
    },
    {
        "name": "mcprack_create_instance",
        "title": "Create Server Instance",
        "description": (
            "Create a private instance of a permitted server, e.g. for a second mailbox. short_name (1-12 characters: a-z, 0-9, _) becomes part of the tool prefix. Then configure the returned id with mcprack_get_configuration_schema and mcprack_set_configuration."
        ),
        "inputSchema": _schema({"server_id": {"type": "integer", "description": "MCP server id."}, "short_name": {"type": "string"}, "label": {"type": "string"}, "subscribe": {"type": "boolean"}}, ("server_id", "short_name")),
        "annotations": CREATE,
        "method": "POST",
        "path": "/api/v1/me/servers/{server_id}/instances",
        "body": ("short_name", "label", "subscribe"),
    },
    {
        "name": "mcprack_update_instance",
        "title": "Rename Server Instance",
        "description": (
            "Change the label of your private instance."
        ),
        "inputSchema": _schema({"instance_id": {"type": "integer", "description": "Server id of the instance."}, "label": {"type": "string"}}, ("instance_id", "label")),
        "annotations": CREATE,
        "method": "PATCH",
        "path": "/api/v1/me/instances/{instance_id}",
        "body": ("label",),
    },
    {
        "name": "mcprack_delete_instance",
        "title": "Delete Server Instance",
        "description": (
            "Delete your private instance including its configuration and secrets."
        ),
        "inputSchema": _schema({"instance_id": {"type": "integer", "description": "Server id of the instance."}}, ("instance_id",)),
        "annotations": DESTRUCTIVE,
        "method": "DELETE",
        "path": "/api/v1/me/instances/{instance_id}",
    },
    {
        "name": "mcprack_set_server_icon",
        "title": "Set My Server Icon",
        "description": (
            "Upload your own icon (PNG, JPEG, GIF, WebP or SVG up to 256 KB, base64) shown to you instead of the default one."
        ),
        "inputSchema": _schema({"server_id": {"type": "integer", "description": "MCP server id."}, "data_base64": {"type": "string", "description": "The image file, base64 encoded."}}, ("server_id", "data_base64")),
        "annotations": CREATE,
        "method": "PUT",
        "path": "/api/v1/me/servers/{server_id}/icon",
        "body": ("data_base64",),
    },
    {
        "name": "mcprack_reset_server_icon",
        "title": "Reset My Server Icon",
        "description": (
            "Remove your own icon of a server and use the default one again."
        ),
        "inputSchema": _schema({"server_id": {"type": "integer", "description": "MCP server id."}}, ("server_id",)),
        "annotations": DESTRUCTIVE,
        "method": "DELETE",
        "path": "/api/v1/me/servers/{server_id}/icon",
    },
    {
        "name": "mcprack_get_request_timeout",
        "title": "Get My Request Timeout",
        "description": (
            "How long your requests to a server wait: your own value, the effective one, where it "
            "comes from (user, server, default) and the maximum you may set."
        ),
        "inputSchema": _schema({"server_id": {"type": "integer", "description": "MCP server id."}}, ("server_id",)),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/me/servers/{server_id}/request-timeout",
    },
    {
        "name": "mcprack_set_request_timeout",
        "title": "Set My Request Timeout",
        "description": (
            "Let your own requests to a slow server wait longer (seconds). A call that times out is "
            "not repeated; a value above the maximum is refused."
        ),
        "inputSchema": _schema(
            {
                "server_id": {"type": "integer", "description": "MCP server id."},
                "request_timeout": {"type": "number", "exclusiveMinimum": 0, "description": "Seconds."},
            },
            ("server_id", "request_timeout"),
        ),
        "annotations": ASSIGN,
        "method": "PUT",
        "path": "/api/v1/me/servers/{server_id}/request-timeout",
        "body": ("request_timeout",),
    },
    {
        "name": "mcprack_reset_request_timeout",
        "title": "Reset My Request Timeout",
        "description": "Remove your own request timeout of a server and inherit its value again.",
        "inputSchema": _schema({"server_id": {"type": "integer", "description": "MCP server id."}}, ("server_id",)),
        "annotations": DESTRUCTIVE,
        "method": "DELETE",
        "path": "/api/v1/me/servers/{server_id}/request-timeout",
    },
    {
        "name": "mcprack_admin_list_instances",
        "title": "List All Server Instances",
        "description": (
            "List the private instances of all users."
        ),
        "inputSchema": _schema({"user_id": {"type": "integer"}}),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/admin/instances",
        "query": ("user_id",),
        "admin": True,
    },
    {
        "name": "mcprack_admin_delete_instance",
        "title": "Delete a User's Server Instance",
        "description": (
            "Delete any user's private instance including its configuration."
        ),
        "inputSchema": _schema({"instance_id": {"type": "integer", "description": "Server id of the instance."}}, ("instance_id",)),
        "annotations": DESTRUCTIVE,
        "method": "DELETE",
        "path": "/api/v1/admin/instances/{instance_id}",
        "admin": True,
    },
    {
        "name": "mcprack_subscribe",
        "title": "Subscribe to MCP Server",
        "description": (
            "Add a permitted MCP server to the user's selected servers. A server group URL (such as "
            "the one this tool may be called through) serves only the group's members: also add the "
            "server to the group with mcprack_update_group."
        ),
        "inputSchema": _schema(
            {"server_id": {"type": "integer", "description": "MCP server id."}},
            ("server_id",),
        ),
        "annotations": ASSIGN,
        "method": "POST",
        "path": "/api/v1/me/selections/{server_id}",
    },
    {
        "name": "mcprack_unsubscribe",
        "title": "Unsubscribe from MCP Server",
        "description": "Remove an MCP server from the user's selected servers.",
        "inputSchema": _schema(
            {"server_id": {"type": "integer", "description": "MCP server id."}},
            ("server_id",),
        ),
        "annotations": DESTRUCTIVE,
        "method": "DELETE",
        "path": "/api/v1/me/selections/{server_id}",
    },
    {
        "name": "mcprack_list_groups",
        "title": "List Server Groups",
        "description": (
            "List the server groups you can use. A group is a named set of MCP servers behind one "
            "connector URL (aggregate_url), so it decides which tools a client connected to it sees. "
            "Only groups with editable=true can be changed."
        ),
        "inputSchema": _schema(),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/groups",
    },
    {
        "name": "mcprack_create_group",
        "title": "Create Server Group",
        "description": "Create a private server group from servers you are subscribed to (see mcprack_list_subscriptions).",
        "inputSchema": _schema(
            {
                "name": {"type": "string", "minLength": 1, "maxLength": 100, "description": "Unique name of the group."},
                "server_ids": {
                    "type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": 50,
                    "description": "Ids of the MCP servers in the group.",
                },
            },
            ("name", "server_ids"),
        ),
        "annotations": CREATE,
        "method": "POST",
        "path": "/api/v1/groups",
        "body": ("name", "server_ids"),
    },
    {
        "name": "mcprack_update_group",
        "title": "Update Server Group",
        "description": (
            "Rename a server group or replace its servers. server_ids is the complete new list: to add "
            "a server, send the current server_ids from mcprack_list_groups plus the new id. Servers "
            "left out are removed. The group's URL stays the same; a connected client may have to "
            "refresh its tool list."
        ),
        "inputSchema": _schema(
            {
                "group_id": {"type": "integer", "description": "Server group id."},
                "name": {"type": "string", "minLength": 1, "maxLength": 100, "description": "New name of the group."},
                "server_ids": {
                    "type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": 50,
                    "description": "Complete list of server ids; omit to keep the current servers.",
                },
            },
            ("group_id",),
        ),
        "annotations": DESTRUCTIVE,
        "method": "PUT",
        "path": "/api/v1/groups/{group_id}",
        "body": ("name", "server_ids"),
    },
    {
        "name": "mcprack_delete_group",
        "title": "Delete Server Group",
        "description": "Delete a server group. Clients connected to its URL stop working; the servers and their configuration stay.",
        "inputSchema": _schema(
            {"group_id": {"type": "integer", "description": "Server group id."}},
            ("group_id",),
        ),
        "annotations": DESTRUCTIVE,
        "method": "DELETE",
        "path": "/api/v1/groups/{group_id}",
    },
    {
        "name": "mcprack_request_access",
        "title": "Request Server Access",
        "description": "Ask an administrator to grant access to a denied MCP server.",
        "inputSchema": _schema(
            {"server_id": {"type": "integer", "description": "MCP server id."}},
            ("server_id",),
        ),
        "annotations": ASSIGN,
        "method": "POST",
        "path": "/api/v1/me/access-requests/{server_id}",
    },
    {
        "name": "mcprack_list_access_requests",
        "title": "List Access Requests",
        "description": "List the authenticated user's MCP server access requests.",
        "inputSchema": _schema(),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/me/access-requests",
    },
    {
        "name": "mcprack_get_configuration_schema",
        "title": "Get Configuration Schema",
        "description": (
            "Describe what a server needs before it can work: every configuration key with its "
            "type (string, number, boolean, filepath), whether it is required or sensitive, its "
            "default, allowed choices and an example (placeholder); plus which keys the user has "
            "already set (configured), which required keys still have no value (missing_required) "
            "and whether the server is ready. Never returns values. Ask the user for each "
            "missing_required key (and any optional one they want to change), then store them with "
            "mcprack_set_configuration, listing sensitive keys in secret_keys. A key left out uses "
            "its default. If calls to the server time out, see mcprack_set_request_timeout."
        ),
        "inputSchema": _schema(
            {"server_id": {"type": "integer", "description": "MCP server id."}},
            ("server_id",),
        ),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/servers/{server_id}/configuration-schema",
    },
    {
        "name": "mcprack_get_configuration",
        "title": "Get Server Configuration",
        "description": "List which personal values are configured for a server without returning secret or non-secret values.",
        "inputSchema": _schema(
            {"server_id": {"type": "integer", "description": "MCP server id."}},
            ("server_id",),
        ),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/me/overrides/{server_id}",
    },
    {
        "name": "mcprack_set_configuration",
        "title": "Set Server Configuration",
        "description": (
            "Replace the authenticated user's complete configuration for one MCP server. Values "
            "are checked against the types and choices from mcprack_get_configuration_schema."
        ),
        "inputSchema": _schema(
            {
                "server_id": {"type": "integer", "description": "MCP server id."},
                "env": {
                    "type": "object",
                    "additionalProperties": {"type": ["string", "number", "boolean", "null"]},
                    "description": "Complete key/value configuration. Omitted keys are removed.",
                },
                "secret_keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Keys whose values must be stored as secrets.",
                },
            },
            ("server_id", "env"),
        ),
        "annotations": DESTRUCTIVE,
        "method": "PUT",
        "path": "/api/v1/me/overrides/{server_id}",
        "body": ("env", "secret_keys"),
    },
    {
        "name": "mcprack_reset_configuration",
        "title": "Reset Server Configuration",
        "description": "Delete the user's overrides for a server and restore administrator defaults.",
        "inputSchema": _schema(
            {"server_id": {"type": "integer", "description": "MCP server id."}},
            ("server_id",),
        ),
        "annotations": DESTRUCTIVE,
        "method": "DELETE",
        "path": "/api/v1/me/overrides/{server_id}",
    },
    {
        "name": "mcprack_get_client_config",
        "title": "Get Client Configuration",
        "description": "Generate client configuration for the user's selected MCP servers; the result may contain an access URL.",
        "inputSchema": _schema(
            {
                "client": {
                    "type": "string",
                    "description": "Client format, for example cline (recommended), claude, claude-code, codex, hermes, omp, opencode, cursor, vscode, or copilot.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["servers"],
                    "description": "Config mode. Per-server URLs only (the catch-all aggregate URL was removed; use server groups for a single URL).", 
                },
                "auth": {
                    "type": "string",
                    "enum": ["oauth", "token"],
                    "description": "Optional authentication mode for the generated config.",
                },
            },
            ("client",),
        ),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/me/config/{client}",
        "query": ("mode", "auth"),
    },
    {
        "name": "mcprack_get_recommended_agent",
        "title": "Get Recommended Agent",
        "description": "Which AI agent client this mcprack recommends (default Cline CLI) and which LLM endpoint and model it should use.",
        "inputSchema": _schema({}),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/me/agent",
    },
    {
        "name": "mcprack_get_llm_usage",
        "title": "Get LLM Usage",
        "description": "The authenticated user's LLM usage: calls, prompt/cached/completion tokens and cost in USD for a month or date range.",
        "inputSchema": _schema(
            {
                "month": {"type": "string", "pattern": "^\\d{4}-\\d{2}$", "description": "Month YYYY-MM; default the current month."},
                "from": {"type": "string", "format": "date", "description": "First day YYYY-MM-DD (overrides month)."},
                "to": {"type": "string", "format": "date", "description": "Day YYYY-MM-DD the range ends before (exclusive)."},
                "group_by": {"type": "string", "enum": ["model", "client", "day", "month"], "description": "How to group the rows; default model."},
            }
        ),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/me/llm/usage",
        "query": ("month", "from", "to", "group_by"),
    },
    {
        "name": "mcprack_admin_get_llm_usage",
        "title": "Get All Users LLM Usage",
        "description": "LLM usage of all users (billing basis), grouped by user by default; user_id narrows to one user.",
        "inputSchema": _schema(
            {
                "month": {"type": "string", "pattern": "^\\d{4}-\\d{2}$", "description": "Month YYYY-MM; default the current month."},
                "from": {"type": "string", "format": "date", "description": "First day YYYY-MM-DD (overrides month)."},
                "to": {"type": "string", "format": "date", "description": "Day YYYY-MM-DD the range ends before (exclusive)."},
                "group_by": {"type": "string", "enum": ["user", "model", "client", "day", "month", "backend"], "description": "How to group the rows; default user."},
                "user_id": {"type": "integer", "minimum": 1, "description": "Only this user."},
            }
        ),
        "annotations": READ_ONLY,
        "admin": True,
        "method": "GET",
        "path": "/api/v1/admin/llm/usage",
        "query": ("month", "from", "to", "group_by", "user_id"),
    },
    {
        "name": "mcprack_admin_list_servers",
        "title": "List Admin Servers",
        "description": "List all registered MCP servers and their operational settings.",
        "inputSchema": _schema(
            {
                "page": {"type": "integer", "minimum": 1},
                "per_page": {"type": "integer", "minimum": 1, "maximum": 200},
                "include_health": {"type": "boolean"},
            }
        ),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/admin/servers",
        "admin": True,
        "query": ("page", "per_page", "include_health"),
    },
    {
        "name": "mcprack_admin_get_server",
        "title": "Get Admin Server",
        "description": "Get one MCP server's operational settings without revealing secrets.",
        "inputSchema": _schema(
            {"server_id": {"type": "integer", "description": "MCP server id."}},
            ("server_id",),
        ),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/admin/servers/{server_id}",
        "admin": True,
    },
    {
        "name": "mcprack_admin_create_server",
        "title": "Create MCP Server",
        "description": "Register an MCP server, including the command or endpoint that mcprack will execute or relay.",
        "inputSchema": _schema(
            {
                "name": {"type": "string"},
                "label": {"type": "string"},
                "description": {"type": "string"},
                "transport": {"type": "string", "enum": ["stdio", "http", "sse"]},
                "command": {"type": ["string", "null"]},
                "args": {"type": "array", "items": {"type": "string"}},
                "url": {"type": ["string", "null"]},
                "enabled": {"type": "boolean"},
                "allow_user_override": {"type": "boolean"},
                "category": {"type": ["string", "null"]},
                "env": {"type": "object", "additionalProperties": True},
                "secrets": {"type": "object", "additionalProperties": True},
                "request_timeout": {
                    "type": ["number", "null"],
                    "exclusiveMinimum": 0,
                    "description": "Seconds a request to this server waits; null = deployment default.",
                },
            },
            ("name", "transport"),
        ),
        "annotations": DESTRUCTIVE,
        "method": "POST",
        "path": "/api/v1/admin/servers",
        "admin": True,
        "body": (
            "name", "label", "description", "transport", "command", "args",
            "url", "enabled", "allow_user_override", "category", "env", "secrets",
            "request_timeout",
        ),
    },
    {
        "name": "mcprack_admin_update_server",
        "title": "Update MCP Server",
        "description": "Change an existing MCP server's executable, endpoint, environment, or availability.",
        "inputSchema": _schema(
            {
                "server_id": {"type": "integer"},
                "label": {"type": "string"},
                "description": {"type": ["string", "null"]},
                "transport": {"type": "string", "enum": ["stdio", "http", "sse"]},
                "command": {"type": ["string", "null"]},
                "args": {"type": "array", "items": {"type": "string"}},
                "url": {"type": ["string", "null"]},
                "enabled": {"type": "boolean"},
                "allow_user_override": {"type": "boolean"},
                "category": {"type": ["string", "null"]},
                "env": {"type": "object", "additionalProperties": True},
                "secrets": {"type": "object", "additionalProperties": True},
                "tool_prefix": {
                    "type": "string",
                    "description": "Aggregate tool prefix; changing it renames every tool of the server for all clients.",
                },
                "request_timeout": {
                    "type": ["number", "null"],
                    "exclusiveMinimum": 0,
                    "description": "Seconds a request to this server waits; null = deployment default.",
                },
            },
            ("server_id",),
        ),
        "annotations": DESTRUCTIVE,
        "method": "PUT",
        "path": "/api/v1/admin/servers/{server_id}",
        "admin": True,
        "body": (
            "label", "description", "transport", "command", "args", "url",
            "enabled", "allow_user_override", "category", "env", "secrets", "tool_prefix",
            "request_timeout",
        ),
    },
    {
        "name": "mcprack_admin_delete_server",
        "title": "Delete MCP Server",
        "description": "Delete a registered MCP server and stop its per-user proxy instances.",
        "inputSchema": _schema(
            {"server_id": {"type": "integer", "description": "MCP server id."}},
            ("server_id",),
        ),
        "annotations": DESTRUCTIVE,
        "method": "DELETE",
        "path": "/api/v1/admin/servers/{server_id}",
        "admin": True,
    },
    {
        "name": "mcprack_admin_list_access_requests",
        "title": "List Access Requests",
        "description": "List pending or resolved MCP server access requests.",
        "inputSchema": _schema(
            {
                "status": {
                    "type": "string",
                    "enum": ["pending", "approved", "denied", "all"],
                },
                "page": {"type": "integer", "minimum": 1},
                "per_page": {"type": "integer", "minimum": 1, "maximum": 200},
            }
        ),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/admin/access-requests",
        "admin": True,
        "query": ("status", "page", "per_page"),
    },
    {
        "name": "mcprack_admin_resolve_access_request",
        "title": "Resolve Access Request",
        "description": "Approve or deny a user's request for MCP server access; approval changes the user's ACL.",
        "inputSchema": _schema(
            {
                "user_id": {"type": "integer"},
                "server_id": {"type": "integer"},
                "decision": {"type": "string", "enum": ["approve", "deny"]},
            },
            ("user_id", "server_id", "decision"),
        ),
        "annotations": ASSIGN,
        "method": "POST",
        "path": "/api/v1/admin/access-requests/{user_id}/{server_id}/{decision}",
        "admin": True,
    },
    {
        "name": "mcprack_admin_list_users",
        "title": "List Users",
        "description": "List mcprack users and profile state.",
        "inputSchema": _schema(
            {
                "page": {"type": "integer", "minimum": 1},
                "per_page": {"type": "integer", "minimum": 1, "maximum": 200},
            }
        ),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/admin/users",
        "admin": True,
        "query": ("page", "per_page"),
    },
    {
        "name": "mcprack_admin_create_user",
        "title": "Create User",
        "description": "Create a local mcprack user account with the requested role.",
        "inputSchema": _schema(
            {
                "username": {"type": "string", "minLength": 1},
                "password": {"type": "string", "minLength": 1},
                "email": {"type": "string"},
                "is_admin": {"type": "boolean"},
            },
            ("username", "password"),
        ),
        "annotations": DESTRUCTIVE,
        "method": "POST",
        "path": "/api/v1/admin/users",
        "admin": True,
        "body": ("username", "password", "email", "is_admin"),
    },
    {
        "name": "mcprack_admin_get_user",
        "title": "Get User",
        "description": "Get one user's profile, permissions, and MCP configuration metadata.",
        "inputSchema": _schema(
            {"user_id": {"type": "integer"}},
            ("user_id",),
        ),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/admin/users/{user_id}",
        "admin": True,
    },
    {
        "name": "mcprack_admin_update_user",
        "title": "Update User",
        "description": "Change a user's active/admin state, password, or server permissions.",
        "inputSchema": _schema(
            {
                "user_id": {"type": "integer"},
                "is_admin": {"type": "boolean"},
                "is_active": {"type": "boolean"},
                "password": {"type": "string"},
                "permissions": {"type": "object", "additionalProperties": {"type": "boolean"}},
            },
            ("user_id",),
        ),
        "annotations": DESTRUCTIVE,
        "method": "PUT",
        "path": "/api/v1/admin/users/{user_id}",
        "admin": True,
        "body": ("is_admin", "is_active", "password", "permissions"),
    },
    {
        "name": "mcprack_admin_delete_user",
        "title": "Delete User",
        "description": "Permanently delete a mcprack user and stop their running MCP servers.",
        "inputSchema": _schema(
            {"user_id": {"type": "integer"}},
            ("user_id",),
        ),
        "annotations": DESTRUCTIVE,
        "method": "DELETE",
        "path": "/api/v1/admin/users/{user_id}",
        "admin": True,
    },
    {
        "name": "mcprack_admin_revoke_user_tokens",
        "title": "Revoke User Tokens",
        "description": "Revoke a user's proxy, API, and OAuth tokens and stop their MCP servers.",
        "inputSchema": _schema(
            {"user_id": {"type": "integer"}},
            ("user_id",),
        ),
        "annotations": DESTRUCTIVE,
        "method": "POST",
        "path": "/api/v1/admin/users/{user_id}/revoke-tokens",
        "admin": True,
    },
    {
        "name": "mcprack_admin_reset_user_mfa",
        "title": "Reset User Two-Factor Authentication",
        "description": "Disable a user's two-factor authentication and end all their sessions.",
        "inputSchema": _schema(
            {"user_id": {"type": "integer"}},
            ("user_id",),
        ),
        "annotations": DESTRUCTIVE,
        "method": "POST",
        "path": "/api/v1/admin/users/{user_id}/mfa-reset",
        "admin": True,
    },
    {
        "name": "mcprack_admin_set_user_subscriptions",
        "title": "Set User Subscriptions",
        "description": "Replace a user's selected server ids, restricted to servers that user may use.",
        "inputSchema": _schema(
            {
                "user_id": {"type": "integer"},
                "server_ids": {"type": "array", "items": {"type": "integer"}},
            },
            ("user_id", "server_ids"),
        ),
        "annotations": DESTRUCTIVE,
        "method": "PUT",
        "path": "/api/v1/admin/users/{user_id}/selections",
        "admin": True,
        "body": ("server_ids",),
    },
    {
        "name": "mcprack_admin_get_user_subscriptions",
        "title": "Get User Subscriptions",
        "description": "List another user's selected server ids.",
        "inputSchema": _schema(
            {"user_id": {"type": "integer"}},
            ("user_id",),
        ),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/admin/users/{user_id}/selections",
        "admin": True,
    },
    {
        "name": "mcprack_admin_get_user_configuration",
        "title": "Get User Server Configuration",
        "description": "List a user's configured keys for one server without revealing values.",
        "inputSchema": _schema(
            {"user_id": {"type": "integer"}, "server_id": {"type": "integer"}},
            ("user_id", "server_id"),
        ),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/admin/users/{user_id}/overrides/{server_id}",
        "admin": True,
    },
    {
        "name": "mcprack_admin_set_user_configuration",
        "title": "Set User Server Configuration",
        "description": "Replace a user's complete personal configuration for one server.",
        "inputSchema": _schema(
            {
                "user_id": {"type": "integer"},
                "server_id": {"type": "integer"},
                "env": {"type": "object", "additionalProperties": True},
                "secret_keys": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
            ("user_id", "server_id", "env"),
        ),
        "annotations": DESTRUCTIVE,
        "method": "PUT",
        "path": "/api/v1/admin/users/{user_id}/overrides/{server_id}",
        "admin": True,
        "body": ("env", "secret_keys"),
    },
    {
        "name": "mcprack_admin_reset_user_configuration",
        "title": "Reset User Server Configuration",
        "description": "Delete a user's overrides for one server and restore administrator defaults.",
        "inputSchema": _schema(
            {"user_id": {"type": "integer"}, "server_id": {"type": "integer"}},
            ("user_id", "server_id"),
        ),
        "annotations": DESTRUCTIVE,
        "method": "DELETE",
        "path": "/api/v1/admin/users/{user_id}/overrides/{server_id}",
        "admin": True,
    },
    {
        "name": "mcprack_admin_get_user_client_config",
        "title": "Get User Client Configuration",
        "description": "Generate client configuration for another user's selected MCP servers.",
        "inputSchema": _schema(
            {
                "user_id": {"type": "integer"},
                "client": {"type": "string"},
                "mode": {"type": "string", "enum": ["servers"]},
                "auth": {"type": "string", "enum": ["oauth", "token"]},
            },
            ("user_id", "client"),
        ),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/admin/users/{user_id}/config/{client}",
        "admin": True,
        "query": ("mode", "auth"),
    },
    {
        "name": "mcprack_admin_list_templates",
        "title": "List Configuration Templates",
        "description": "List administrator-defined server permission and selection templates.",
        "inputSchema": _schema(),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/admin/templates",
        "admin": True,
    },
    {
        "name": "mcprack_admin_get_template",
        "title": "Get Configuration Template",
        "description": "Get one permission and selection template.",
        "inputSchema": _schema(
            {"template_id": {"type": "integer"}},
            ("template_id",),
        ),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/admin/templates/{template_id}",
        "admin": True,
    },
    {
        "name": "mcprack_admin_create_template",
        "title": "Create Configuration Template",
        "description": "Create a reusable permission and selection template.",
        "inputSchema": _schema(
            {
                "name": {"type": "string", "minLength": 1},
                "label": {"type": "string"},
                "description": {"type": ["string", "null"]},
                "servers": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "server_id": {"type": "integer"},
                            "is_allowed": {"type": "boolean"},
                            "is_selected": {"type": "boolean"},
                        },
                        "required": ["server_id", "is_allowed", "is_selected"],
                    },
                },
            },
            ("name", "servers"),
        ),
        "annotations": CREATE,
        "method": "POST",
        "path": "/api/v1/admin/templates",
        "admin": True,
        "body": ("name", "label", "description", "servers"),
    },
    {
        "name": "mcprack_admin_update_template",
        "title": "Update Configuration Template",
        "description": "Replace a permission and selection template's labels or server entries.",
        "inputSchema": _schema(
            {
                "template_id": {"type": "integer"},
                "label": {"type": "string"},
                "description": {"type": ["string", "null"]},
                "servers": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "server_id": {"type": "integer"},
                            "is_allowed": {"type": "boolean"},
                            "is_selected": {"type": "boolean"},
                        },
                        "required": ["server_id", "is_allowed", "is_selected"],
                    },
                },
            },
            ("template_id",),
        ),
        "annotations": DESTRUCTIVE,
        "method": "PUT",
        "path": "/api/v1/admin/templates/{template_id}",
        "admin": True,
        "body": ("label", "description", "servers"),
    },
    {
        "name": "mcprack_admin_delete_template",
        "title": "Delete Configuration Template",
        "description": "Delete an administrator-defined permission and selection template.",
        "inputSchema": _schema(
            {"template_id": {"type": "integer"}},
            ("template_id",),
        ),
        "annotations": DESTRUCTIVE,
        "method": "DELETE",
        "path": "/api/v1/admin/templates/{template_id}",
        "admin": True,
    },
    {
        "name": "mcprack_admin_apply_template",
        "title": "Apply Configuration Template",
        "description": "Apply a server permission and selection template to one user.",
        "inputSchema": _schema(
            {"user_id": {"type": "integer"}, "template_id": {"type": "integer"}},
            ("user_id", "template_id"),
        ),
        "annotations": ASSIGN,
        "method": "POST",
        "path": "/api/v1/admin/users/{user_id}/apply-template",
        "admin": True,
        "body": ("template_id",),
    },
    {
        "name": "mcprack_admin_get_audit_log",
        "title": "Get Audit Log",
        "description": "Read the audit trail of administrative, credential, and configuration activity.",
        "inputSchema": _schema(
            {
                "page": {"type": "integer", "minimum": 1},
                "per_page": {"type": "integer", "minimum": 1, "maximum": 200},
                "user_id": {"type": "integer"},
                "server_id": {"type": "integer"},
                "action": {"type": "string"},
            }
        ),
        "annotations": READ_ONLY,
        "method": "GET",
        "path": "/api/v1/audit-log",
        "admin": True,
        "query": ("page", "per_page", "user_id", "server_id", "action"),
    },
]
TOOLS_BY_NAME = {tool["name"]: tool for tool in TOOLS}


def _bearer_unauthorized():
    base_url = (
        current_app.config.get("PUBLIC_BASE_URL") or request.url_root.rstrip("/")
    ).rstrip("/")
    metadata_url = f"{base_url}/.well-known/oauth-protected-resource/mcp/management"
    response = jsonify(
        {
            "error": {
                "code": "invalid_token",
                "message": "A bearer token with mcprack management scopes is required.",
            },
            "error_description": "A bearer token with mcprack management scopes is required.",
        }
    )
    response.status_code = 401
    response.headers["WWW-Authenticate"] = (
        f'Bearer realm="mcprack", resource_metadata="{metadata_url}", '
        'scope="mcprack:read mcprack:manage"'
    )
    return response


def _authenticate():
    # Force Flask-Login's request loader. Browser cookies are deliberately
    # rejected: this endpoint is an AI-client capability, not ambient web UI
    # state that a cross-site request could exploit.
    if not current_user.is_authenticated or getattr(g, "api_token", None) is None:
        return None
    return current_user


def _public_tool(tool):
    return {
        key: value
        for key, value in tool.items()
        if key
        in ("name", "title", "description", "inputSchema", "annotations")
    }


def _tool_scopes(tool):
    if tool.get("admin"):
        return (
            ("admin:write",)
            if tool["method"] not in ("GET", "HEAD", "OPTIONS")
            else ("admin:read", "admin:write")
        )
    path = tool["path"]
    if path.endswith("/request-timeout"):
        return ("selections:manage",)
    if "/configuration-schema" in path:
        return ("servers:read",)
    if "/overrides/" in path:
        return ("overrides:manage",)
    if ("/instances" in path or path.endswith("/icon")) and tool["method"] != "GET":
        return ("selections:manage",)
    if path.startswith("/api/v1/groups"):
        return ("chat:access", "servers:read" if tool["method"] == "GET" else "selections:manage")
    if "/selections" in path or "/access-requests/" in path and tool["method"] != "GET":
        return ("selections:manage",)
    if "/config/" in path or path == "/api/v1/me/agent":
        return ("config:read",)
    if path == "/api/v1/me" or path == "/api/v1/me/llm/usage":
        return ("profile:read",)
    return ("servers:read",)


def _available_tools(user):
    credential = getattr(g, "api_token", None)
    return [
        _public_tool(tool)
        for tool in TOOLS
        if (not tool.get("admin") or user.is_admin)
        and credential is not None
        and credential.allows_any(_tool_scopes(tool))
    ]


def ensure_catalog_server():
    """Ensure the built-in management MCP server is available as a catalog
    entry. ACL and selection remain fully ordinary; this only registers the
    server kind when OAuth management is enabled."""
    if not current_app.config.get("OAUTH_ENABLED"):
        return None
    server = McpServer.query.filter_by(name=CATALOG_NAME).first()
    if server is not None:
        return server
    from .extensions import db

    server = McpServer(
        name=CATALOG_NAME,
        label="MCPRack Management",
        description="Manage your MCPRack subscriptions and personal server configuration through an AI agent.",
        transport="http",
        url=(current_app.config.get("PUBLIC_BASE_URL") or "http://127.0.0.1:8912").rstrip("/")
        + "/mcp/management",
        allow_user_override=False,
        category="mcprack",
        enabled=True,
    )
    db.session.add(server)
    db.session.commit()
    return server


def _jsonrpc_result(request_id, result):
    return jsonify({"jsonrpc": "2.0", "id": request_id, "result": result})


def _jsonrpc_error(request_id, code, message):
    return jsonify(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": code, "message": message},
        }
    )


def _dispatch_api(tool, arguments, internal_user=None):
    """Run `tool` as a request to the JSON API inside this process.

    A client of the direct endpoint presented a credential the API understands
    (an API token or a management OAuth token), so its Authorization header is
    passed on. A relay request did not - it carries a path token or a
    proxy-only bearer - so the relay names the user it authenticated
    (`internal_user`) and the scopes it granted travel as an InternalGrant.

    The API request gets an application context of its own: flask.g of the
    request being served (the cached login, the credential) must not decide
    who the API sees."""
    from . import audit
    from .api_auth import INTERNAL_GRANT_ENVIRON_KEY, InternalGrant

    path_values = {
        key: value
        for key, value in arguments.items()
        if f"{{{key}}}" in tool["path"]
    }
    try:
        path = tool["path"].format(**path_values)
    except KeyError as exc:
        return 422, {"error": {"code": "invalid_params", "message": f"Missing {exc.args[0]}"}}

    body_keys = tool.get("body", ())
    body = {key: arguments[key] for key in body_keys if key in arguments}
    query = {
        key: ("1" if arguments[key] else "0")
        if key == "include_health"
        else arguments[key]
        for key in tool.get("query", ())
        if key in arguments
    }
    headers = {}
    environ = {"REMOTE_ADDR": request.remote_addr or "127.0.0.1"}
    if internal_user is not None:
        environ[INTERNAL_GRANT_ENVIRON_KEY] = InternalGrant(
            internal_user.id, g.api_token
        )
    else:
        headers["Authorization"] = request.headers.get("Authorization", "")
    request_id = audit.current_request_id()
    app = current_app._get_current_object()
    with app.app_context():
        # one audit trail for the tool call and what it did
        g.mcprack_audit_request_id = request_id
        with app.test_client() as client:
            response = client.open(
                path,
                method=tool["method"],
                headers=headers,
                json=body if body else None,
                query_string=query,
                environ_base=environ,
            )
            payload = response.get_json(silent=True)
            if payload is None:
                payload = {
                    "data": None,
                    "status": response.status,
                }
            return response.status_code, payload


def _call_tool(user, name, arguments, internal=False):
    tool = TOOLS_BY_NAME.get(name)
    if tool is None:
        raise ValueError(f"Unknown tool: {name}")
    if tool.get("admin") and not user.is_admin:
        raise PermissionError("Administrator privileges are required")
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    credential = getattr(g, "api_token", None)
    if credential is None or not credential.allows_any(_tool_scopes(tool)):
        raise PermissionError("The bearer token lacks the scope required for this tool")
    errors = sorted(
        Draft202012Validator(tool["inputSchema"]).iter_errors(arguments),
        key=lambda error: list(error.path),
    )
    if errors:
        location = ".".join(str(part) for part in errors[0].absolute_path)
        suffix = f" at {location}" if location else ""
        raise ValueError(
            f"Invalid arguments{suffix}: failed '{errors[0].validator}' validation"
        )

    status, payload = _dispatch_api(
        tool, arguments, internal_user=user if internal else None
    )
    body = {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False, sort_keys=True),
            }
        ],
        "isError": status >= 400,
    }
    if status < 400:
        body["structuredContent"] = payload
    return body


def _handle_message(user, message, internal=False):
    request_id = message.get("id")
    method = message.get("method")
    if method == "initialize":
        return _jsonrpc_result(
            request_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {
                    "name": CATALOG_NAME,
                    "version": get_version(),
                },
                "instructions": (
                    "Manage only the authenticated user's mcprack subscription and "
                    "configuration. Ask for confirmation before destructive tools."
                ),
            },
        )
    if method == "notifications/initialized":
        return Response(status=202)
    if method == "ping":
        return _jsonrpc_result(request_id, {})
    if method == "tools/list":
        return _jsonrpc_result(request_id, {"tools": _available_tools(user)})
    if method == "tools/call":
        params = message.get("params") or {}
        try:
            result = _call_tool(
                user,
                params.get("name"),
                params.get("arguments") or {},
                internal=internal,
            )
        except PermissionError as exc:
            return _jsonrpc_error(request_id, -32602, str(exc))
        except ValueError as exc:
            return _jsonrpc_error(request_id, -32602, str(exc))
        return _jsonrpc_result(request_id, result)
    if request_id is None:
        return Response(status=202)
    return _jsonrpc_error(request_id, -32601, f"Method not found: {method}")


def relay_selected_server(user):
    """Serve the built-in management server through the ordinary per-user
    catalog relay. The caller already enforced enabled/permission/selection.

    The relay credential says who the user is, not what they may manage, so
    the scopes are granted here: the user's own, and the administrative ones
    for an administrator - unless a second factor is required of them and
    they have none, the same rule that keeps them out of the admin API."""
    from . import mfa
    from .api_auth import OAuthApiGrant
    from .auth import mfa_mandatory
    from .models import (
        OAUTH_ADMIN_READ_SCOPE,
        OAUTH_ADMIN_WRITE_SCOPE,
        OAUTH_MANAGE_SCOPE,
        OAUTH_READ_SCOPE,
    )

    scopes = {OAUTH_READ_SCOPE, OAUTH_MANAGE_SCOPE}
    administrative = user.is_admin and (
        mfa.is_enabled(user) or not mfa_mandatory(user)
    )
    if administrative:
        scopes.update({OAUTH_ADMIN_READ_SCOPE, OAUTH_ADMIN_WRITE_SCOPE})
    g.api_token = OAuthApiGrant(scopes)
    if request.method == "DELETE":
        return Response(status=204)
    if request.method != "POST":
        return Response(status=405, headers={"Allow": "POST, DELETE"})
    message = request.get_json(silent=True)
    if not isinstance(message, dict):
        return _jsonrpc_error(None, -32700, "Invalid JSON"), 400
    return _handle_message(user, message, internal=True)


@bp.route("/mcp/management", methods=["POST", "DELETE", "OPTIONS"])
def endpoint():
    if request.method == "OPTIONS":
        return Response(status=204)
    if request.method == "DELETE":
        user = _authenticate()
        if user is None:
            return _bearer_unauthorized()
        return Response(status=204)

    user = _authenticate()
    if user is None:
        return _bearer_unauthorized()
    message = request.get_json(silent=True)
    if not isinstance(message, dict):
        return _jsonrpc_error(None, -32700, "Invalid JSON"), 400

    return _handle_message(user, message)


csrf.exempt(endpoint)
