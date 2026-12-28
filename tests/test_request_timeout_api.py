"""The user's own request timeout over the REST API, with the rules of the
server page."""

import pytest

from mcprack.extensions import db
from mcprack.models import McpServer, User, UserServerPermission, UserServerPreference


@pytest.fixture
def server_id(app, client):
    """A permitted server of a logged-in user, not necessarily overridable."""
    app.config["MCP_PROXY_USER_REQUEST_TIMEOUT_MAX"] = 600
    with app.app_context():
        server = McpServer(name="slow", label="Slow", transport="stdio", command="/bin/true",
                           enabled=True, allow_user_override=False)
        user = User(username="patient", auth_type="local")
        user.set_password("pw")
        db.session.add_all([server, user])
        db.session.commit()
        db.session.add(UserServerPermission(user_id=user.id, server_id=server.id, is_allowed=True))
        db.session.commit()
        server_id = server.id
    client.post("/login", data={"username": "patient", "password": "pw"})
    return server_id


def _url(server_id):
    return f"/api/v1/me/servers/{server_id}/request-timeout"


def test_the_timeout_is_read_saved_and_reset(app, client, server_id):
    url = _url(server_id)
    inherited = {"server_id": server_id, "request_timeout": None, "effective": 10,
                 "source": "default", "maximum": 600}
    assert client.get(url).get_json()["data"] == inherited

    saved = client.put(url, json={"request_timeout": 200})
    assert saved.status_code == 200
    assert saved.get_json()["data"] == {**inherited, "request_timeout": 200, "effective": 200, "source": "user"}
    assert client.get(url).get_json()["data"]["effective"] == 200
    # the decimal comma the server page takes
    assert client.put(url, json={"request_timeout": "1,5"}).get_json()["data"]["effective"] == 1.5

    reset = client.delete(url)
    assert reset.status_code == 200
    assert reset.get_json()["data"] == inherited


def test_the_server_value_is_reported_as_its_origin(app, client, server_id):
    with app.app_context():
        db.session.get(McpServer, server_id).request_timeout = 45
        db.session.commit()

    data = client.get(_url(server_id)).get_json()["data"]

    assert (data["request_timeout"], data["effective"], data["source"]) == (None, 45, "server")


@pytest.mark.parametrize("value", [None, 0, -1, "soon", True, [], 601, 10**400])
def test_a_wrong_value_or_one_above_the_maximum_is_refused(app, client, server_id, value):
    response = client.put(_url(server_id), json={"request_timeout": value})

    assert response.status_code == 400
    assert "600" in response.get_json()["error"]["message"]
    with app.app_context():
        assert UserServerPreference.query.count() == 0


@pytest.mark.parametrize("method", ["get", "put", "delete"])
def test_a_server_that_is_not_permitted_is_refused(app, client, server_id, method):
    with app.app_context():
        UserServerPermission.query.filter_by(server_id=server_id).delete()
        db.session.add(UserServerPermission(
            user_id=User.query.one().id, server_id=server_id, is_allowed=False))
        db.session.commit()
    kwargs = {"json": {"request_timeout": 20}} if method == "put" else {}

    response = getattr(client, method)(_url(server_id), **kwargs)

    assert response.status_code == 403
    with app.app_context():
        assert UserServerPreference.query.count() == 0


def test_head_leaves_the_saved_timeout_alone(app, client, server_id):
    """Flask adds HEAD to a GET route and no CSRF check covers it."""
    url = _url(server_id)
    client.put(url, json={"request_timeout": 200})

    assert client.head(url).status_code == 200

    assert client.get(url).get_json()["data"]["request_timeout"] == 200
