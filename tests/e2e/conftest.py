"""Browser (Selenium + Firefox) tests of the running mcprack web UI.

Not part of the normal `pytest` run: start them with `make e2e` or
`E2E=1 pytest tests/e2e`. They need Firefox and geckodriver.

A real mcprack is served from a thread (werkzeug) over a throw-away SQLite
database seeded with a fictitious admin, a user and a few MCP servers.
Nothing touches /var/lib/mcprack or any real instance.

Environment:
  E2E=1               enable the suite (otherwise every test is skipped)
  E2E_HEADED=1        show the browser window
  E2E_FIREFOX         Firefox binary (default: whatever geckodriver finds)
  SCREENSHOTS_DIR     where tests/e2e/test_screenshots.py writes the PNG files
                      for the documentation (default: tests/e2e/screenshots)
"""

from __future__ import annotations

import os
import threading
from datetime import datetime
from pathlib import Path

import pytest
from werkzeug.serving import make_server

from e2e_seed import ADMIN, FIRST_SERVER_UUID, LLM_BACKENDS, LLM_MODELS, LLM_UPSTREAM_BASE_URL, SERVERS, USER  # noqa: E402,F401


def pytest_collection_modifyitems(config, items):
    if os.environ.get("E2E") == "1":
        return
    skip = pytest.mark.skip(reason="browser tests: run `make e2e` (E2E=1, needs Firefox + geckodriver)")
    for item in items:
        if "tests/e2e" in str(item.fspath).replace("\\", "/"):
            item.add_marker(skip)


@pytest.fixture(scope="session")
def live_app(tmp_path_factory):
    from mcprack.app import create_app
    from mcprack.config import Config
    from mcprack.extensions import db
    from mcprack.models import LlmBackend, LlmBackendModel, LlmModel, McpServer, User, UserServerSelection

    root = tmp_path_factory.mktemp("e2e")

    class E2EConfig(Config):
        TESTING = False
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{root / 'mcprack-e2e.db'}"
        SECRET_KEY = "e2e-secret-key-not-for-production"
        SESSION_COOKIE_SECURE = False  # plain http on 127.0.0.1
        REMEMBER_COOKIE_SECURE = False
        RATELIMIT_ENABLED = False
        MFA_REQUIRED_FOR_ADMINS = False
        STRICT_SERVER_PERMISSIONS = False
        DEMO_MODE = False
        AUDIT_MIRROR_STDERR = False
        AUDIT_LOG_FILE = "off"
        CHAT_ARTIFACT_DIR = str(root / "chat-artifacts")
        BITWARDENCLI_APPDATA_DIR = str(root / "bw")
        LLM_UPSTREAM_BASE_URL = LLM_UPSTREAM_BASE_URL

    from mcprack import installer, user_proxy

    user_proxy.STATE_DIR = root / "user-proxies"
    installer.STATE_DIR = root / "installs"

    app = create_app(E2EConfig)
    with app.app_context():
        db.create_all()
        admin = User(username=ADMIN[0], email="jana.admin@example.test", first_name="Jana", last_name="Adminová",
                     auth_type="local", is_admin=True)
        admin.set_password(ADMIN[1])
        user = User(username=USER[0], email="petr@example.test", first_name="Petr", last_name="Uživatel",
                    auth_type="local", is_admin=False)
        user.set_password(USER[1])
        db.session.add_all([admin, user])
        servers = []
        for name, label, category, description in SERVERS:
            srv = McpServer(name=name, label=label, category=category, description=description,
                            transport="http", url=f"http://127.0.0.1:9/{name}/mcp", enabled=True)
            servers.append(srv)
        servers[0].uuid = FIRST_SERVER_UUID
        db.session.add_all(servers)
        for alias, context, (p_in, p_out, p_cache), enabled, default in LLM_MODELS:
            db.session.add(LlmModel(alias=alias, upstream_model=alias, context_window=context, price_input=p_in,
                                    price_output=p_out, price_cache_read=p_cache, enabled=enabled,
                                    is_default=default, sort=len(LLM_MODELS),
                                    upstream_seen_at=datetime(2026, 12, 9, 20, 10)))
        for name, base_url, parallel, models in LLM_BACKENDS:
            backend = LlmBackend(name=name, base_url=base_url, max_parallel=parallel, from_env=not base_url,
                                 last_sync_at=datetime(2026, 12, 9, 20, 10))
            backend.models = [LlmBackendModel(upstream_model=m) for m in models]
            db.session.add(backend)
        db.session.commit()
        for srv in servers[:2]:
            db.session.add(UserServerSelection(user_id=user.id, server_id=srv.id))
        db.session.commit()

    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    app.config["E2E_BASE_URL"] = f"http://127.0.0.1:{server.server_port}"
    yield app
    server.shutdown()


@pytest.fixture(scope="session")
def base_url(live_app):
    return live_app.config["E2E_BASE_URL"]


@pytest.fixture(scope="session")
def _driver_factory():
    import shutil

    from selenium import webdriver
    from selenium.webdriver.firefox.options import Options
    from selenium.webdriver.firefox.service import Service

    geckodriver = os.environ.get("GECKODRIVER") or shutil.which("geckodriver")
    if not geckodriver:
        pytest.skip("geckodriver not found (apt install firefox-esr geckodriver, or set GECKODRIVER)")

    drivers = []

    def make(locale: str = "en-US", width: int = 1440, height: int = 900):
        options = Options()
        if not os.environ.get("E2E_HEADED"):
            options.add_argument("-headless")
        if os.environ.get("E2E_FIREFOX"):
            options.binary_location = os.environ["E2E_FIREFOX"]
        options.set_preference("intl.accept_languages", locale)
        drv = webdriver.Firefox(options=options, service=Service(geckodriver))
        drv.set_window_size(width, height)
        drv.implicitly_wait(0)
        drivers.append(drv)
        return drv

    yield make
    for drv in drivers:
        try:
            drv.quit()
        except Exception:
            pass


class Browser:
    """Thin helper around a WebDriver: navigation, login, waiting, screenshots."""

    def __init__(self, driver, base_url):
        self.driver = driver
        self.base_url = base_url.rstrip("/")

    def open(self, path: str):
        self.driver.get(self.base_url + path)
        return self

    def locale(self, code: str):
        """Switch the UI language (session based) and stay on the current page."""
        self.driver.get(f"{self.base_url}/set-locale/{code}")
        return self

    def login(self, creds):
        from selenium.webdriver.common.by import By

        self.driver.delete_all_cookies()
        self.open("/login")
        self.driver.find_element(By.ID, "username").send_keys(creds[0])
        self.driver.find_element(By.ID, "password").send_keys(creds[1])
        self.driver.find_element(By.CSS_SELECTOR, "form button[type=submit], form input[type=submit]").click()
        self.wait_url_not("/login")
        return self

    def logout(self):
        self.open("/logout")
        return self

    def wait_url_not(self, fragment: str, timeout: int = 10):
        from selenium.webdriver.support.ui import WebDriverWait

        WebDriverWait(self.driver, timeout).until(lambda d: fragment not in d.current_url.split("?")[0])

    def css(self, selector: str):
        from selenium.webdriver.common.by import By

        return self.driver.find_elements(By.CSS_SELECTOR, selector)

    def wait_css(self, selector: str, timeout: int = 10):
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.webdriver.support.ui import WebDriverWait

        return WebDriverWait(self.driver, timeout).until(EC.visibility_of_element_located((By.CSS_SELECTOR, selector)))

    @property
    def text(self) -> str:
        from selenium.webdriver.common.by import By

        return self.driver.find_element(By.TAG_NAME, "body").text

    def screenshot(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.driver.save_screenshot(str(path))
        return path


@pytest.fixture(scope="session")
def _shared_driver(_driver_factory):
    return _driver_factory()


@pytest.fixture
def browser(_shared_driver, base_url):
    """One Firefox for the whole run (starting it is slow); every test starts signed out."""
    _shared_driver.delete_all_cookies()
    yield Browser(_shared_driver, base_url)
    _shared_driver.delete_all_cookies()


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.when == "call" and report.failed and "browser" in getattr(item, "fixturenames", ()):
        browser = item.funcargs.get("browser")
        if browser is not None:
            out = Path(os.environ.get("E2E_FAILURES_DIR", "tests/e2e/failures"))
            try:
                browser.screenshot(out / f"{item.name}.png")
            except Exception:
                pass
