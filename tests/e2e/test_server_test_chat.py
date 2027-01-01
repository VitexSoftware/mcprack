"""Server page -> "New test chat": the model has to prove it can call a tool."""

import pytest
from selenium.common.exceptions import StaleElementReferenceException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from e2e_seed import FIRST_SERVER_UUID, USER

from mcprack import chat, probe

TOOL = {"name": "host.get", "description": "List hosts", "inputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": True}}


def _wait(browser, condition):
    return WebDriverWait(browser.driver, 15, ignored_exceptions=[StaleElementReferenceException]).until(condition)


def _body(driver):
    return driver.find_element(By.TAG_NAME, "body").text


@pytest.mark.parametrize("calls_the_tool", [True, False])
def test_test_chat_says_whether_the_tool_really_ran(live_app, browser, monkeypatch, calls_the_tool):
    prompts = []

    def fake_llm(llm, payload, timeout):
        last = payload["messages"][-1]
        prompts.append(payload)
        if calls_the_tool and last["role"] == "user":
            name = payload["tools"][0]["function"]["name"]
            message = {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": name, "arguments": "{}"}}]}
        else:
            message = {"role": "assistant", "content": "TOOLS OK"}
        return {"choices": [{"message": message}]}

    def fake_rpc(url, method, params=None, **kwargs):
        if method == "tools/list":
            return {"tools": [TOOL]}
        if method == "tools/call":
            return {"content": [{"type": "text", "text": "host1"}]}
        return {"resources": []}

    chat._tools_cache.clear()
    chat._tools_errors.clear()  # earlier tests found the fake backends dead
    monkeypatch.setitem(live_app.config, "PUBLIC_BASE_URL", live_app.config["E2E_BASE_URL"])
    monkeypatch.setattr(chat, "_llm_request", fake_llm)
    monkeypatch.setattr(probe, "rpc", fake_rpc)

    browser.login(USER)
    browser.open(f"/server/{FIRST_SERVER_UUID}")
    browser.driver.find_element(By.CSS_SELECTOR, "#test-chat button[type=submit]").click()

    if calls_the_tool:
        def approved_or_done(driver):
            for button in driver.find_elements(By.TAG_NAME, "button"):
                if button.is_displayed() and button.text.strip() == "Run":
                    button.click()
            return "Verified: the model called the tool host.get" in _body(driver)

        _wait(browser, approved_or_done)
    else:
        _wait(browser, lambda d: "Not verified" in _body(d))

    # only this server's tools, and the prompt asked for a real call
    assert "TOOLS OK" in prompts[0]["messages"][-1]["content"]
    names = [t["function"]["name"] for t in prompts[0]["tools"]]
    assert any(n.startswith("zabbix_") for n in names) and not any(n.startswith("netbox_") for n in names), names
