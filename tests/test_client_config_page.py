import pytest

from mcprack import client_apps
from mcprack.config_formats import (
    claude_code_commands,
    cline_commands,
    codex_commands,
    hermes_commands,
    llm_client_setup,
)
from tests.test_per_server_config import _setup


def test_selected_client_and_project_links(app, client):
    _setup(app, client)
    html = client.get("/client-config?app=cursor").get_data(as_text=True)
    assert 'href="https://cursor.com"' in html
    assert "github.com/VitexSoftware/mcprack-sync-cursor" in html
    assert "mcprack-sync-cursor configure --url" in html
    assert "config-json" not in html  # automatic tab
    for entry in client_apps.apps("cline"):
        assert f"client-logos/{entry['id']}.png" in html
        assert client.get(f"/static/client-logos/{entry['id']}.png").status_code == 200

    manual = client.get("/client-config?app=cursor&way=manual").get_data(as_text=True)
    assert 'id="config-json"' in manual and "mcpServers" in manual


def test_last_picked_client_is_remembered(app, client):
    _setup(app, client)
    client.get("/client-config?app=hermes")
    html = client.get("/client-config").get_data(as_text=True)
    assert 'href="https://github.com/NousResearch/hermes-agent"' in html


def test_unknown_client_falls_back_to_recommended(app, client):
    _setup(app, client)
    response = client.get("/client-config?app=nonsense")
    assert response.status_code == 200
    assert 'href="https://cline.bot"' in response.get_data(as_text=True)


def test_no_selected_servers_explains_itself(app, client):
    _setup(app, client, names=())
    html = client.get("/client-config?app=opencode").get_data(as_text=True)
    assert "config-json" not in html
    assert 'href="/servers"' in html


def test_allow_insecure_only_where_the_tool_knows_it(app):
    with app.test_request_context():
        for os in ("linux", "windows"):
            assert "--allow-insecure" in "".join(client_apps.sync_commands("cline", "http://10.0.0.1", os))
            assert "--allow-insecure" not in "".join(client_apps.sync_commands("cursor", "http://10.0.0.1", os))


def test_windows_commands_for_every_client_with_a_tool(app):
    with app.test_request_context():
        for entry in client_apps.apps("cline"):
            blocks = client_apps.sync_commands(entry["id"], "https://mcp.example.com", "windows")
            assert len(blocks) == 2 and blocks[0].startswith("winget install --id astral-sh.uv")
            for forbidden in ("apt ", "sudo", "systemctl", "--token", "~/"):
                assert forbidden not in "\n".join(blocks)
        claude = client_apps.sync_commands("claude-code", "https://mcp.example.com", "windows")[1]
        assert "uvx mcprack-sync-claude sync --claude-code" in claude


def test_os_from_parameter_or_user_agent(app, client):
    _setup(app, client)
    windows = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    html = client.get("/client-config?app=cursor", headers=windows).get_data(as_text=True)
    assert "uv tool install mcprack-sync-cursor" in html and "apt install" not in html
    linux = client.get("/client-config?app=cursor&os=linux", headers=windows).get_data(as_text=True)
    assert "apt install mcprack-sync-cursor" in linux and "uv tool" not in linux
    forced = client.get("/client-config?app=cursor&os=windows").get_data(as_text=True)
    assert "uv tool install mcprack-sync-cursor" in forced
    assert "os=windows" in forced.split('class="client-chips"')[1].split("</nav>")[0]
    for name in ("cline", "vibe"):
        view = client.get(f"/view/{name}?os=windows").get_data(as_text=True)
        assert f"uv tool install mcprack-sync-{name}" in view and "systemctl" not in view


def test_powershell_quoting():
    url = "https://x/o'brien/$HOME"
    servers = [{"name": "a b", "url": url}]
    for generate in (claude_code_commands, codex_commands, hermes_commands, cline_commands):
        line = generate(servers, shell="powershell")[0]
        assert "'https://x/o''brien/$HOME'" in line and "'a" in line
    assert "$env:MCPRACK_TOKEN" in claude_code_commands(servers, shell="powershell")[0]


def test_llm_setup_for_powershell():
    llm = {"base_url": "https://x/llm/v1", "model": "m", "provider": "openai-compatible", "gateway": True}
    steps = llm_client_setup("other", llm, "k'ey", shell="powershell")
    assert steps[0]["content"] == "$env:MCPRACK_LLM_KEY = 'k''ey'"
    assert "curl.exe" in steps[1]["content"] and "export " not in steps[1]["content"]
    assert llm_client_setup("other", llm, "key")[0]["content"] == "export MCPRACK_LLM_KEY=key"


@pytest.mark.parametrize("os_name", ["linux", "windows"])
def test_vibe_global_options_precede_the_subcommand(os_name):
    text = "\n".join(client_apps.sync_commands("vibe", "http://rack.example", os=os_name))
    assert "mcprack-sync-vibe --url http://rack.example --allow-insecure configure\n" in text
