from e2e_seed import ADMIN, SERVERS, USER


def test_admin_server_list(browser):
    browser.login(ADMIN)
    browser.open("/admin/servers")
    for _n, label, _c, _d in SERVERS:
        assert label in browser.text


def test_admin_user_list(browser):
    browser.login(ADMIN)
    browser.open("/admin/users")
    assert USER[0] in browser.text
    assert ADMIN[0] in browser.text


def test_admin_new_server_form(browser):
    browser.login(ADMIN)
    browser.open("/admin/servers/new")
    assert browser.css("form")
    assert browser.css("[name=name]")


def test_admin_install_wizard_and_templates(browser):
    browser.login(ADMIN)
    for path in ("/admin/install", "/admin/templates", "/admin/llm", "/admin/access-requests"):
        browser.open(path)
        assert browser.css("nav.sidebar"), path
        assert "Internal Server Error" not in browser.text, path
