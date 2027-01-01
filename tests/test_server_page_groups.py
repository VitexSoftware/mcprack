"""The server page's group list, "new group" form and test chat (vitex#441)."""

import html
import json
import re

import pytest

from mcprack.extensions import db
from mcprack.models import (
    ApiToken, ChatPreset, ChatPresetServer, McpServer, User, UserServerPermission, UserServerSelection,
)

LLM = {"RECOMMENDED_LLM_BASE_URL": "http://llm.test:8080/v1", "RECOMMENDED_LLM_MODEL": "qwen"}


@pytest.fixture
def setup(app, client):
    """A logged-in user subscribed to one server; returns (user id, server id, page URL)."""
    app.config.update(LLM)
    user = User(username="alice", auth_type="local")
    user.set_password("pw")
    server = McpServer(name="files", label="Files", transport="stdio", command="/usr/bin/files-mcp")
    db.session.add_all([user, server])
    db.session.flush()
    db.session.add(UserServerPermission(user_id=user.id, server_id=server.id, is_allowed=True))
    db.session.add(UserServerSelection(user_id=user.id, server_id=server.id))
    db.session.commit()
    client.post("/login", data={"username": "alice", "password": "pw"})
    return user.id, server.id, f"/server/{server.uuid}"


def _group(owner_id, server_id, name, scope="private"):
    preset = ChatPreset(owner_id=owner_id, name=name, scope=scope)
    preset.entries.append(ChatPresetServer(server_id=server_id))
    db.session.add(preset)
    db.session.commit()


def _diagnosis(page):
    found = re.search(r"data-diagnosis='([^']*)'", page)
    return json.loads(html.unescape(found.group(1))) if found else None


def test_page_lists_visible_groups_only(client, setup):
    user_id, server_id, url = setup
    other = User(username="bob", auth_type="local")
    other.set_password("pw")
    db.session.add(other)
    db.session.commit()
    _group(user_id, server_id, "Mine")
    _group(other.id, server_id, "Everybody", scope="all")
    _group(other.id, server_id, "Bobs secret")

    page = client.get(url).get_data(as_text=True)

    assert "Mine" in page and "Everybody" in page and "Bobs secret" not in page


def test_new_group_with_this_server(client, setup):
    user_id, server_id, url = setup
    assert "This server is not in any of your groups." in client.get(url).get_data(as_text=True)

    response = client.post(f"{url}/group", data={"name": " Work "}, follow_redirects=True)

    group = ChatPreset.query.filter_by(owner_id=user_id).one()
    assert (group.name, group.scope, group.server_ids) == ("Work", "private", [server_id])
    assert "Work" in response.get_data(as_text=True)
    client.post(f"{url}/group", data={"name": "Work"})  # the name is taken
    assert ChatPreset.query.filter_by(owner_id=user_id).count() == 1


def test_unsubscribed_server_offers_neither(client, setup):
    user_id, server_id, url = setup
    UserServerSelection.query.filter_by(user_id=user_id).delete()
    db.session.commit()

    page = client.get(url).get_data(as_text=True)

    assert f"{url}/group" not in page and f"{url}/test-chat" not in page
    client.post(f"{url}/group", data={"name": "Work"})
    assert ChatPreset.query.count() == 0
    assert client.post(f"{url}/test-chat").status_code == 404


def test_test_chat_starts_the_diagnosis_once(client, setup):
    _user_id, server_id, url = setup
    assert f"{url}/test-chat" in client.get(url).get_data(as_text=True)

    response = client.post(f"{url}/test-chat", data={"model": "qwen"})

    assert response.status_code == 302
    target = response.headers["Location"]
    assert "model=qwen" in target and "diagnose=1" in target
    diagnosis = _diagnosis(client.get(target).get_data(as_text=True))
    assert diagnosis["server_id"] == server_id
    assert "Files" in diagnosis["prompt"] and "TOOLS OK" in diagnosis["prompt"]
    assert _diagnosis(client.get(target).get_data(as_text=True)) is None  # reload


def test_a_link_alone_does_not_start_it(client, setup):
    page = client.get("/chat/?model=qwen&new=1&diagnose=1").get_data(as_text=True)
    assert _diagnosis(page) is None


def test_no_llm_no_test_chat(app, client, setup):
    app.config["RECOMMENDED_LLM_BASE_URL"] = ""
    _user_id, _server_id, url = setup

    assert f"{url}/test-chat" not in client.get(url).get_data(as_text=True)
    assert client.post(f"{url}/test-chat").status_code == 404


def test_chat_not_allowed_no_test_chat(client, setup):
    user_id, _server_id, url = setup
    db.session.get(User, user_id).chat_allowed = False
    db.session.commit()

    assert f"{url}/test-chat" not in client.get(url).get_data(as_text=True)
    assert client.post(f"{url}/test-chat").status_code == 404


def test_unknown_model_is_refused(client, setup):
    _user_id, _server_id, url = setup
    assert client.post(f"{url}/test-chat", data={"model": "nope"}).status_code == 404


def test_a_bearer_token_can_use_neither_form(app, client, setup):
    user_id, _server_id, url = setup
    raw, _token = ApiToken.generate("read only", user_id, scopes=["config:read"])
    db.session.add(_token)
    db.session.commit()
    app.config["WTF_CSRF_ENABLED"] = False
    bearer = app.test_client()
    headers = {"Authorization": f"Bearer {raw}"}

    with app.app_context():
        assert bearer.post(f"{url}/group", data={"name": "Work"}, headers=headers).status_code == 403
    with app.app_context():
        assert bearer.post(f"{url}/test-chat", headers=headers).status_code == 403
    assert ChatPreset.query.count() == 0
