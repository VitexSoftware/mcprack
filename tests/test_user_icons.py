"""A user's own server icons (vitex#332)."""

import base64
import time

from mcprack import user_icons
from mcprack.extensions import db
from mcprack.models import McpServer

from test_api_agent_management import _create_user, _login
from test_server_instances import _create, _email

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
SVG = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


def _put(client, server_id, data):
    return client.put(
        f"/api/v1/me/servers/{server_id}/icon", json={"data_base64": base64.b64encode(data).decode()}
    )


def _uuid(app, server_id):
    with app.app_context():
        return db.session.get(McpServer, server_id).uuid


def test_upload_is_checked_by_content_and_size(app, client):
    _create_user(app, "alice")
    server_id = _email(app)
    _login(client, "alice")
    assert _put(client, server_id, b"<html><body>not a picture</body></html>").status_code == 400
    assert _put(client, server_id, PNG + b"\0" * user_icons.MAX_BYTES).status_code == 400
    assert _put(client, server_id, PNG).status_code == 200


def test_each_user_sees_their_own_icon_and_instances_inherit_it(app, client):
    _create_user(app, "alice")
    _create_user(app, "bob")
    server_id = _email(app)
    _login(client, "alice")
    _put(client, server_id, PNG)
    instance_id = _create(client, server_id).get_json()["data"]["id"]

    path = f"/icon/server/{server_id}"
    mine = client.get(path)
    assert mine.data == PNG
    assert mine.headers["X-Content-Type-Options"] == "nosniff"
    assert client.get(f"/icon/server/{instance_id}").data == PNG

    bob = app.test_client()
    _login(bob, "bob")
    assert bob.get(path).data != PNG

    assert client.delete(f"/api/v1/me/servers/{server_id}/icon").status_code == 204
    assert client.get(path).data != PNG


def test_svg_is_served_sandboxed(app, client):
    _create_user(app, "alice")
    server_id = _email(app)
    server_uuid = _uuid(app, server_id)
    _login(client, "alice")
    response = client.post(
        f"/server/{server_uuid}/icon",
        data={"icon": (__import__("io").BytesIO(SVG), "x.svg")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 302
    assert f"/icon/server/{server_id}?v=" in client.get(f"/server/{server_uuid}").data.decode()
    icon = client.get(f"/icon/server/{server_id}")
    assert icon.mimetype == user_icons.SVG
    assert "sandbox" in icon.headers["Content-Security-Policy"]
    assert icon.headers["X-Content-Type-Options"] == "nosniff"


def test_hostile_svg_prolog_is_rejected_quickly():
    started = time.monotonic()
    for data in (b" " * 200_000, b"<!---->" * 30_000 + b"x", b"<?xml ?>" + b"\n" * 200_000 + b"<"):
        assert user_icons.detect_mimetype(data) is None
    assert user_icons.detect_mimetype(b'<?xml version="1.0"?>\n<!-- a --> <!DOCTYPE svg>\n<svg/>') == user_icons.SVG
    assert user_icons.detect_mimetype(b"<!DOCTYPE svg [<!ENTITY a 'b'>]><svg/>") is None
    assert time.monotonic() - started < 2
