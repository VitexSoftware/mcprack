from e2e_seed import ADMIN, SERVERS, USER


def test_overview_renders(browser):
    browser.login(USER)
    browser.open("/")
    assert browser.css("nav.sidebar")
    assert "Internal Server Error" not in browser.text


def test_server_catalog_lists_all_servers(browser):
    browser.login(USER)
    browser.open("/servers")
    body = browser.text
    for _name, label, _cat, _desc in SERVERS:
        assert label in body, label


def test_server_detail_page(browser):
    browser.login(USER)
    browser.open("/servers")
    link = browser.css("a[href^='/server/']")[0]
    href = link.get_attribute("href")
    browser.driver.get(href)
    assert "/server/" in browser.driver.current_url
    assert "Internal Server Error" not in browser.text


def test_groups_page_renders(browser):
    browser.login(USER)
    browser.open("/groups")
    assert browser.css("nav.sidebar")
    assert "Internal Server Error" not in browser.text


def test_account_tokens_page(browser):
    browser.login(USER)
    browser.open("/account/tokens")
    assert browser.css("form")
