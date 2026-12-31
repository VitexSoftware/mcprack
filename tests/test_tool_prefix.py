"""Stable aggregate tool prefixes (vitex#218)."""

import pytest

from mcprack import tool_prefix
from mcprack.extensions import db
from mcprack.models import McpServer


@pytest.mark.parametrize("name, prefix", [
    ("mcp-server-cnb-cache", "cnb_cache"),
    ("mcprack-management", "management"),
    ("mcp-server-email", "email"),
    ("mcprack-mcp-server-abraflexi", "abraflexi"),
    ("zabbix-mcp-server", "zabbix"),
    ("Jenkins", "jenkins"),
    ("2fa-tool", "s_2fa_tool"),
    ("mcp", "mcp"),
    ("---", "server"),
    ("a-very-long-server-name-that-goes-on-and-on", "a_very_long_server_name"),
])
def test_derive(name, prefix):
    assert tool_prefix.derive(name) == prefix
    assert tool_prefix.error(prefix) is None


def test_unique_adds_a_number_and_keeps_the_length():
    assert tool_prefix.unique("mcp-server-email", {"email"}) == "email_2"
    assert tool_prefix.unique("mcp-server-email", {"email", "email_2"}) == "email_3"
    long = tool_prefix.derive("a-very-long-server-name-that-goes-on-and-on")
    assert tool_prefix.unique("a-very-long-server-name-that-goes-on-and-on", {long}) == "a_very_long_server_nam_2"


@pytest.mark.parametrize("bad", ["", "Bad", "1abc", "a__b", "abc_", "a" * 25, "a-b", None])
def test_invalid_prefixes(bad):
    assert tool_prefix.error(bad)


def test_a_new_server_gets_a_unique_prefix_that_survives_a_rename(app):
    with app.app_context():
        first = McpServer(name="mcp-server-email", label="E", transport="stdio", command="/bin/true")
        db.session.add(first)
        db.session.commit()
        second = McpServer(name="email", label="E2", transport="stdio", command="/bin/true")
        db.session.add(second)
        db.session.commit()
        assert (first.tool_prefix, second.tool_prefix) == ("email", "email_2")
        first.name = "mcp-server-mail"
        db.session.commit()
        assert db.session.get(McpServer, first.id).tool_prefix == "email"


def test_api_changes_the_prefix_with_validation(app, client):
    from mcprack.models import User

    with app.app_context():
        admin = User(username="boss", auth_type="local", is_admin=True)
        admin.set_password("boss-long-password-1")
        a = McpServer(name="mcp-server-email", label="E", transport="stdio", command="/bin/true")
        b = McpServer(name="mcp-server-judr", label="J", transport="stdio", command="/bin/true")
        db.session.add_all([admin, a, b])
        db.session.commit()
        a_id = a.id
    client.post("/login", data={"username": "boss", "password": "boss-long-password-1"})
    assert client.get(f"/api/v1/admin/servers/{a_id}").get_json()["data"]["tool_prefix"] == "email"
    assert client.put(f"/api/v1/admin/servers/{a_id}", json={"tool_prefix": "Bad"}).status_code == 400
    assert client.put(f"/api/v1/admin/servers/{a_id}", json={"tool_prefix": "mcprack"}).status_code == 400
    taken = client.put(f"/api/v1/admin/servers/{a_id}", json={"tool_prefix": "judr"})
    assert taken.status_code == 409
    ok = client.put(f"/api/v1/admin/servers/{a_id}", json={"tool_prefix": "mail"})
    assert ok.status_code == 200 and ok.get_json()["data"]["tool_prefix"] == "mail"
    assert any("renames every tool" in w for w in ok.get_json()["data"]["warnings"])


def test_the_stable_tools_prefix_is_reserved():
    assert tool_prefix.error("mcprack")
    assert tool_prefix.unique("mcprack", set()) == "mcprack_2"
    assert tool_prefix.unique("mcp-server-mcprack", {"mcprack_2"}) == "mcprack_3"


def test_a_server_from_before_the_reservation_is_renamed(app, caplog):
    from mcprack import catalog

    with app.app_context():
        server = McpServer(name="mcprack", label="M", transport="stdio", command="/bin/true",
                           tool_prefix="mcprack")
        db.session.add(server)
        db.session.commit()
        with caplog.at_level("WARNING", logger="mcprack.catalog"):
            catalog._ensure_tool_prefixes([server])
        assert db.session.get(McpServer, server.id).tool_prefix == "mcprack_2"
        assert "is reserved; renamed to mcprack_2" in caplog.text
