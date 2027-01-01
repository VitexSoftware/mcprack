"""Pure, framework-free renderers for MCP client config files.

Callers pass a list of plain dicts (already resolved — enabled-filtering and
Vaultwarden secret resolution both happen upstream in catalog.py) shaped as:

    {
        "name": str,
        "transport": "stdio" | "http" | "sse",  # how the server is actually run
        "command": str | None,          # stdio — only used as a fallback, see below
        "args": list[str],              # stdio
        "url": str | None,              # network endpoint, if one exists
        "auth_header_name": str | None, # network
        "auth_env_key": str | None,     # network — which key in `env` holds the token
        "env": dict[str, str],          # merged default+override values
    }

`transport` records how the underlying MCP server communicates, but that's an
implementation detail of the admin's deployment — it does not by itself
determine what a remote user gets. Both stdio-implemented and natively
network-native servers are meant to be reachable over the network the same
way (e.g. a stdio server proxied via mcp_rack's fastmcp proxy is just as
network-accessible as one that speaks HTTP directly). So: whenever `url` is
set, every entry — regardless of `transport` — is rendered as a network
entry. Only a server with no `url` at all (a stdio tool meant to be spawned
directly on the user's own machine, with nothing proxying it) falls back to
a local stdio spawn command.

No Flask, DB, or Vaultwarden imports here — keeps this trivially unit-testable.
"""

_NETWORK_TYPES = {"http", "sse"}


def _normalized_url(value):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.lower() in {"none", "null"}:
        return None
    return text


def _stdio_entry(server, include_type):
    entry = {}
    if include_type:
        entry["type"] = "stdio"
    entry["command"] = server["command"]
    entry["args"] = server.get("args") or []
    env = server.get("env") or {}
    if env:
        entry["env"] = env
    return entry


def _network_entry(server):
    url = _normalized_url(server.get("url"))
    network_type = server["transport"] if server["transport"] in _NETWORK_TYPES else "http"
    entry = {
        "type": network_type,
        "url": url,
    }
    header_name = server.get("auth_header_name")
    auth_key = server.get("auth_env_key")
    env = server.get("env") or {}
    if header_name and auth_key and auth_key in env:
        entry["headers"] = {header_name: env[auth_key]}
    return entry


def _render(servers, include_stdio_type):
    """Render servers as client config entries.

    Every server is expected to carry a `url` by the time it reaches this
    module — callers resolve per-user proxy URLs for stdio-implemented
    servers upstream (see catalog.py). A server with no url at all falls
    back to a local stdio spawn entry, purely as a defensive default for
    direct/test use of this module.
    """
    result = {}
    for server in servers:
        if _normalized_url(server.get("url")):
            result[server["name"]] = _network_entry(server)
        else:
            result[server["name"]] = _stdio_entry(server, include_stdio_type)
    return result


def render_claude_config(servers):
    return {"mcpServers": _render(servers, include_stdio_type=True)}


def render_vibe_config(servers):
    """Mistral Vibe config format: mcpServers with network entries.
    Vibe uses the same structure as Claude Desktop - a list of server
    definitions under mcpServers key."""
    return {"mcpServers": _render(servers, include_stdio_type=False)}


# The environment variable a Claude Code configuration reads the credential
# from. Claude Code reads credential-looking names (ANTHROPIC_API_KEY,
# NPM_TOKEN, HTTPS_PROXY, ...) as empty inside the url/headers of a remote
# server, so this one is deliberately our own.
CLAUDE_CODE_TOKEN_VARIABLE = "MCPRACK_TOKEN"


def render_claude_code_config(servers, header=True):
    """A Claude Code `.mcp.json`: remote HTTP servers whose URL carries NO
    secret. With `header` the credential is `Authorization: Bearer
    ${MCPRACK_TOKEN}`, expanded by Claude Code from the environment - the file
    can be committed. Without it (OAuth) Claude Code runs the login itself."""
    result = {}
    for server in servers:
        entry = {"type": "http", "url": _normalized_url(server.get("url"))}
        if header:
            entry["headers"] = {"Authorization": f"Bearer ${{{CLAUDE_CODE_TOKEN_VARIABLE}}}"}
        result[server["name"]] = entry
    return {"mcpServers": result}


def render_omp_config(servers, header=True):
    """oh-my-pi's `~/.omp/agent/mcp.json`. Same shape as Claude Code's: omp
    expands `${MCPRACK_TOKEN}` (from its own .env too), and without the header
    (OAuth) the user runs `/mcp reauth <name>`."""
    return render_claude_code_config(servers, header=header)


_POWERSHELL_QUOTES = "'\u2018\u2019\u201a\u201b"


def shell_quote(value, shell="bash"):
    """One word for bash, or for PowerShell: a single-quoted string, where
    every character PowerShell reads as a single quote is doubled."""
    if shell != "powershell":
        import shlex

        return shlex.quote(value)
    for quote in _POWERSHELL_QUOTES:
        value = value.replace(quote, quote * 2)
    return f"'{value}'"


def env_reference(name, shell="bash"):
    return f"$env:{name}" if shell == "powershell" else f"${name}"


def claude_code_commands(servers, header=True, scope="user", shell="bash"):
    """`claude mcp add` command lines equivalent to the `.mcp.json`. Every
    value is shell-quoted; the header is double-quoted so the user's own shell
    expands $MCPRACK_TOKEN when they run it."""
    lines = []
    for server in servers:
        command = [
            "claude", "mcp", "add", "--transport", "http", "--scope", scope,
            shell_quote(server["name"], shell), shell_quote(server["url"], shell),
        ]
        line = " ".join(command)
        if header:
            line += f' --header "Authorization: Bearer {env_reference(CLAUDE_CODE_TOKEN_VARIABLE, shell)}"'
        lines.append(line)
    return lines


def render_copilot_config(servers):
    return {"servers": _render(servers, include_stdio_type=False)}


def render_cline_config(servers):
    """Cline CLI's `~/.cline/data/settings/cline_mcp_settings.json`.

    Cline (3.0.x) does not expand `${VAR}` in a remote server's url or headers
    - verified - so the entry carries a URL that authenticates on its own
    (the per-user path token, or the tokenless URL when OAuth is on)."""
    result = {}
    for server in servers:
        result[server["name"]] = {
            "type": "streamableHttp",
            "url": _normalized_url(server.get("url")),
            "disabled": bool(server.get("disabled")),
        }
    return {"mcpServers": result}


def cline_model_info(llm):
    """The `~/.cline/data/settings/models.json` content for the advertised
    models: context budget and price (what Cline shows instead of $0.00).
    Mirrors mcprack-sync-cline, so a hand-made setup gets the same file."""
    if not llm:
        return None
    def entry(model):
        wanted = {}
        window = model.get("context_window")
        if window:
            wanted["contextWindow"] = window
        for key, name in (("max_input_tokens", "maxInputTokens"), ("max_output_tokens", "maxTokens")):
            if model.get(key):
                wanted[name] = model[key]
        price = model.get("pricing")
        if price:
            wanted["pricing"] = {k: float(price.get(k) or 0) for k in ("input", "output", "cacheRead", "cacheWrite")}
        return wanted

    models = {}
    for model in llm.get("models") or []:
        if entry(model):
            models[model.get("id") or model.get("alias")] = entry(model)
    if llm.get("model") not in models and entry(llm):
        models[llm["model"]] = entry(llm)
    if not models:
        return None
    return {"version": 1, "providers": {llm["provider"]: {"models": models}}}


def cline_commands(servers, llm=None, thinking=None, shell="bash"):
    """`cline mcp add` lines equivalent to render_cline_config, plus one
    `cline auth` line for the advertised LLM (see recommended_llm). Every value
    is shell-quoted. A real API key is never printed: it is left as
    "$MCPRACK_LLM_KEY" for the user's shell to expand."""
    lines = [
        " ".join(
            ["cline", "mcp", "add", shell_quote(server["name"], shell), shell_quote(server["url"], shell),
             "--transport", "streamableHttp", "--yes"]
        )
        for server in servers
    ]
    if llm and llm.get("base_url") and llm.get("model"):
        key = llm.get("api_key") or ("" if llm.get("gateway") else "none")
        # The gateway has no shared key - never "none": each user mints a personal one
        # (/account/llm) and exports it as MCPRACK_LLM_KEY.
        key_arg = shell_quote(key, shell) if key == "none" else f'"{env_reference("MCPRACK_LLM_KEY", shell)}"'
        if llm.get("gateway"):
            assign = "$env:MCPRACK_LLM_KEY = " if shell == "powershell" else "export MCPRACK_LLM_KEY="
            lines.append(f"# {assign}<your personal key from /account/llm> first")
        lines.append(
            " ".join(
                ["cline", "auth", "-p", shell_quote(llm["provider"], shell), "-b", shell_quote(llm["base_url"], shell),
                 "-m", shell_quote(llm["model"], shell), "-k", key_arg]
            )
        )
    if thinking:
        lines.append(f"# reasoning: cline --thinking {shell_quote(thinking, shell)}")
    return lines


LLM_KEY_VARIABLE = "MCPRACK_LLM_KEY"
# Agents the /account/llm page can print a ready setup for. `id` is also the
# `client` label of the minted key (llm:<id>@<host>) in the usage ledger.
LLM_CLIENTS = (
    ("cline", "Cline"),
    ("opencode", "OpenCode"),
    ("hermes", "Hermes Agent"),
    ("other", "Other (OpenAI-compatible)"),
)


def llm_client_label(client):
    return dict(LLM_CLIENTS).get(client)


def _opencode_models(llm):
    models = {}
    for model in llm.get("models") or [{"id": llm["model"], **llm}]:
        entry = {"name": model.get("name") or model["id"]}
        limit = {}
        if model.get("context_window"):
            limit["context"] = model["context_window"]
        if model.get("max_output_tokens"):
            limit["output"] = model["max_output_tokens"]
        if limit:
            entry["limit"] = limit
        models[model["id"]] = entry
    return models


# OpenCode (opencode.ai) substitutes `{env:VAR}` anywhere in its config, so -
# like Claude Code and Hermes - its file carries no credential and `opencode`
# is a BEARER_CLIENT (see catalog.py).
OPENCODE_SCHEMA = "https://opencode.ai/config.json"
OPENCODE_TOKEN_VARIABLE = "MCPRACK_TOKEN"


def render_opencode_config(servers, header=True):
    """An OpenCode `opencode.json`: remote servers under the `mcp` key whose URL
    carries NO secret. With `header` the credential is `Authorization: Bearer
    {env:MCPRACK_TOKEN}`. Without it (OAuth) the user runs
    `opencode mcp auth <name>`."""
    result = {}
    for server in servers:
        entry = {
            "type": "remote",
            "url": _normalized_url(server.get("url")),
            "enabled": not server.get("disabled"),
        }
        if header:
            entry["headers"] = {"Authorization": f"Bearer {{env:{OPENCODE_TOKEN_VARIABLE}}}"}
        result[server["name"]] = entry
    return {"$schema": OPENCODE_SCHEMA, "mcp": result}


def opencode_llm_config(llm):
    """The LLM part of opencode.json for the advertised LLM: a `provider.mcprack`
    entry and the default `model`. The key is only referenced
    (`{env:MCPRACK_LLM_KEY}`), except a shared "none". None without an LLM."""
    if not llm or not llm.get("base_url") or not llm.get("model"):
        return None
    needs_key = bool(llm.get("gateway")) or llm.get("api_key") not in (None, "", "none")
    return {
        "provider": {"mcprack": {
            "npm": "@ai-sdk/openai-compatible",
            "name": "mcprack",
            "options": {"baseURL": llm["base_url"],
                        "apiKey": f"{{env:{LLM_KEY_VARIABLE}}}" if needs_key else "none",
                        "headers": {"X-MCPRack-Client": "opencode"}},
            "models": _opencode_models(llm),
        }},
        "model": f"mcprack/{llm['model']}",
    }


def llm_client_setup(client, llm, key=None, shell="bash"):
    """What a user of agent `client` has to do to use the advertised gateway
    LLM: a list of steps, each {title, language, content}. The key is only ever
    exported as MCPRACK_LLM_KEY (a shell line, `key` filled in when just minted);
    config files reference the variable, so they hold no secret. [] when no LLM
    is advertised or the client is unknown. `shell` "powershell" gives the
    commands and file locations for Windows."""
    import json
    import shlex

    if not llm or not llm.get("base_url") or not llm.get("model") or llm_client_label(client) is None:
        return []
    shown = shlex.quote(key) if key else "<your-key>"
    windows = shell == "powershell"
    key_ref = env_reference(LLM_KEY_VARIABLE, shell)
    export = (f"$env:{LLM_KEY_VARIABLE} = {shell_quote(key or '<your-key>', shell)}" if windows
              else f"export {LLM_KEY_VARIABLE}={shown}")
    steps = [{"title": "Key", "language": shell, "content": export}]
    base, model = llm["base_url"], llm["model"]
    if client == "cline":
        steps.append({"title": "Cline", "language": shell, "content":
                      f'cline auth -p {shell_quote(llm["provider"], shell)} -b {shell_quote(base, shell)} '
                      f'-m {shell_quote(model, shell)} -k "{key_ref}"'})
        info = cline_model_info(llm)
        if info:
            steps.append({"title": (r"%USERPROFILE%\.cline\data\settings\models.json" if windows
                                    else "~/.cline/data/settings/models.json"), "language": "json",
                          "content": json.dumps(info, indent=2)})
    elif client == "opencode":
        config = {"$schema": OPENCODE_SCHEMA, **opencode_llm_config(llm)}
        steps.append({"title": (r"%USERPROFILE%\.config\opencode\opencode.json" if windows
                                else "~/.config/opencode/opencode.json"), "language": "json",
                      "content": json.dumps(config, indent=2)})
    elif client == "hermes":
        text = hermes_llm_yaml(llm)
        if text:
            steps.append({"title": r"%LOCALAPPDATA%\hermes\config.yaml" if windows else "~/.hermes/config.yaml",
                          "language": "yaml", "content": text})
        steps.append({"title": r"%LOCALAPPDATA%\hermes\.env" if windows else "~/.hermes/.env", "language": "bash",
                      "content": f"{LLM_KEY_VARIABLE}={shown}"})
    else:
        if windows:
            content = (f"$env:OPENAI_BASE_URL = {shell_quote(base, shell)}\n"
                       f"$env:OPENAI_API_KEY = {key_ref}\n"
                       f'curl.exe -s -H "Authorization: Bearer {key_ref}" {shell_quote(base + "/models", shell)}')
        else:
            content = (f'export OPENAI_BASE_URL={shlex.quote(base)}\n'
                       f'export OPENAI_API_KEY="${LLM_KEY_VARIABLE}"\n'
                       f'curl -s -H "Authorization: Bearer ${LLM_KEY_VARIABLE}" {shlex.quote(base)}/models')
        steps.append({"title": "OpenAI-compatible", "language": shell, "content": content})
    return steps


# Hermes Agent (NousResearch) reads its secrets from ~/.hermes/.env and expands
# `${VAR}` in a remote MCP server's url/headers, so - like Claude Code - its file
# carries no credential and `hermes` is a BEARER_CLIENT (see catalog.py).
HERMES_TOKEN_VARIABLE = "MCPRACK_TOKEN"
HERMES_LLM_VARIABLE = "MCPRACK_LLM_KEY"
HERMES_PROVIDER = "mcprack"


def render_hermes_config(servers, header=True):
    """The `mcp_servers` block of Hermes' `~/.hermes/config.yaml`: remote HTTP
    servers whose URL carries NO secret. With `header` the credential is
    `Authorization: Bearer ${MCPRACK_TOKEN}` (expanded from ~/.hermes/.env).
    Without it (OAuth) the user runs `hermes mcp login <name>`.

    Returned as JSON-compatible data: JSON is valid YAML, and every consumer of
    a client config (API, CLI, admin pages) reads it as JSON."""
    result = {}
    for server in servers:
        entry = {"url": _normalized_url(server.get("url"))}
        if header:
            entry["headers"] = {"Authorization": f"Bearer ${{{HERMES_TOKEN_VARIABLE}}}"}
        if server.get("disabled"):
            entry["enabled"] = False
        result[server["name"]] = entry
    return {"mcp_servers": result}


def hermes_llm_config(llm):
    """The LLM part of Hermes' config.yaml for the advertised gateway LLM
    (see recommended_llm): a `providers.mcprack` entry, `discover_models` so
    Hermes lists exactly the models the user may use, and the `model` block.
    The gateway key is only referenced (`${MCPRACK_LLM_KEY}`); every client mints
    its own (POST /api/v1/me/llm-key). `X-MCPRack-Client` labels the usage ledger.
    None when no LLM is advertised."""
    if not llm or not llm.get("base_url") or not llm.get("model"):
        return None
    # The gateway has no shared key (api_key is None there); a real shared key is
    # never printed either - both are referenced through the variable.
    needs_key = bool(llm.get("gateway")) or llm.get("api_key") not in (None, "", "none")
    return {
        "providers": {
            HERMES_PROVIDER: {
                "api": llm["base_url"],
                "api_key": f"${{{HERMES_LLM_VARIABLE}}}" if needs_key else "none",
                "discover_models": bool(llm.get("gateway")),
                "extra_headers": {"X-MCPRack-Client": "hermes-agent"},
            }
        },
        "model": {"provider": HERMES_PROVIDER, "default": llm["model"], "api_mode": "chat_completions"},
    }


def hermes_llm_yaml(llm):
    """hermes_llm_config() as YAML text, or None."""
    import yaml

    config = hermes_llm_config(llm)
    return yaml.safe_dump(config, sort_keys=False, default_flow_style=False) if config else None


def hermes_commands(servers, header=True, shell="bash"):
    """`hermes mcp add` lines equivalent to render_hermes_config. Every value
    is shell-quoted. With `header` Hermes asks for the bearer token itself and
    stores it in ~/.hermes/.env; without it (OAuth) `--auth oauth` runs the login."""
    suffix = "" if header else " --auth oauth"
    return [
        f"hermes mcp add {shell_quote(server['name'], shell)} --url {shell_quote(server['url'], shell)}{suffix}"
        for server in servers
    ]


# OpenAI Codex reads `[mcp_servers.<name>]` tables from $CODEX_HOME/config.toml
# and loads $CODEX_HOME/.env at startup. It takes the bearer token from the
# variable named by `bearer_token_env_var`, so the file holds no credential and
# `codex` is a BEARER_CLIENT. Unknown keys (e.g. `type`) make Codex refuse it.
CODEX_TOKEN_VARIABLE = "MCPRACK_TOKEN"
# What `codex mcp add` accepts in a server name (config.toml takes any key).
_CODEX_CLI_NAME_REFUSED = r"[^A-Za-z0-9_:@/.-]+"


def render_codex_config(servers, header=True):
    """The `mcp_servers` tables of Codex' config.toml, as JSON-compatible data
    (codex_toml() writes them as TOML). Without `header` (OAuth) the user runs
    `codex mcp login <name>`."""
    result = {}
    for server in servers:
        entry = {"url": _normalized_url(server.get("url"))}
        if header:
            entry["bearer_token_env_var"] = CODEX_TOKEN_VARIABLE
        if server.get("disabled"):
            entry["enabled"] = False
        result[server["name"]] = entry
    return {"mcp_servers": result}


def _toml_value(value):
    """A string or boolean as TOML; JSON escapes are valid in TOML basic strings."""
    import json

    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def codex_toml(config):
    """render_codex_config() as the TOML text of config.toml."""
    tables = []
    for name, entry in config.get("mcp_servers", {}).items():
        lines = [f"[mcp_servers.{_toml_value(str(name))}]"]
        lines += [f"{key} = {_toml_value(value)}" for key, value in entry.items()]
        tables.append("\n".join(lines) + "\n")
    return "\n".join(tables)


def codex_commands(servers, header=True, shell="bash"):
    """`codex mcp add` lines equivalent to render_codex_config, followed by
    `codex mcp login` with OAuth. Every value is shell-quoted."""
    import re

    commands = []
    for server in servers:
        name = shell_quote(re.sub(_CODEX_CLI_NAME_REFUSED, "-", server["name"]), shell)
        command = f"codex mcp add {name} --url {shell_quote(server['url'], shell)}"
        if header:
            commands.append(f"{command} --bearer-token-env-var {CODEX_TOKEN_VARIABLE}")
        else:
            commands += [command, f"codex mcp login {name}"]
    return commands


# Share of the context window a client may fill before it has to compact the
# conversation. Clients estimate tokens from characters (Cline: ~4 per token);
# the Qwen tokenizer measures 2.1 (JSON) to 3.9 (Python) characters per token,
# so a client's estimate can be about half the real size. Cline compacts at 90 %
# of maxInputTokens: with half the window that is still below the server limit
# for JSON-heavy tool output, with room for one large tool result and the answer.
CLIENT_INPUT_SHARE = 0.5
MAX_OUTPUT_TOKENS_DEFAULT = 16384


def _positive_int(cfg, key):
    value = str(cfg.get(key) or "").strip()
    return int(value) if value.isdigit() and int(value) > 0 else None


def llm_token_budget(context_window, max_input=None, max_output=None):
    """(max_input_tokens, max_output_tokens) for a model with `context_window`
    tokens (the server's real limit, llama-server -c). Explicit values win;
    the input budget never leaves less than the output budget free."""
    if not context_window:
        return max_input, max_output
    output = max_output or min(MAX_OUTPUT_TOKENS_DEFAULT, context_window // 8)
    output = min(output, context_window // 2)
    budget = max_input or int(context_window * CLIENT_INPUT_SHARE)
    return max(1, min(budget, context_window - output)), output


def _gateway_llm(cfg, user):
    """recommended_llm() when the LLM gateway is on: the gateway's address,
    the user's default model and every model he may use, with prices. There
    is no shared key - each client gets its own (POST /api/v1/me/llm-key)."""
    from . import llm_gateway

    if not llm_gateway.enabled(cfg):
        return None
    models = llm_gateway.allowed_models(user)
    default = llm_gateway.default_model(user)
    if default is None:
        return None
    max_input, max_output = llm_token_budget(
        default.context_window, default.max_input_tokens, default.max_output_tokens
    )
    views = []
    for model in models:
        view = llm_gateway.model_view(model)
        view["max_input_tokens"], view["max_output_tokens"] = llm_token_budget(
            model.context_window, model.max_input_tokens, model.max_output_tokens
        )
        views.append(view)
    return {
        "provider": (cfg.get("RECOMMENDED_LLM_PROVIDER") or "openai-compatible").strip(),
        "base_url": llm_gateway.public_base_url(cfg),
        "model": default.alias,
        "context_window": default.context_window,
        "max_input_tokens": max_input,
        "max_output_tokens": max_output,
        "api_key": None,
        "api_key_endpoint": "/api/v1/me/llm-key",
        "gateway": True,
        "pricing": default.pricing(),
        "models": views,
    }


def parse_efforts(value):
    """A comma separated string or a list of reasoning efforts as a clean list:
    lower case, no blanks, no duplicates, order kept."""
    items = value if isinstance(value, (list, tuple)) else str(value or "").split(",")
    seen = []
    for item in items:
        item = str(item).strip().lower()
        if item and item not in seen:
            seen.append(item)
    return seen


def recommended_llm(cfg, user=None):
    """The LLM advertised to `user`, as a plain dict: the LLM gateway (see
    _gateway_llm) when it is configured and offers a model, otherwise the
    RECOMMENDED_LLM_* settings, or None when RECOMMENDED_LLM_BASE_URL /
    _MODEL are not both set.

    `context_window` is the server's real context size; `max_input_tokens` is
    how much of it a client should fill before compacting the conversation and
    `max_output_tokens` how long one answer (reasoning included) may get - see
    llm_token_budget()."""
    gateway = _gateway_llm(cfg, user)
    if gateway is not None:
        return gateway
    base_url = (cfg.get("RECOMMENDED_LLM_BASE_URL") or "").strip()
    model = (cfg.get("RECOMMENDED_LLM_MODEL") or "").strip()
    if not base_url or not model:
        return None
    context = _positive_int(cfg, "RECOMMENDED_LLM_CONTEXT_WINDOW")
    max_input, max_output = llm_token_budget(
        context,
        _positive_int(cfg, "RECOMMENDED_LLM_MAX_INPUT_TOKENS"),
        _positive_int(cfg, "RECOMMENDED_LLM_MAX_OUTPUT_TOKENS"),
    )
    llm = {
        "provider": (cfg.get("RECOMMENDED_LLM_PROVIDER") or "openai-compatible").strip(),
        "base_url": base_url,
        "model": model,
        "context_window": context,
        "max_input_tokens": max_input,
        "max_output_tokens": max_output,
        "api_key": (cfg.get("RECOMMENDED_LLM_API_KEY") or "").strip() or "none",
    }
    # reasoning controls the web chat offers - only when configured
    efforts = parse_efforts(cfg.get("RECOMMENDED_LLM_REASONING_EFFORTS"))
    if efforts:
        llm["reasoning_efforts"] = efforts
    if str(cfg.get("RECOMMENDED_LLM_THINKING_TOGGLE") or "").strip().lower() in ("1", "true", "yes", "on"):
        llm["thinking_toggle"] = True
    if str(cfg.get("RECOMMENDED_LLM_SUPPORTS_VISION") or "").strip().lower() in ("1", "true", "yes", "on"):
        llm["supports_vision"] = True
    price_input = float(cfg.get("CHAT_PRICE_INPUT_PER_MTOK") or 0)
    price_output = float(cfg.get("CHAT_PRICE_OUTPUT_PER_MTOK") or 0)
    if price_input or price_output:
        llm["pricing"] = {
            "input": price_input,
            "output": price_output,
            "cacheRead": 0.0,
            "cacheWrite": 0.0,
            "currency": cfg.get("CHAT_CREDIT_UNIT") or "credits",
            "unit": "1M tokens",
        }
    return llm
