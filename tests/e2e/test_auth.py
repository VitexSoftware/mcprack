from e2e_seed import ADMIN, USER


def test_anonymous_is_sent_to_login(browser):
    browser.open("/")
    assert "/login" in browser.driver.current_url
    assert browser.css("#username") and browser.css("#password")


def test_wrong_password_is_refused(browser):
    from selenium.webdriver.common.by import By

    browser.open("/login")
    browser.driver.find_element(By.ID, "username").send_keys(USER[0])
    browser.driver.find_element(By.ID, "password").send_keys("definitely-wrong")
    browser.driver.find_element(By.CSS_SELECTOR, "form button[type=submit], form input[type=submit]").click()
    assert "/login" in browser.driver.current_url
    assert browser.css(".flash, .alert, [class*=flash], [class*=error]")


def test_user_logs_in_and_out(browser):
    browser.login(USER)
    assert "/login" not in browser.driver.current_url
    assert browser.css("nav.sidebar")
    browser.logout()
    browser.open("/")
    assert "/login" in browser.driver.current_url


def test_user_does_not_see_admin_navigation(browser):
    browser.login(USER)
    assert not browser.css("nav.sidebar a[href^='/admin']")


def test_admin_sees_admin_navigation(browser):
    browser.login(ADMIN)
    assert browser.css("nav.sidebar a[href^='/admin']")


def test_user_cannot_open_admin_pages(browser):
    browser.login(USER)
    browser.open("/admin/users")
    assert browser.css("nav.sidebar")  # still the app, not the admin page
    assert "/admin/users" not in browser.driver.current_url or "403" in browser.text or "orbidden" in browser.text
