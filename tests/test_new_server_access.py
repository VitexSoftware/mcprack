"""A newly registered server is usable by every existing user (vitex#427)."""
import pytest

from mcprack import catalog
from mcprack.extensions import db
from mcprack.models import McpServer, User, UserServerPermission, UserServerSelection

CREATE = ["server", "create", "fresh", "--label", "Fresh", "--transport", "stdio", "--command", "/usr/bin/true"]


def _user(name, is_admin=False):
    user = User(username=name, is_admin=is_admin)
    user.set_password("password123")
    db.session.add(user)
    db.session.commit()
    return user


def _create(app):
    result = app.test_cli_runner().invoke(args=CREATE)
    assert result.exit_code == 0, result.output
    return McpServer.query.filter_by(name="fresh").one()


@pytest.mark.parametrize("strict", [True, False])
def test_new_server_is_usable_but_not_subscribed(app, strict):
    app.config["STRICT_SERVER_PERMISSIONS"] = strict
    old = McpServer(name="old", label="Old", transport="stdio", command="/usr/bin/true", enabled=True)
    db.session.add(old)
    db.session.commit()
    plain, limited = _user("plain"), _user("limited")
    db.session.add(UserServerPermission(user_id=limited.id, server_id=old.id, is_allowed=False))
    db.session.commit()

    server = _create(app)

    assert catalog._server_permission_allowed(plain.id, server.id)
    assert catalog._server_permission_allowed(limited.id, server.id)
    assert not catalog._server_permission_allowed(limited.id, old.id)
    # The new server must not narrow or widen what a user had before.
    assert catalog._server_permission_allowed(plain.id, old.id) is (not strict)
    assert UserServerSelection.query.count() == 0


def test_update_keeps_a_deny(app):
    app.config["STRICT_SERVER_PERMISSIONS"] = True
    user = _user("plain")
    server = _create(app)
    row = UserServerPermission.query.filter_by(user_id=user.id, server_id=server.id).one()
    row.is_allowed = False
    db.session.commit()

    _create(app)

    assert not catalog._server_permission_allowed(user.id, server.id)


def test_server_registered_over_the_api_is_usable(app, client):
    app.config["STRICT_SERVER_PERMISSIONS"] = True
    _user("boss", is_admin=True)
    user = _user("plain")
    client.post("/login", data={"username": "boss", "password": "password123"})

    response = client.post(
        "/api/v1/admin/servers",
        json={"name": "viaapi", "label": "Via API", "transport": "stdio", "command": "/usr/bin/true"},
    )

    assert response.status_code == 201, response.get_json()
    server = McpServer.query.filter_by(name="viaapi").one()
    assert catalog._server_permission_allowed(user.id, server.id)
