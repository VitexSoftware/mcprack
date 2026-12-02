"""vitex#268: an agent learns from mcprack_get_configuration_schema which keys a
server needs, of what type and with which default, and what is still missing."""

import json

from mcprack import env_detection
from mcprack.extensions import db
from mcprack.models import McpServer, User, UserServerPermission

ABRAFLEXI_MANIFEST = {
    "name": "io.github.Vitexus/abraflexi",
    "description": "MCP server for AbraFlexi ERP.",
    "packages": [
        {
            "environmentVariables": [
                {"name": "ABRAFLEXI_URL", "description": "Server URL", "isRequired": True,
                 "format": "string", "placeholder": "https://demo.flexibee.eu:5434"},
                {"name": "ABRAFLEXI_COMPANY", "description": "Company code", "isRequired": True, "format": "string"},
                {"name": "ABRAFLEXI_LOGIN", "description": "User", "isRequired": True, "format": "string"},
                {"name": "ABRAFLEXI_PASSWORD", "description": "Password", "isRequired": True,
                 "isSecret": True, "format": "string"},
                {"name": "READ_ONLY", "description": "Read only", "format": "boolean",
                 "default": "true", "choices": ["true", "false"]},
                {"name": "ABRAFLEXI_TIMEOUT", "description": "Timeout", "format": "number", "default": "300"},
            ]
        }
    ],
}


def _setup(app, tmp_path, monkeypatch, **server_kw):
    app.config["BW_SERVER"] = ""  # local encrypted store
    directory = tmp_path / "mcp-server-abraflexi"
    directory.mkdir()
    (directory / "server.json").write_text(json.dumps(ABRAFLEXI_MANIFEST))
    monkeypatch.setattr(env_detection, "MANIFEST_DIRS", (str(tmp_path), str(tmp_path / "manifests")))
    with app.app_context():
        user = User(username="alice", is_admin=False)
        user.set_password("pw-long-enough-123")
        db.session.add(user)
        server = McpServer(
            name="mcp-server-abraflexi", label="AbraFlexi", transport="stdio",
            command="/usr/bin/mcp-server-abraflexi", enabled=True, allow_user_override=True, **server_kw,
        )
        db.session.add(server)
        db.session.commit()
        db.session.add(UserServerPermission(user_id=user.id, server_id=server.id, is_allowed=True))
        db.session.commit()
        return server.id


def _login(client):
    client.post("/login", data={"username": "alice", "password": "pw-long-enough-123"})


def test_schema_reports_types_defaults_and_what_is_missing(app, client, tmp_path, monkeypatch):
    server_id = _setup(app, tmp_path, monkeypatch)
    _login(client)

    data = client.get(f"/api/v1/servers/{server_id}/configuration-schema").get_json()["data"]

    props = {item["key"]: item for item in data["properties"]}
    assert data["description"] == "MCP server for AbraFlexi ERP."
    assert props["ABRAFLEXI_URL"]["type"] == "string"
    assert props["ABRAFLEXI_URL"]["required"] is True
    assert props["ABRAFLEXI_URL"]["placeholder"] == "https://demo.flexibee.eu:5434"
    assert props["ABRAFLEXI_PASSWORD"]["sensitive"] is True
    assert props["READ_ONLY"]["type"] == "boolean"
    assert props["READ_ONLY"]["default"] == "true"
    assert props["READ_ONLY"]["choices"] == ["true", "false"]
    assert props["ABRAFLEXI_TIMEOUT"]["type"] == "number"
    assert data["configured"] == []
    assert data["missing_required"] == [
        "ABRAFLEXI_COMPANY", "ABRAFLEXI_LOGIN", "ABRAFLEXI_PASSWORD", "ABRAFLEXI_URL",
    ]
    assert data["ready"] is False


def test_schema_is_ready_once_required_keys_are_set_and_leaks_no_values(app, client, tmp_path, monkeypatch):
    server_id = _setup(app, tmp_path, monkeypatch, env_config_json='{"ABRAFLEXI_URL": "https://erp.example"}')
    _login(client)

    resp = client.put(
        f"/api/v1/me/overrides/{server_id}",
        json={
            "env": {"ABRAFLEXI_COMPANY": "acme", "ABRAFLEXI_LOGIN": "bob",
                    "ABRAFLEXI_PASSWORD": "hunter2-secret", "READ_ONLY": False, "ABRAFLEXI_TIMEOUT": 60},
            "secret_keys": ["ABRAFLEXI_PASSWORD"],
        },
    )
    assert resp.status_code == 200, resp.get_json()

    raw = client.get(f"/api/v1/servers/{server_id}/configuration-schema").get_data(as_text=True)
    data = json.loads(raw)["data"]
    assert data["missing_required"] == []  # URL comes from the administrator
    assert data["ready"] is True
    assert "ABRAFLEXI_PASSWORD" in data["configured"]
    assert "hunter2-secret" not in raw
    assert "acme" not in raw


def test_values_are_checked_against_the_declared_type(app, client, tmp_path, monkeypatch):
    server_id = _setup(app, tmp_path, monkeypatch)
    _login(client)

    for env, word in (
        ({"READ_ONLY": "maybe"}, "READ_ONLY"),
        ({"ABRAFLEXI_TIMEOUT": "five minutes"}, "ABRAFLEXI_TIMEOUT"),
    ):
        resp = client.put(f"/api/v1/me/overrides/{server_id}", json={"env": env})
        assert resp.status_code == 400
        error = resp.get_json()["error"]
        assert error["code"] == "invalid_env"
        assert word in error["message"]

    ok = client.put(f"/api/v1/me/overrides/{server_id}", json={"env": {"READ_ONLY": "false", "ABRAFLEXI_TIMEOUT": "2.5"}})
    assert ok.status_code == 200, ok.get_json()


def test_manifest_format_becomes_type():
    results = env_detection._env_vars_from_manifest_dict(ABRAFLEXI_MANIFEST)
    by_name = {item["name"]: item for item in results}
    assert by_name["READ_ONLY"]["type"] == "boolean"
    assert by_name["ABRAFLEXI_TIMEOUT"]["type"] == "number"
    assert "placeholder" not in by_name["ABRAFLEXI_PASSWORD"]
    unknown = env_detection._env_vars_from_manifest_dict({"environmentVariables": [{"name": "X", "format": "weird"}]})
    assert unknown[0]["type"] == "string"
