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


def _visible_rows(browser):
    return browser.driver.execute_script(
        "return Array.from(document.querySelectorAll('#server-selection-table tbody tr'))"
        ".filter(r => r.offsetParent !== null).length"
    )


def test_admin_user_edit_filters_servers_by_name(browser):
    browser.login(ADMIN)
    browser.open("/admin/users")
    href = browser.css("a[href*='/admin/users/'][href$='/edit']")[0].get_attribute("href")
    browser.driver.get(href)
    browser.wait_css("#server-name-filter")
    total = _visible_rows(browser)
    assert total > 1
    box = browser.css("#server-name-filter")[0]
    box.send_keys(SERVERS[0][0])
    assert 1 <= _visible_rows(browser) < total
    browser.css("#clear-server-filters")[0].click()
    assert _visible_rows(browser) == total


def test_servers_switch_saves_subscription_without_button(browser):
    browser.login(USER)
    browser.open("/servers")
    assert not browser.css("#save-subscriptions")
    radio = browser.css(".segmented input[value='subscribe']:not(:disabled)")[0]
    group = radio.find_element("xpath", "ancestor::div[contains(@class,'segmented')]")
    unsub = group.find_element("css selector", "input[value='unsubscribe']")
    state_before = radio.is_selected()
    (unsub if state_before else radio).find_element("xpath", "..").click()
    browser.wait_css("#subscription-status")
    browser.driver.refresh()
    radio = browser.css(".segmented input[value='subscribe']:not(:disabled)")[0]
    assert radio.is_selected() != state_before
