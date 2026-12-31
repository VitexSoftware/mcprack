"""The thread-count warning on the LLM diagnostics page (capacity.py)."""

import sys

from mcprack import capacity
from mcprack.extensions import db
from mcprack.models import McpServer, User, UserServerSelection

UNIT = ["/usr/bin/gunicorn", "--bind", "127.0.0.1:8912", "--workers", "4", "--threads", "8", "wsgi:application"]


def test_size_from_the_command_line():
    assert capacity.gunicorn_size(UNIT, {}) == (4, 8)
    # the command line wins over GUNICORN_CMD_ARGS; defaults are 1 and 1
    assert capacity.gunicorn_size(UNIT, {"GUNICORN_CMD_ARGS": "--threads 99"}) == (4, 8)
    assert capacity.gunicorn_size(["gunicorn", "-w2", "app"], {"GUNICORN_CMD_ARGS": "--threads=16"}) == (2, 16)
    assert capacity.gunicorn_size(["gunicorn", "app"], {}) == (1, 1)
    assert capacity.gunicorn_size(["flask", "run"], {}) is None


def test_report_counts_llm_slots_and_the_largest_selection(app):
    user = User(username="alice", auth_type="local")
    db.session.add(user)
    servers = [McpServer(name=f"s{i}", label=f"S{i}", transport="stdio", command="/bin/true", enabled=i < 10) for i in range(11)]
    db.session.add_all(servers)
    db.session.flush()
    db.session.add_all(UserServerSelection(user_id=user.id, server_id=s.id) for s in servers)
    db.session.commit()

    report = capacity.thread_report(6, size=(4, 8))
    assert (report["servers"], report["aggregate"], report["required"]) == (10, 31, 41)
    assert not report["enough"] and report["suggested_threads"] == 11
    assert capacity.thread_report(6, size=(4, 11))["enough"]


def test_warning_on_the_diagnostics_page(app, client, monkeypatch):
    admin = User(username="root", auth_type="local", is_admin=True)
    admin.set_password("pw")
    db.session.add(admin)
    db.session.commit()
    client.post("/login", data={"username": "root", "password": "pw"})

    monkeypatch.setattr(sys, "argv", ["gunicorn", "--threads", "1", "app"])
    page = client.get("/admin/llm/diagnostics").get_data(as_text=True)
    assert "GUNICORN_THREADS is too small" in page and "Environment=GUNICORN_THREADS=" in page

    monkeypatch.setattr(sys, "argv", ["gunicorn", "--threads", "64", "app"])
    assert "is too small" not in client.get("/admin/llm/diagnostics").get_data(as_text=True)
