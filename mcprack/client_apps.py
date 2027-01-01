"""AI clients offered on the Client configuration page: what to search them
by, where their project lives and how their mcprack-sync tool is set up."""

from flask_babel import gettext as _

_GITHUB = "https://github.com/VitexSoftware/"


def apps(recommended):
    """The clients in display order, the recommended one first."""
    entries = [
        ("cline", "Cline CLI", "cline terminal cli", "https://cline.bot",
         _("Autonomous coding agent for the terminal (package cline-client). mcprack-sync-cline sets it up in one step: your MCP servers and the recommended LLM."),
         _GITHUB + "mcprack-sync-cline"),
        ("hermes", "Hermes Agent", "nous research terminal", "https://github.com/NousResearch/hermes-agent",
         _("Self-improving agent from Nous Research. Uses mcprack both for MCP servers and, through the LLM gateway, for models with pricing and usage tracking."),
         _GITHUB + "mcprack-sync-hermes"),
        ("codex", "OpenAI Codex", "openai chatgpt terminal cli ide", "https://github.com/openai/codex",
         _("Coding agent from OpenAI (CLI, IDE extension and ChatGPT desktop). mcprack-sync-codex adds your MCP servers and skills and keeps them up to date."),
         _GITHUB + "mcprack-sync-codex"),
        ("opencode", "OpenCode", "terminal", "https://opencode.ai",
         _("Open-source terminal coding agent (opencode.ai). mcprack-sync-opencode sets it up in one step: your MCP servers, the recommended LLM and your skills."),
         _GITHUB + "mcprack-sync-opencode"),
        ("omp", "oh-my-pi (omp)", "ohmypi terminal", "https://github.com/can1357/oh-my-pi",
         _("Terminal coding agent. mcprack-sync-omp adds your MCP servers and keeps them up to date."),
         _GITHUB + "mcprack-sync-omp"),
        ("claude", "Claude Desktop", "anthropic", "https://claude.com/download",
         _("Works with Claude for Desktop application."),
         _GITHUB + "mcprack-sync-claude"),
        ("claude-code", "Claude Code", "anthropic terminal cli", "https://claude.com/product/claude-code",
         _("A .mcp.json without secrets, plus claude mcp add commands. Needs an API token in MCPRACK_TOKEN."),
         _GITHUB + "mcprack-sync-claude"),
        ("vscode", "GitHub Copilot / VS Code", "visual studio code microsoft copilot ide editor", "https://code.visualstudio.com",
         _("Works with VS Code Copilot and other GitHub Copilot clients."),
         _GITHUB + "mcprack-sync-vscode"),
        ("cursor", "Cursor", "ide editor", "https://cursor.com",
         _("Works with the Cursor IDE MCP settings."),
         _GITHUB + "mcprack-sync-cursor"),
        ("vibe", "Mistral Vibe", "mistral terminal", "https://github.com/mistralai/mistral-vibe",
         _("Use mcprack-sync-vibe to synchronize your MCP servers from mcprack directly into Mistral Vibe config. Supports API tokens and OAuth."),
         "https://github.com/Vitexus/mcprack-sync-vibe"),
    ]
    keys = ("id", "name", "keywords", "home", "description", "sync_url")
    result = [dict(zip(keys, entry), recommended=entry[0] == recommended) for entry in entries]
    result.sort(key=lambda app: not app["recommended"])
    return result


def find(apps_list, client):
    client = "vscode" if client == "copilot" else client
    return next((app for app in apps_list if app["id"] == client), None)


def sync_commands(client, base_url, os="linux"):
    """Command blocks that install and configure mcprack-sync-<client>, as in
    that tool's README; None for a client without one. Linux is one block.
    Windows (PowerShell) is two: the second must run in a new window, where uv
    is on PATH."""
    # Claude Code and Claude Desktop share one tool.
    tool = "mcprack-sync-claude" if client == "claude-code" else f"mcprack-sync-{client}"
    known = ("claude", "claude-code", "cline", "codex", "cursor", "hermes", "omp", "opencode", "vibe", "vscode")
    if client not in known:
        return None
    # The other tools are newer and refuse plain http without this flag.
    plain_http = base_url.startswith("http://") and client not in ("cursor", "vscode")
    insecure = " --allow-insecure" if plain_http else ""
    default = " --set-default" if client in ("cline", "hermes") else ""
    flag = " --claude-code" if client == "claude-code" else ""
    if os == "windows":
        return _windows_commands(client, tool, base_url, insecure, flag + default)
    token = ""
    if client in ("cursor", "vscode"):
        token = " --token mcr_your_token_here"
    elif client == "claude":
        token = " --token-file ~/.config/mcprack/token"
    packages = {"cline": "cline-client ", "vibe": "mistral-vibe "}.get(client, "")
    setup = []
    if client == "claude-code":
        # The packaged timer syncs Claude Desktop; point it at Claude Code.
        drop_in = f"~/.config/systemd/user/{tool}.service.d"
        setup = [
            f"mkdir -p {drop_in}",
            f"printf '%s\\n' '[Service]' 'ExecStart=' 'ExecStart=/usr/bin/{tool} sync{flag}' > {drop_in}/claude-code.conf",
            "systemctl --user daemon-reload",
        ]
    return ["\n".join([
        f"sudo apt install {packages}{tool}",
        _configure_command(client, tool, base_url, token + insecure),
        f"{tool} sync{flag}{default}",
        *setup,
        f"systemctl --user enable --now {tool}.timer",
    ])]


def _configure_command(client, tool, base_url, extra):
    # mcprack-sync-vibe has its own CLI: these options go before the subcommand.
    if client == "vibe":
        return f"{tool} --url {base_url}{extra} configure"
    return f"{tool} configure --url {base_url}{extra}"


def _windows_commands(client, tool, base_url, insecure, sync_flags):
    """The tools come from PyPI through uv. No token on a command line:
    `configure` asks for it, and `sync` offers the scheduled task itself."""
    prerequisites = ["winget install --id astral-sh.uv -e"]
    install = []
    if client == "cline":
        prerequisites.append("winget install --id OpenJS.NodeJS.LTS -e")
        install.append("npm install -g cline")
    elif client == "vibe":
        install.append("uv tool install mistral-vibe")
    install += [
        f"uv tool install {tool}",
        "uvx " + _configure_command(client, tool, base_url, insecure),
        f"uvx {tool} sync{sync_flags}",
    ]
    return ["\n".join(prerequisites), "\n".join(install)]
