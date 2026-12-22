"""Screenshots for the documentation (docs repos mcprack-doc-en / mcprack-doc-cs).

Always over the throw-away database with fictitious accounts from conftest.py,
never over a real instance: the PNG files are committed and published.

    make screenshots           # -> $SCREENSHOTS_DIR/{en,cs}/*.png
"""

import os
import time
from pathlib import Path

import pytest
from selenium.webdriver.common.by import By

from e2e_seed import ADMIN, FIRST_SERVER_UUID, LLM_BACKENDS, USER

OUT = Path(os.environ.get("SCREENSHOTS_DIR", "tests/e2e/screenshots"))

# name, path, who, selector to wait for
PAGES = [
    ("login", "/login", None, "#username"),
    ("overview", "/", USER, "nav.sidebar"),
    ("servers", "/servers", USER, "nav.sidebar"),
    ("client-config", "/client-config", USER, "nav.sidebar"),
    ("client-config-manual", "/client-config?app=cline&way=manual", USER, "#config-json"),
    ("server-instances", f"/server/{FIRST_SERVER_UUID}", USER, "#instances"),
    ("groups", "/groups", USER, "nav.sidebar"),
    ("tokens", "/account/tokens", USER, "nav.sidebar"),
    ("admin-servers", "/admin/servers", ADMIN, "nav.sidebar"),
    ("admin-server-new", "/admin/servers/new", ADMIN, "nav.sidebar"),
    ("admin-users", "/admin/users", ADMIN, "nav.sidebar"),
    ("admin-install", "/admin/install", ADMIN, "nav.sidebar"),
    ("admin-llm", "/admin/llm", ADMIN, "nav.sidebar"),
    ("admin-llm-model-edit", "/admin/llm/3/edit", ADMIN, "nav.sidebar"),  # qwen3-14b
    ("admin-llm-backends", "/admin/llm/backends", ADMIN, "nav.sidebar"),
]


@pytest.fixture(autouse=True)
def public_address(live_app, monkeypatch):
    """The manuals show an https address, not the test server's 127.0.0.1."""
    monkeypatch.setitem(live_app.config, "PUBLIC_BASE_URL", "https://mcp.example.test")


@pytest.mark.parametrize("lang", ["en", "cs", "sk"])
@pytest.mark.parametrize("name,path,who,ready", PAGES, ids=[p[0] for p in PAGES])
def test_screenshot(browser, lang, name, path, who, ready):
    if who:
        browser.login(who)
    browser.locale(lang)
    browser.open(path)
    browser.wait_css(ready)
    assert "Internal Server Error" not in browser.text
    browser.screenshot(OUT / lang / f"{name}.png")


@pytest.mark.parametrize("lang", ["en", "cs", "sk"])
def test_screenshot_llm_diagnostics(browser, lang, monkeypatch):
    """The diagnostics page after a successful connectivity test. The seeded
    backends do not exist, so only their `GET /models` answer is made up."""
    from mcprack import llm_gateway

    def models(up, path):
        time.sleep(0.04)  # a believable latency
        listed = LLM_BACKENDS[1 if "gpu2" in up["base_url"] else 0][3]
        return {"data": [{"id": m, "status": {"value": "loaded" if m == "qwen3.8-27b" else "unloaded"}}
                         for m in listed]}

    monkeypatch.setattr(llm_gateway, "_upstream_get", models)
    browser.login(ADMIN)
    browser.locale(lang)
    browser.open("/admin/llm/diagnostics")
    browser.driver.find_element(By.CSS_SELECTOR, "main form[action$='diagnostics'] button, "
                                "form[action$='diagnostics'] button").click()
    browser.wait_css(".table-scroll.mt-md .badge-success")
    assert not browser.driver.find_elements(By.CSS_SELECTOR, ".table-scroll.mt-md .badge-warning")
    OUT.joinpath(lang).mkdir(parents=True, exist_ok=True)
    # full page: the result table is below the fold
    browser.driver.get_full_page_screenshot_as_file(str(OUT / lang / "admin-llm-diagnostics.png"))


@pytest.mark.parametrize("lang", ["en", "cs", "sk"])
def test_screenshot_account_llm(browser, lang):
    """The personal LLM gateway page filled in: the models, a key just created
    with its client setup, and the list of keys."""
    browser.login(USER)
    browser.locale(lang)
    for client, host in (("opencode", "workstation"), ("hermes", "laptop")):
        browser.open("/account/llm")
        browser.driver.find_element(By.CSS_SELECTOR, f"#client option[value='{client}']").click()
        browser.driver.find_element(By.ID, "host").send_keys(host)
        browser.driver.find_element(By.CSS_SELECTOR, "form[action$='/account/llm/key'] button").click()
        browser.wait_css("textarea[readonly]")
    OUT.joinpath(lang).mkdir(parents=True, exist_ok=True)
    browser.driver.get_full_page_screenshot_as_file(str(OUT / lang / "account-llm.png"))
