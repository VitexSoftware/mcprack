"""Web chat resumes its conversation from the server, not from the tab."""

import json

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from e2e_seed import USER

CHAT_A = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeee01"
CHAT_B = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeee02"
CHAT_C = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeee03"


def _wait_text(browser, text, timeout=10):
    WebDriverWait(browser.driver, timeout).until(
        lambda d: text in d.find_element(By.TAG_NAME, "body").text
    )


def _active_chat(live_app, user_id):
    with live_app.app_context():
        from mcprack.models import User

        return User.query.filter_by(id=user_id).one().chat_active_id


def test_chat_resumes_the_server_side_conversation(live_app, browser):
    with live_app.app_context():
        from mcprack.extensions import db
        from mcprack.models import ChatHistory, User

        user = User.query.filter_by(username=USER[0]).one()
        db.session.add_all([
            ChatHistory(
                user_id=user.id, chat_id=CHAT_A, title="First",
                messages_json='[{"role":"user","content":"remember the first chat"}]',
                revision=1,
            ),
            ChatHistory(
                user_id=user.id, chat_id=CHAT_B, title="Second",
                messages_json='[{"role":"user","content":"remember the second chat"}]',
                revision=1,
            ),
        ])
        user.chat_active_id = CHAT_A
        db.session.commit()
        user_id = user.id

    browser.login(USER)
    browser.open("/chat/")
    _wait_text(browser, "remember the first chat")

    # An empty tab (no sessionStorage) still resumes the server's active chat.
    browser.driver.execute_script("window.sessionStorage.clear();")
    browser.open("/chat/")
    _wait_text(browser, "remember the first chat")

    # Opening another saved chat moves the pointer; a reload resumes that one.
    for row in browser.css("#chat-history-list li.chat-session-item"):
        if "Second" in row.text:
            row.find_element(By.CSS_SELECTOR, ".chat-session-open").click()
            break
    _wait_text(browser, "remember the second chat")
    WebDriverWait(browser.driver, 10).until(lambda _: _active_chat(live_app, user_id) == CHAT_B)
    browser.driver.execute_script("window.sessionStorage.clear();")
    browser.open("/chat/")
    _wait_text(browser, "remember the second chat")


def test_selected_agent_skills_stay_selected_after_reload(live_app, browser, tmp_path, monkeypatch):
    skill_dir = tmp_path / "skills" / "api-design"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: api-design\ndescription: API design guidance\n---\n\nUse stable interfaces.",
        encoding="utf-8",
    )
    monkeypatch.setitem(live_app.config, "SKILLS_DIR", str(tmp_path))
    with live_app.app_context():
        from mcprack import skills_catalog
        from mcprack.extensions import db

        # the picker offers only skills an administrator has enabled
        skills_catalog.set_enabled_skills(["api-design"])
        db.session.commit()

    browser.login(USER)
    browser.open("/chat/")
    browser.wait_css("#chat-skills > summary").click()
    checkbox = browser.wait_css(".chat-skill-checkbox")
    if not checkbox.is_selected():
        checkbox.click()
    assert checkbox.is_selected()

    browser.open("/chat/")
    browser.wait_css("#chat-skills > summary").click()
    assert browser.wait_css(".chat-skill-checkbox").is_selected()


def test_keep_names_the_chat_and_lists_it_in_the_workspace_menu(live_app, browser):
    with live_app.app_context():
        from mcprack.extensions import db
        from mcprack.models import ChatHistory, User, UserServerSelection

        user = User.query.filter_by(username=USER[0]).one()
        server_id = UserServerSelection.query.filter_by(user_id=user.id).first().server_id
        db.session.add(ChatHistory(
            user_id=user.id, chat_id=CHAT_C, title="To keep",
            messages_json='[{"role":"user","content":"keep me around"}]',
            excluded_json=json.dumps([server_id]),
            revision=1,
        ))
        db.session.commit()

    browser.login(USER)
    browser.open("/chat/?chat=" + CHAT_C)
    _wait_text(browser, "keep me around")
    # The servers left out of the chat come back with it.
    WebDriverWait(browser.driver, 10).until(
        lambda d: d.find_elements(By.CSS_SELECTOR, ".chat-server-item.is-excluded")
    )

    browser.css("#chat-keep")[0].click()
    browser.wait_css("#chat-keep-name").send_keys("My kept chat")
    browser.css("#chat-keep-form button[type=submit]")[0].click()

    WebDriverWait(browser.driver, 10).until(
        lambda d: any(
            link.text == "My kept chat"
            for link in d.find_elements(By.CSS_SELECTOR, "#chat-kept-list .nav-subitem")
        )
    )
    link = [item for item in browser.css("#chat-kept-list .nav-subitem") if item.text == "My kept chat"][0]
    assert "?chat=" + CHAT_C in link.get_attribute("href")

    with live_app.app_context():
        from mcprack.models import ChatHistory

        assert ChatHistory.query.filter_by(chat_id=CHAT_C).one().name == "My kept chat"

    # The menu entry reopens the same session.
    browser.driver.get(link.get_attribute("href"))
    _wait_text(browser, "keep me around")
    WebDriverWait(browser.driver, 10).until(
        lambda d: d.find_elements(By.CSS_SELECTOR, ".chat-server-item.is-excluded")
    )


CHAT_D = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeee04"


def test_a_sound_of_a_tool_has_a_player_and_a_download_link(live_app, browser, tmp_path, monkeypatch):
    monkeypatch.setitem(live_app.config, "CHAT_ARTIFACT_DIR", str(tmp_path))
    with live_app.app_context():
        from mcprack import chat_artifacts
        from mcprack.extensions import db
        from mcprack.models import ChatHistory, User

        user = User.query.filter_by(username=USER[0]).one()
        item = chat_artifacts.from_base64(user.id, CHAT_D, "song.ogg", "audio/ogg", "aGVsbG8=")
        url = f"/chat/api/artifacts/{CHAT_D}/{item['id']}"
        messages = [
            {"role": "user", "content": "compose a song"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "music_generate", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "done", "artifacts": [
                {"id": item["id"], "name": "song.ogg", "mime_type": "audio/ogg", "size": 5, "url": url}]},
        ]
        db.session.add(ChatHistory(
            user_id=user.id, chat_id=CHAT_D, title="Song", messages_json=json.dumps(messages), revision=1))
        db.session.commit()

    browser.login(USER)
    browser.open("/chat/?chat=" + CHAT_D)
    player = browser.wait_css(".chat-tool-audio audio")
    assert player.get_attribute("controls") and player.get_attribute("src").endswith(url)
    link = browser.css(".chat-tool-audio a.chat-tool-artifact-link")[0]
    assert (link.text, link.get_attribute("download")) == ("song.ogg", "song.ogg")
