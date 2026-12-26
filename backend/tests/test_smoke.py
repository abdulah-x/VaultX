"""The harness itself: the right database, the right Redis, a healthy app."""
from sqlalchemy import text

from tests import conftest


def test_health_reports_every_component_healthy(client):
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "healthy", body
    assert body["components"]["database"]["status"] == "healthy"
    assert body["components"]["redis"]["status"] == "healthy"
    # Every optional router imported: a broken import would only show up here.
    unavailable = [
        name for name, feature in body["components"]["advanced_features"].items()
        if not feature["available"]
    ]
    assert unavailable == []


def test_suite_runs_on_the_migrated_test_database(db):
    assert db.execute(text("SELECT current_database()")).scalar() == conftest.TEST_DATABASE_NAME
    assert db.execute(text("SELECT version_num FROM alembic_version")).scalar()  # migrated, not create_all
    assert db.execute(text("SELECT count(*) FROM users")).scalar() == 0


def test_suite_runs_on_its_own_redis_db(redis):
    assert redis.connection_pool.connection_kwargs["db"] == conftest.TEST_REDIS_DB != 0
    redis.set("probe", "1")
    assert redis.dbsize() == 1


def test_each_test_starts_with_an_empty_redis(redis):
    assert redis.dbsize() == 0


def test_network_access_is_refused():
    import socket

    import pytest

    with pytest.raises(OSError):
        socket.create_connection(("192.0.2.1", 443), timeout=1)
    with pytest.raises(OSError):
        socket.getaddrinfo("api.binance.com", 443)
    # The guard records the attempts and fails the test that made them; these
    # two were deliberate.
    assert len(conftest.blocked_network_attempts) == 2
    conftest.blocked_network_attempts.clear()
