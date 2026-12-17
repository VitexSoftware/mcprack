"""A user clicks together a second instance of a server and gives it an icon."""

import base64

from selenium.webdriver.common.by import By

from e2e_seed import USER

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def _click(browser, selector):
    """Submit and wait until the next page has replaced this one."""
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait

    button = browser.wait_css(selector)
    browser.driver.execute_script("arguments[0].scrollIntoView({block: 'center'})", button)
    button.click()
    WebDriverWait(browser.driver, 10).until(EC.staleness_of(button))


def test_create_instance_and_upload_icon(browser, tmp_path):
    browser.login(USER)
    browser.open("/servers")
    browser.driver.get(browser.css("a[href^='/server/']")[0].get_attribute("href"))
    parent_url = browser.driver.current_url

    browser.wait_css("#short_name").send_keys("finance")
    _click(browser, "#instances button[type=submit]")
    assert "/override/" in browser.driver.current_url  # straight to its configuration
    browser.driver.get(parent_url)
    browser.driver.get(browser.css("#instances li a")[0].get_attribute("href"))
    assert "_finance__" in browser.text

    icon = tmp_path / "icon.png"
    icon.write_bytes(PNG)
    browser.driver.find_element(By.CSS_SELECTOR, "#own-icon input[type=file]").send_keys(str(icon))
    _click(browser, "#own-icon button[type=submit]")
    assert "Your icon was saved." in browser.text
    assert browser.css("#own-icon form[action$='/icon/delete']")
    assert "Internal Server Error" not in browser.text

    # leave the shared session database as the other tests expect it
    browser.driver.execute_script("window.confirm = () => true")
    _click(browser, "form[action$='/delete'][data-confirm] button")
    assert "_finance__" not in browser.text
