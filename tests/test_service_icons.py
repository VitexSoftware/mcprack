"""The logo of the target service next to the package icon (vitex#358)."""

import json

import pytest

from mcprack import appstream_icons, manifest, server_info

from test_catalog_view import _add_enabled_server, _login as _sign_in


@pytest.fixture
def icons(tmp_path, monkeypatch):
    """A package icon and a service logo in a throw-away icon theme."""
    package = tmp_path / "logo-test.svg"
    package.write_text('<svg xmlns="http://www.w3.org/2000/svg" id="package"/>')
    service = tmp_path / "logo-test-service.svg"
    service.write_text('<svg xmlns="http://www.w3.org/2000/svg" id="service"/>')
    monkeypatch.setattr(appstream_icons, "_ICON_DIRS", (str(tmp_path),))
    monkeypatch.setattr(appstream_icons, "_SAFE_PREFIXES", (str(tmp_path.resolve()),))
    monkeypatch.setattr(appstream_icons, "resolve_server_icon_path", lambda server: str(package))
    declared = {"_meta": {manifest.PUBLISHER_KEY: {manifest.EXTENSION_KEY: {"serviceIcon": "logo-test-service"}}}}
    monkeypatch.setattr(server_info, "load_manifest", lambda server: declared)
    server_info._service_icon_cache.clear()
    yield declared
    server_info._service_icon_cache.clear()


def _login(app, client):
    _sign_in(client)
    return _add_enabled_server(app, "logo-test")


@pytest.mark.parametrize("name", ["../x", "/etc/passwd", "a/b", "..", "", None, 5])
def test_icon_name_must_not_be_a_path(name):
    assert appstream_icons.resolve_icon_name(name) is None


def test_service_logo_is_served_and_package_icon_on_request(app, client, icons):
    server_id = _login(app, client)
    assert b'id="service"' in client.get(f"/icon/server/{server_id}").data
    assert b'id="package"' in client.get(f"/icon/server/{server_id}?kind=package").data


def test_without_service_icon_the_package_icon_is_served(app, client, icons):
    icons.clear()
    server_id = _login(app, client)
    assert b'id="package"' in client.get(f"/icon/server/{server_id}").data


def test_schema_accepts_an_icon_name_only():
    schema = manifest.schema()["definitions"]["VitexExtension"]["properties"]["serviceIcon"]
    import jsonschema

    jsonschema.validate("mcp-server-abraflexi-service", schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate("a/b", schema)
