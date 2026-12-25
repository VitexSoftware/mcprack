"""Admin → LLM models: enabling and pricing a model in the web UI."""

import json

import pytest

from mcprack.extensions import db
from mcprack.models import LlmModel, User, UserLlmModel


@pytest.fixture
def admin(client):
    with client.application.app_context():
        user = User(username="admin", auth_type="local", is_admin=True)
        user.set_password("adminpass")
        db.session.add(user)
        db.session.add(LlmModel(alias="new-model", upstream_model="new-model", enabled=False))
        db.session.add(LlmModel(alias="auto-model", upstream_model="auto", price_auto=True,
                                price_input=1.0, price_output=2.0))
        db.session.commit()
    client.post("/login", data={"username": "admin", "password": "adminpass"})
    return client


def _id(app, alias):
    with app.app_context():
        return LlmModel.query.filter_by(alias=alias).one().id


def _row(app, alias):
    with app.app_context():
        return LlmModel.query.filter_by(alias=alias).one()


def test_list_links_to_edit_form(admin, app):
    page = admin.get("/admin/llm").get_data(as_text=True)
    assert f"/admin/llm/{_id(app, 'new-model')}/edit" in page


def test_edit_enables_and_prices_a_model(admin, app):
    resp = admin.post(f"/admin/llm/{_id(app, 'new-model')}/edit", data={
        "enabled": "on", "price_input": "0.5", "price_output": "4,5", "price_cache_read": "0.05",
        "context_window": "32768", "reasoning_efforts": "Low, high", "thinking_toggle": "on",
    })
    assert resp.status_code == 302
    model = _row(app, "new-model")
    assert model.enabled and model.context_window == 32768
    assert (model.price_input, model.price_output, model.price_cache_read) == (0.5, 4.5, 0.05)
    assert model.efforts() == ["low", "high"] and model.thinking_toggle
    assert not model.supports_vision


def test_edit_without_enabled_checkbox_disables(admin, app):
    admin.post(f"/admin/llm/{_id(app, 'auto-model')}/edit", data={"price_auto": "on",
               "price_input": "1", "price_output": "2"})
    assert not _row(app, "auto-model").enabled


def test_manual_price_change_turns_off_automatic_pricing(admin, app):
    admin.post(f"/admin/llm/{_id(app, 'auto-model')}/edit", data={
        "enabled": "on", "price_auto": "on", "price_input": "3", "price_output": "2"})
    model = _row(app, "auto-model")
    assert model.price_input == 3.0 and model.price_auto is False


def test_unchanged_prices_keep_automatic_pricing(admin, app):
    admin.post(f"/admin/llm/{_id(app, 'auto-model')}/edit", data={
        "enabled": "on", "price_auto": "on", "price_input": "1", "price_output": "2"})
    assert _row(app, "auto-model").price_auto is True


def test_invalid_number_is_rejected_and_nothing_saved(admin, app):
    resp = admin.post(f"/admin/llm/{_id(app, 'new-model')}/edit", data={
        "enabled": "on", "price_input": "abc"})
    assert resp.status_code == 400
    assert not _row(app, "new-model").enabled


def test_gone_upstream_model_cannot_be_enabled(admin, app):
    with app.app_context():
        LlmModel.query.filter_by(alias="new-model").one().available = False
        db.session.commit()
    resp = admin.post(f"/admin/llm/{_id(app, 'new-model')}/edit", data={"enabled": "on"})
    assert resp.status_code == 400
    assert not _row(app, "new-model").enabled


def test_default_model_switches(admin, app):
    with app.app_context():
        LlmModel.query.filter_by(alias="auto-model").one().is_default = True
        db.session.commit()
    admin.post(f"/admin/llm/{_id(app, 'new-model')}/edit", data={"enabled": "on", "is_default": "on"})
    assert _row(app, "new-model").is_default and not _row(app, "auto-model").is_default


def test_non_admin_is_refused(client, app):
    with app.app_context():
        user = User(username="bob", auth_type="local")
        user.set_password("pw")
        db.session.add(user)
        db.session.add(LlmModel(alias="m", upstream_model="m"))
        db.session.commit()
    client.post("/login", data={"username": "bob", "password": "pw"})
    mid = _id(app, "m")
    assert client.post(f"/admin/llm/{mid}/edit", data={"price_input": "9"}).status_code in (302, 401, 403)
    assert _row(app, "m").price_input == 0.0  # untouched


def test_list_switch_enables_and_disables_a_model(admin, app):
    model_id = _id(app, "new-model")
    assert f"/admin/llm/{model_id}/state" in admin.get("/admin/llm").get_data(as_text=True)
    assert admin.post(f"/admin/llm/{model_id}/state", data={"state": "on"}).get_json()["enabled"] is True
    assert _row(app, "new-model").enabled
    assert admin.post(f"/admin/llm/{model_id}/state", data={"state": "off"}).get_json()["enabled"] is False
    assert not _row(app, "new-model").enabled
    assert admin.post(f"/admin/llm/{model_id}/state", data={"state": "?"}).status_code == 400


def test_list_switch_refuses_a_model_gone_upstream(admin, app):
    with app.app_context():
        LlmModel.query.filter_by(alias="new-model").one().available = False
        db.session.commit()
    resp = admin.post(f"/admin/llm/{_id(app, 'new-model')}/state", data={"state": "on"})
    assert resp.status_code == 409
    assert not _row(app, "new-model").enabled


def test_list_switch_needs_a_fresh_sign_in(admin, app):
    app.config["ADMIN_REAUTH_SECONDS"] = 600
    with admin.session_transaction() as session:
        session["reauth_at"] = 0
    resp = admin.post(f"/admin/llm/{_id(app, 'new-model')}/state", data={"state": "on"})
    assert resp.status_code == 302 and "reauth" in resp.headers["Location"]
    assert not _row(app, "new-model").enabled


def _chat_windows(client):
    html = client.get("/admin/llm").get_data(as_text=True)
    start = html.index("data-windows='") + len("data-windows='")
    return json.loads(html[start:html.index("'", start)])


@pytest.fixture
def gateway(admin, app):
    app.config.update(LLM_UPSTREAM_BASE_URL="http://llm.test:8080/v1", LLM_UPSTREAM_API_KEY="k")
    return admin


def test_open_chats_button_lists_only_models_the_admin_can_use(gateway, app):
    # new-model is disabled, auto-model is the only usable one
    assert [w["id"] for w in _chat_windows(gateway)] == ["auto-model"]
    assert _chat_windows(gateway)[0]["url"] == "/chat/?model=auto-model&new=1"
    body = gateway.post(f"/admin/llm/{_id(app, 'new-model')}/state", data={"state": "on"}).get_json()
    assert sorted(w["id"] for w in body["chat_windows"]) == ["auto-model", "new-model"]
    with app.app_context():
        user = User.query.filter_by(username="admin").one()
        db.session.add(UserLlmModel(user_id=user.id, model_id=_id(app, "new-model")))
        db.session.commit()
    assert [w["id"] for w in _chat_windows(gateway)] == ["new-model"]


def test_open_chats_button_is_disabled_without_chat_access(gateway, app):
    with app.app_context():
        User.query.filter_by(username="admin").one().chat_allowed = False
        db.session.commit()
    assert _chat_windows(gateway) == []
    assert "disabled>" in gateway.get("/admin/llm").get_data(as_text=True).split('id="llm-open-chats"')[1][:600]
