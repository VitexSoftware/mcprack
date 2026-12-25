"""/account/llm and /account/tokens: self-service credentials, browser session only."""

import json

import pytest

from mcprack.account import TOKEN_PRESETS
from mcprack.config_formats import LLM_CLIENTS, cline_commands, llm_client_setup, recommended_llm
from mcprack.extensions import db
from mcprack.models import ApiToken, LlmModel, User
from tests.test_llm_gateway import UPSTREAM_ID


@pytest.fixture
def web(app, client):
    app.config["LLM_UPSTREAM_BASE_URL"] = "http://llm.test:8080/v1"
    app.config["PUBLIC_BASE_URL"] = "https://mcprack.test"
    app.config["WTF_CSRF_ENABLED"] = False
    for name in ("alice", "bob"):
        user = User(username=name, auth_type="local")
        user.set_password("pw")
        db.session.add(user)
    db.session.add(LlmModel(alias="qwen3.5-27b", upstream_model=UPSTREAM_ID, context_window=32768,
                            max_output_tokens=4096, is_default=True))
    db.session.commit()
    client.post("/login", data={"username": "alice", "password": "pw"})
    return client


def _tokens(name_prefix):
    return ApiToken.query.filter(ApiToken.name.like(f"{name_prefix}%")).all()


def test_pages_need_login(client):
    assert client.get("/account/llm").status_code in (302, 401)
    assert client.get("/account/tokens").status_code in (302, 401)
    assert client.post("/account/llm/key", data={"client": "cline"}).status_code in (302, 401)


def test_llm_page_hidden_without_gateway(app, client):
    user = User(username="alice", auth_type="local")
    user.set_password("pw")
    db.session.add(user)
    db.session.commit()
    client.post("/login", data={"username": "alice", "password": "pw"})
    assert client.get("/account/llm").status_code == 404
    assert client.post("/account/llm/key", data={"client": "cline"}).status_code == 404


def test_llm_key_is_scoped_shown_once_and_replaces_previous(web):
    resp = web.post("/account/llm/key", data={"client": "opencode", "host": "laptop"})
    assert resp.status_code == 200
    page = resp.get_data(as_text=True)
    first = _tokens("llm:opencode@laptop")[0]
    assert first.scope_list == ["llm:access"]
    assert "mcpk_" in page and "opencode.json" in page and "mcprack/qwen3.5-27b" in page

    web.post("/account/llm/key", data={"client": "opencode", "host": "laptop"})
    live = [t for t in _tokens("llm:opencode@laptop") if t.revoked_at is None]
    assert len(live) == 1 and live[0].id != first.id
    assert "mcpk_" not in web.get("/account/llm").get_data(as_text=True).replace(live[0].prefix, "")


def test_llm_key_unknown_agent_is_refused(web):
    assert web.post("/account/llm/key", data={"client": "evil"}).status_code == 302
    assert _tokens("llm:") == []


def test_new_key_works_on_the_gateway_and_only_there(app, web):
    raw = web.post("/account/llm/key", data={"client": "cline"}).get_data(as_text=True)
    key = next(word for word in raw.replace("<", " ").replace(">", " ").split() if word.startswith("mcpk_"))
    with app.app_context():
        fresh = app.test_client()
        assert fresh.get("/llm/v1/models", headers={"Authorization": f"Bearer {key}"}).status_code == 200
        assert fresh.get("/api/v1/admin/users", headers={"Authorization": f"Bearer {key}"}).status_code in (401, 403)
        assert fresh.get("/llm/v1/models").status_code == 401


def test_revoke_only_own_llm_key(app, web):
    web.post("/account/llm/key", data={"client": "cline"})
    mine = _tokens("llm:cline")[0]
    bob = User.query.filter_by(username="bob").first()
    _raw, other = ApiToken.generate("llm:cline@bob", bob.id, scopes=["llm:access"])
    db.session.add(other)
    db.session.commit()
    assert web.post(f"/account/llm/key/{other.id}/revoke").status_code == 404
    assert web.post(f"/account/llm/key/{mine.id}/revoke").status_code == 302
    db.session.refresh(mine)
    assert mine.revoked_at is not None and other.revoked_at is None


def test_token_presets_never_reach_the_admin_api(web):
    web.post("/account/tokens", data={"name": "sync@laptop", "preset": "sync"})
    token = _tokens("sync@laptop")[0]
    assert token.scope_list == ["config:read", "llm:access"]
    assert web.post("/account/tokens", data={"name": "x", "preset": "admin:write"}).status_code == 302
    assert web.post("/account/tokens", data={"name": "x", "scopes": "*"}).status_code == 302
    assert _tokens("x") == []


def test_web_token_cannot_take_the_llm_key_namespace(web):
    web.post("/account/tokens", data={"name": "llm:cline@evil", "preset": "proxy"})
    assert _tokens("llm:") == [] and len(_tokens("llm-cline@evil")) == 1


def test_revoke_token_of_somebody_else_is_404(app, web):
    bob = User.query.filter_by(username="bob").first()
    _raw, other = ApiToken.generate("bobs", bob.id, scopes=["config:read"])
    db.session.add(other)
    db.session.commit()
    assert web.post(f"/account/tokens/{other.id}/revoke").status_code == 404


@pytest.mark.parametrize("client_id", [c for c, _label in LLM_CLIENTS])
def test_every_agent_setup_carries_the_key_reference_and_never_none(app, web, client_id):
    llm = recommended_llm(app.config, user=User.query.filter_by(username="alice").first())
    text = json.dumps(llm_client_setup(client_id, llm, "mcpk_secret"))
    assert "mcpk_secret" in text and "MCPRACK_LLM_KEY" in text
    assert '"-k none' not in text and "apiKey\": \"none" not in text


def test_cline_commands_for_gateway_never_print_none(app, web):
    llm = recommended_llm(app.config, user=User.query.filter_by(username="alice").first())
    lines = cline_commands([], llm=llm)
    assert not any(line.rstrip().endswith("-k none") for line in lines)
    assert any('-k "$MCPRACK_LLM_KEY"' in line for line in lines)


def test_tui_preset_reads_own_data_but_no_admin_api(app, web):
    alice = User.query.filter_by(username="alice").first()
    alice.is_admin = True
    db.session.commit()
    for _id, _label, scopes in TOKEN_PRESETS:
        assert not any(s.startswith("admin:") for s in scopes) and not {"tokens:manage", "*"} & set(scopes)
    resp = web.post("/account/tokens", data={"name": "tui@laptop", "preset": "tui"})
    assert resp.status_code == 200
    token = _tokens("tui@laptop")[0]
    assert token.scope_list == [
        "profile:read", "servers:read", "selections:manage", "overrides:manage", "config:read", "llm:access",
        "proxy:access", "chat:access",
    ]
    raw = next(w for w in resp.get_data(as_text=True).replace("<", " ").replace(">", " ").split()
               if w.startswith("mcpk_") and len(w) > 30)
    with app.app_context():
        fresh = app.test_client()
        headers = {"Authorization": f"Bearer {raw}"}
        assert fresh.get("/api/v1/me", headers=headers).status_code == 200
        assert fresh.get("/api/v1/me/catalog", headers=headers).status_code == 200
        assert fresh.get("/api/v1/admin/servers", headers=headers).status_code == 403
