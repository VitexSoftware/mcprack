import os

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


# Selenium cannot drive the native HTML5 drag and drop in Firefox, so the
# events are dispatched in the page with one shared DataTransfer.
_DRAG = """
const [source, target, copy] = arguments, data = new DataTransfer();
const fire = (node, type) => node.dispatchEvent(
  new DragEvent(type, {bubbles: true, cancelable: true, dataTransfer: data, ctrlKey: !!copy}));
fire(source, 'dragstart'); fire(target, 'dragover'); fire(target, 'drop'); fire(source, 'dragend');
"""


def test_groups_drag_and_drop(browser):
    from selenium.webdriver.support.ui import WebDriverWait

    def card(name):
        return next((c for c in browser.css(".group-card") if c.find_element("css selector", "h3").text == name), None)

    def drag(source, target, copy=False):
        browser.driver.execute_script(_DRAG, source, target, copy)

    def members(name):
        return card(name).find_elements("css selector", ".group-member")

    def unassigned():
        return browser.css("#group-unassigned .group-member")

    def wait(condition):
        WebDriverWait(browser.driver, 10, ignored_exceptions=(Exception,)).until(lambda _d: condition())

    def create(name):
        drag(unassigned()[0], browser.css("#group-new")[0])
        browser.css("#group-name-dialog input")[0].send_keys(name)
        browser.css("#group-name-dialog button[type=submit]")[0].click()
        wait(lambda: card(name))

    browser.login(USER)
    # the steps below need three subscribed servers: subscribe all that are allowed
    browser.open("/servers")
    browser.driver.execute_script(
        "document.querySelectorAll(\".segmented input[value='subscribe']:not(:disabled):not(:checked)\")"
        ".forEach(radio => radio.click());")
    wait(lambda: browser.css("#subscription-status")[0].text)
    browser.open("/groups")
    size = browser.driver.get_window_size()["width"], browser.driver.get_window_size()["height"]
    total = len(unassigned())
    assert total >= 2
    try:
        create("E2E first")
        create("E2E second")
        assert len(unassigned()) == total - 2
        drag(unassigned()[0], card("E2E first"))
        wait(lambda: len(unassigned()) == total - 3)
        drag(card("E2E first").find_element("css selector", ".group-member"), card("E2E second"))
        wait(lambda: len(card("E2E second").find_elements("css selector", ".group-member")) == 2)
        assert len(card("E2E first").find_elements("css selector", ".group-member")) == 1
        # Ctrl copies; dragging back to the palette removes
        drag(members("E2E second")[0], card("E2E first"), copy=True)
        wait(lambda: len(members("E2E first")) == 2)
        assert len(members("E2E second")) == 2
        drag(members("E2E first")[0], browser.css("#group-unassigned")[0])
        wait(lambda: len(members("E2E first")) == 1)
        # the same without a mouse drag: the x on a member and "Add server"
        members("E2E second")[0].find_element("css selector", ".group-member-remove").click()
        wait(lambda: len(members("E2E second")) == 1)
        card("E2E second").find_element("css selector", ".group-add").click()
        search = browser.driver.switch_to.active_element
        assert "pillbox-input" in search.get_attribute("class")
        search.send_keys("\ue007\ue00c")  # Enter picks the highlighted server, Escape closes the list
        card_editor = browser.css(".groups-grid .group-editor .btn-primary")[0]
        card_editor.click()
        wait(lambda: len(members("E2E second")) == 2)
        # the palette stays in view when the page is scrolled: beside the groups on a
        # wide window, at the bottom edge on a narrow one
        rects = """
          window.scrollTo({top: arguments[0] ? document.querySelector('.groups-layout').offsetTop : 0,
                           behavior: 'instant'});
          const box = document.getElementById('group-unassigned').getBoundingClientRect();
          return [box.top, box.bottom, document.querySelector('header').getBoundingClientRect().bottom,
                  window.innerHeight];
        """
        browser.driver.set_window_size(1440, 400)
        top, bottom, header, height = browser.driver.execute_script(rects, True)
        assert header - 1 <= top < header + 40
        browser.driver.set_window_size(1000, 500)
        top, bottom, header, height = browser.driver.execute_script(rects, False)
        assert header <= top < height and bottom <= height + 1
        if os.environ.get("SCREENSHOTS_DIR"):
            browser.driver.save_screenshot(os.environ["SCREENSHOTS_DIR"] + "/groups-scrolled.png")
        browser.driver.set_window_size(*size)
    finally:
        browser.driver.execute_async_script("""
          const done = arguments[arguments.length - 1], page = document.getElementById('groups-page');
          const own = JSON.parse(page.dataset.groups).filter(g => g.name.startsWith('E2E '));
          Promise.all(own.map(g => fetch(page.dataset.groupsUrl + '/' + g.id,
            {method: 'DELETE', headers: {'X-CSRFToken': page.dataset.csrf}}))).then(() => done());
        """)
