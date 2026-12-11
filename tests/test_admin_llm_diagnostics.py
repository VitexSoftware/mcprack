import re
from unittest.mock import patch

from mcprack.extensions import db
from mcprack.models import LlmModel, User


def _login_admin(client, app):
    with app.app_context():
        admin = User(username="admin", auth_type="local", is_admin=True)
        admin.set_password("adminpass")
        db.session.add(admin)
        db.session.commit()
    client.post("/login", data={"username": "admin", "password": "adminpass"})


def _configure_local_upstream(app, key="super-secret"):
    app.config["LLM_UPSTREAM_BASE_URL"] = "http://llm.example.test:8080/v1"
    app.config["LLM_UPSTREAM_API_KEY"] = key
    app.config["LLM_UPSTREAM_API_KEY_FILE"] = ""
    app.config["LLM_OPENROUTER_API_KEY"] = ""
    app.config["LLM_OPENROUTER_API_KEY_FILE"] = ""


def test_llm_diagnostics_is_admin_only(client):
    response = client.get("/admin/llm/diagnostics")

    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


def test_llm_diagnostics_lists_sources_without_the_api_key(app, client):
    _configure_local_upstream(app)
    _login_admin(client, app)

    response = client.get("/admin/llm/diagnostics")

    assert response.status_code == 200
    assert b"http://llm.example.test:8080/v1" in response.data
    assert b"local" in response.data
    assert b"super-secret" not in response.data


def test_llm_diagnostics_says_when_no_source_is_configured(app, client):
    app.config["LLM_UPSTREAM_BASE_URL"] = ""
    app.config["LLM_OPENROUTER_API_KEY"] = ""
    app.config["LLM_OPENROUTER_API_KEY_FILE"] = ""
    _login_admin(client, app)

    response = client.get("/admin/llm/diagnostics")

    assert response.status_code == 200
    assert b"No source LLM is configured" in response.data


def test_llm_diagnostics_probe_reports_reachable_source(app, client):
    _configure_local_upstream(app)
    _login_admin(client, app)

    with patch(
        "mcprack.llm_gateway._upstream_get",
        return_value={"data": [{"id": "model-a"}, {"id": "model-b"}]},
    ):
        response = client.post("/admin/llm/diagnostics")

    assert response.status_code == 200
    assert b"reachable" in response.data
    assert b"model-a" in response.data


def test_llm_diagnostics_probe_reports_a_failure(app, client):
    _configure_local_upstream(app)
    _login_admin(client, app)

    with patch("mcprack.llm_gateway._upstream_get", side_effect=OSError("connection refused")):
        response = client.post("/admin/llm/diagnostics")

    assert response.status_code == 200
    assert b"failed" in response.data
    assert b"connection refused" in response.data


def test_llm_diagnostics_counts_catalog_models_per_provider(app, client):
    _configure_local_upstream(app)
    with app.app_context():
        db.session.add_all([
            LlmModel(alias="a", upstream_model="a", provider="local", enabled=True, available=True),
            LlmModel(alias="b", upstream_model="b", provider="local", enabled=False, available=True),
            LlmModel(alias="c", upstream_model="c", provider="openrouter", enabled=True, available=False),
        ])
        db.session.commit()
    _login_admin(client, app)

    response = client.get("/admin/llm/diagnostics")

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    # columns: total / available upstream / enabled
    assert re.search(r"<code>local</code>.*?<td>2</td>\s*<td>2</td>\s*<td>1</td>", html, re.S)
    assert re.search(r"<code>openrouter</code>.*?<td>1</td>\s*<td>0</td>\s*<td>0</td>", html, re.S)
    assert "not configured" in html  # openrouter has models but no key
