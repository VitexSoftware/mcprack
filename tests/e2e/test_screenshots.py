"""Screenshots for the documentation (docs repos mcprack-doc-en / mcprack-doc-cs).

Always over the throw-away database with fictitious accounts from conftest.py,
never over a real instance: the PNG files are committed and published.

    make screenshots           # -> $SCREENSHOTS_DIR/{en,cs}/*.png
"""

import os
from pathlib import Path

import pytest

from e2e_seed import ADMIN, FIRST_SERVER_UUID, USER

OUT = Path(os.environ.get("SCREENSHOTS_DIR", "tests/e2e/screenshots"))

# name, path, who, selector to wait for
PAGES = [
    ("login", "/login", None, "#username"),
    ("overview", "/", USER, "nav.sidebar"),
    ("servers", "/servers", USER, "nav.sidebar"),
    ("client-config", "/client-config", USER, "nav.sidebar"),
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
