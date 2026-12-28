"""Start-up checks for a deployment other people can reach (core/deployment.py),
and what reaches logs and disk when something goes wrong."""
import configparser
import logging
import stat

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from core import deployment
from core.config import settings
from database.connection import engine, health_engine
from services.backup_service import BackupService

SAFE = {
    "debug": False,
    "redis_url": "redis://:a-real-password@redis:6379/0",
    "allowed_origins": ["https://vaultx.example"],
    "frontend_url": "https://vaultx.example",
    "enable_docs": False,
    "credential_encryption_key": "set",
}


@pytest.fixture
def configured(monkeypatch):
    def configure(bind="127.0.0.1", database="postgresql://u:a-real-password@postgres:5432/x", **changes):
        monkeypatch.setenv("API_BIND", bind)
        monkeypatch.setenv("DATABASE_URL", database)
        for name, value in {**SAFE, **changes}.items():
            monkeypatch.setattr(settings, name, value)
    return configure


DEVELOPMENT = {
    "database": "postgresql://crypto_user:crypto_password@postgres:5432/crypto_portfolio",
    "redis_url": "redis://:changeme_dev_redis_password@redis:6379/0",
    "debug": True,
    "allowed_origins": ["*"],
}


@pytest.mark.parametrize("frontend", ["http://localhost:3100", "http://127.0.0.1:3100", "http://[::1]:3100", "localhost:3100", ""])
def test_the_development_defaults_work_on_this_computer(configured, caplog, frontend):
    configured(**DEVELOPMENT, frontend_url=frontend)
    with caplog.at_level(logging.WARNING):
        deployment.check_deployment()
    assert not caplog.records


@pytest.mark.parametrize("where", [
    {"bind": "0.0.0.0", "frontend_url": "http://localhost:3100"},
    {"bind": "192.168.1.20", "frontend_url": "http://localhost:3100"},
    {"bind": "127.0.0.1", "frontend_url": "https://vaultx.example"},
    {"bind": "127.0.0.1", "frontend_url": "vaultx.example"},
])
def test_the_development_defaults_are_refused_where_others_can_reach_it(configured, where):
    configured(**{**DEVELOPMENT, **where})
    with pytest.raises(RuntimeError) as refused:
        deployment.check_deployment()
    message = str(refused.value)
    for name in ("POSTGRES_PASSWORD", "REDIS_PASSWORD", "DEBUG", "ALLOWED_ORIGINS"):
        assert name in message
    assert "crypto_password" not in message and "changeme" not in message


@pytest.mark.parametrize("change", [
    {"database": DEVELOPMENT["database"]}, {"redis_url": DEVELOPMENT["redis_url"]},
    {"debug": True}, {"allowed_origins": ["https://vaultx.example", "*"]},
])
def test_each_of_them_is_enough_to_refuse(configured, change):
    configured(bind="0.0.0.0", **change)
    with pytest.raises(RuntimeError):
        deployment.check_deployment()


def test_a_sound_public_deployment_starts_quietly_and_weak_spots_are_named(configured, caplog):
    with caplog.at_level(logging.WARNING):
        configured(bind="0.0.0.0")
        deployment.check_deployment()
        assert not caplog.records
        configured(bind="0.0.0.0", frontend_url="http://vaultx.example", enable_docs=True,
                   credential_encryption_key=None, redis_url="redis://redis:6379/0")
        deployment.check_deployment()
    warned = " ".join(record.getMessage() for record in caplog.records)
    for expected in ("not https", "ENABLE_DOCS", "CREDENTIAL_ENCRYPTION_KEY", "Redis has no password"):
        assert expected in warned


@pytest.mark.parametrize("database_engine", [engine, health_engine])
def test_a_failed_statement_does_not_carry_its_values(database_engine):
    with database_engine.connect() as connection, pytest.raises(DBAPIError) as failed:
        connection.execute(text("SELECT 1 / (length(:secret) - 7)"), {"secret": "hunter2"})
    assert "division by zero" in str(failed.value) and "hunter2" not in str(failed.value)


def test_an_escaped_character_in_the_database_password_survives_the_alembic_config():
    url = "postgresql://u:p%40ss%25@postgres:5432/x"
    parser = configparser.ConfigParser()
    parser.add_section("alembic")
    with pytest.raises(ValueError):
        parser.set("alembic", "sqlalchemy.url", url)
    parser.set("alembic", "sqlalchemy.url", url.replace("%", "%%"))  # as alembic/env.py does
    assert parser.get("alembic", "sqlalchemy.url") == url


def test_backups_are_readable_by_the_application_user_only(tmp_path, monkeypatch):
    folder = tmp_path / "backups"
    folder.mkdir(mode=0o755)
    monkeypatch.setenv("BACKUP_DIR", str(folder))
    service = BackupService()
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    service._run_pg_tool(["touch", str(folder / "a.dump")], "", "Backup")
    assert stat.S_IMODE((folder / "a.dump").stat().st_mode) == 0o600
