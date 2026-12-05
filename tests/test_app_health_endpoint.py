from unittest.mock import patch

from mcprack.app import create_app
from mcprack.extensions import db

from conftest import TestConfig


def test_health_endpoint_is_unauthenticated_and_reports_ok(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["status"] == "ok"
    assert data["checks"]["database"] is True


def test_health_endpoint_leaks_no_config_values(client):
    resp = client.get("/health")
    body = resp.data.decode()
    assert "BW_" not in body
    assert "SECRET_KEY" not in body
    assert "sqlite" not in body.lower()
    assert "://" not in body


def test_health_endpoint_reports_degraded_on_db_failure(client):
    with patch("mcprack.extensions.db.session.execute", side_effect=RuntimeError("db down")):
        resp = client.get("/health")
    assert resp.status_code == 503
    data = resp.get_json()
    assert data["status"] == "degraded"
    assert data["checks"]["database"] is False


def test_health_endpoint_recovers_from_closed_pooled_connection(tmp_path):
    class FileDatabaseConfig(TestConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'health.db'}"

    application = create_app(FileDatabaseConfig)
    try:
        with application.app_context():
            with db.engine.connect() as connection:
                driver_connection = connection.connection.driver_connection
            # Simulate the database closing a connection while it is idle in the pool.
            driver_connection.close()

        response = application.test_client().get("/health")
        assert response.status_code == 200
        assert response.get_json()["checks"]["database"] is True
    finally:
        with application.app_context():
            db.session.remove()
            db.engine.dispose()
