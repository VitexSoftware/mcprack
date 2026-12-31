"""Configuration macros in server env values (`{MCPRACK_LLM_URL}`,
`{MCPRACK_LLM_KEY}`) - see mcprack/config_macros.py."""

import json
from unittest.mock import MagicMock, patch

from mcprack import config_macros, secret_store, user_proxy
from mcprack.extensions import db
from mcprack.models import ApiToken, McpServer, User


def _fake_proc(pid=99999):
    proc = MagicMock()
    proc.pid = pid
    proc.poll.return_value = None
    return proc


def test_instance_macro_expands_to_gateway_url(app):
    app.config["PUBLIC_BASE_URL"] = "https://mcprack.test"
    assert config_macros.expand_instance("{MCPRACK_LLM_URL}") == "https://mcprack.test/llm/v1"
    assert config_macros.expand_instance("prefix-{MCPRACK_LLM_URL}-suffix") == (
        "prefix-https://mcprack.test/llm/v1-suffix"
    )


def test_unknown_macro_and_user_macro_stay_for_instance_expansion(app):
    app.config["PUBLIC_BASE_URL"] = "https://mcprack.test"
    assert config_macros.expand_instance("{SOMETHING_ELSE}") == "{SOMETHING_ELSE}"
    assert config_macros.expand_instance("{MCPRACK_LLM_KEY}") == "{MCPRACK_LLM_KEY}"


def test_instance_macro_stays_without_absolute_public_url(app, monkeypatch):
    from mcprack import llm_gateway

    monkeypatch.setattr(llm_gateway, "public_base_url", lambda cfg=None: "/llm/v1")
    assert config_macros.expand_instance("{MCPRACK_LLM_URL}") == "{MCPRACK_LLM_URL}"


def test_user_macro_names_and_expansion():
    env = {"A": "{MCPRACK_LLM_URL}", "B": "x {MCPRACK_LLM_KEY} y", "C": "{OTHER}"}
    assert config_macros.user_macro_names(env) == {"MCPRACK_LLM_KEY"}
    expanded = config_macros.expand_user_env(env, {"MCPRACK_LLM_KEY": "mcpk_value"})
    assert expanded == {"A": "{MCPRACK_LLM_URL}", "B": "x mcpk_value y", "C": "{OTHER}"}


def test_resolve_server_env_expands_gateway_url(app):
    app.config["PUBLIC_BASE_URL"] = "https://mcprack.test"
    server = McpServer(name="cc-token-saver", label="CC Token Saver", transport="stdio",
                       command="/bin/true", enabled=True,
                       env_config={"OPENAI_BASE_URL": "{MCPRACK_LLM_URL}"})
    db.session.add(server)
    db.session.commit()

    env = secret_store.resolve_server_env(server)

    assert env == {"OPENAI_BASE_URL": "https://mcprack.test/llm/v1"}


def test_spawn_mints_llm_key_once_and_reuses_it(app):
    app.config["PUBLIC_BASE_URL"] = "https://mcprack.test"
    app.config["LLM_UPSTREAM_BASE_URL"] = "http://llm.test/v1"
    user = User(username="alice", auth_type="local")
    user.set_password("pw")
    db.session.add(user)
    server = McpServer(
        name="cc-token-saver", label="CC Token Saver", transport="stdio",
        command="/bin/ok-mcp", enabled=True,
        env_config={"OPENAI_BASE_URL": "{MCPRACK_LLM_URL}", "OPENAI_API_KEY": "{MCPRACK_LLM_KEY}"},
    )
    db.session.add(server)
    db.session.commit()

    def spawn():
        env = secret_store.resolve_server_env(server, user=user)
        with patch("mcprack.user_proxy.subprocess.Popen", return_value=_fake_proc()), \
             patch("mcprack.user_proxy._probe_upstream_health", return_value=True), \
             patch("mcprack.user_proxy._pid_running", return_value=False):
            user_proxy.ensure_user_server_proxy(
                user_id=user.id, server_id=server.id, server_name="cc-token-saver",
                command="/bin/ok-mcp", args=[], env=env, server=server,
            )

    spawn()
    tokens = ApiToken.query.filter_by(user_id=user.id).all()
    assert len(tokens) == 1
    assert tokens[0].name == "llm:mcp-cc-token-saver"
    config = json.loads(user_proxy._paths(user.id, server.id)["config"].read_text())
    first_env = config["mcpServers"]["cc-token-saver"]["env"]
    assert first_env["OPENAI_API_KEY"].startswith("mcpk_")
    assert first_env["OPENAI_BASE_URL"] == "https://mcprack.test/llm/v1"

    spawn()
    assert ApiToken.query.count() == 1
    config = json.loads(user_proxy._paths(user.id, server.id)["config"].read_text())
    assert config["mcpServers"]["cc-token-saver"]["env"]["OPENAI_API_KEY"] == first_env["OPENAI_API_KEY"]
