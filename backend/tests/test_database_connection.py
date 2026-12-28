"""The limits PostgreSQL enforces on the application's connections
(database/connection.py): a transaction left open and a statement that never
ends are both stopped by the server, and the next request does not notice."""
import json
import os
import subprocess
import sys
import time

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

from database import connection
from database.connection import engine, health_engine, session_options
from services.ledger.holdings import take_ledger_lock

from tests.conftest import APP_DIR, BACKEND_DIR, TEST_DATABASE_URL
from tests.support import set_price


def limits_of(engine_) -> tuple:
    with engine_.connect() as open_connection:
        return tuple(open_connection.execute(text(f"SHOW {name}")).scalar() for name in (
            "idle_in_transaction_session_timeout", "statement_timeout",
        ))


def test_every_pooled_connection_carries_the_limits():
    assert limits_of(engine) == limits_of(health_engine) == ("5min", "15min")
    with engine.connect() as open_connection:  # and a rollback does not lift them
        open_connection.rollback()
        assert open_connection.execute(text("SHOW statement_timeout")).scalar() == "15min"


def test_migrations_and_backups_are_not_limited():
    from services.backup_service import backup_service

    # Alembic's env.py builds its engine from the URL alone, as this does.
    plain = create_engine(TEST_DATABASE_URL)
    try:
        assert limits_of(plain) == ("0", "0")
    finally:
        plain.dispose()
    with backup_service._connect() as open_connection:
        assert open_connection.execute(text("SHOW statement_timeout")).scalar() == "0"
        assert open_connection.execute(text("SHOW idle_in_transaction_session_timeout")).scalar() == "0"


@pytest.mark.parametrize("environment, expected", [
    ({"DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS": "0.5", "DB_STATEMENT_TIMEOUT_SECONDS": "60"},
     {"options": "-c idle_in_transaction_session_timeout=500 -c statement_timeout=60000"}),
    ({"DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS": "0", "DB_STATEMENT_TIMEOUT_SECONDS": "0"}, {}),
    ({"DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS": "", "DB_STATEMENT_TIMEOUT_SECONDS": ""},  # compose passes ""
     {"options": "-c idle_in_transaction_session_timeout=300000 -c statement_timeout=900000"}),
])
def test_the_limits_come_from_the_environment(environment, expected):
    result = subprocess.run(
        [sys.executable, "-c",
         "import json\nfrom database import connection\nprint(json.dumps(connection._session_options))"],
        cwd=str(BACKEND_DIR), capture_output=True, text=True, timeout=60,
        env=dict(os.environ, PYTHONPATH=str(APP_DIR), **environment),
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == expected


def test_options_already_in_the_database_url_are_kept(monkeypatch):
    monkeypatch.setattr(connection, "DATABASE_URL", TEST_DATABASE_URL + "?options=-c%20work_mem%3D8MB")

    options = session_options(1, 2)
    limited = create_engine(connection.DATABASE_URL, connect_args=options)
    try:
        assert limits_of(limited) == ("1s", "2s")
        with limited.connect() as open_connection:
            assert open_connection.execute(text("SHOW work_mem")).scalar() == "8MB"
    finally:
        limited.dispose()


@pytest.fixture
def impatient(monkeypatch):
    """The application's pool, with the limits cut to about a second and
    a single connection, so that whoever comes next gets the same one."""
    quick = create_engine(
        TEST_DATABASE_URL, connect_args=session_options(1.0, 0.6),
        poolclass=QueuePool, pool_size=1, max_overflow=0, pool_timeout=5, pool_pre_ping=True,
    )
    yield quick
    quick.dispose()


def backend_pid(session) -> int:
    return session.execute(text("SELECT pg_backend_pid()")).scalar()


def eventually_gone(db, pid: int) -> None:
    deadline = time.monotonic() + 15
    while db.execute(text("SELECT count(*) FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid}).scalar():
        db.rollback()
        assert time.monotonic() < deadline, "the idle session was not ended"
        time.sleep(0.05)
    db.rollback()


def test_a_transaction_left_open_is_ended_and_its_ledger_lock_released(db, user, impatient):
    stuck = Session(impatient)
    take_ledger_lock(stuck, user.id)
    pid = backend_pid(stuck)

    eventually_gone(db, pid)

    db.execute(text("SET LOCAL lock_timeout = '2s'"))
    take_ledger_lock(db, user.id)  # another writer of the same account can go on
    db.rollback()

    # The one that hung finds out when it comes back, and cannot commit anything.
    with pytest.raises(DBAPIError) as failure:
        stuck.execute(text("SELECT 1"))
    assert failure.value.connection_invalidated
    stuck.close()  # gives the dead connection back without raising
    with Session(impatient) as following:  # ... and whoever gets it next has a live one
        assert following.execute(text("SELECT 1")).scalar() == 1
        assert backend_pid(following) != pid


def test_working_between_statements_is_not_idling(impatient):
    with Session(impatient) as session:
        pid = backend_pid(session)
        for _ in range(4):  # longer than the limit in all, never between two statements
            time.sleep(0.3)
            assert backend_pid(session) == pid


def test_a_statement_that_runs_too_long_is_cancelled_and_the_connection_survives(impatient):
    with Session(impatient) as session:
        pid = backend_pid(session)
        with pytest.raises(OperationalError, match="statement timeout"):
            session.execute(text("SELECT pg_sleep(10)"))
        session.rollback()
        assert backend_pid(session) == pid


def test_a_request_that_gets_a_connection_the_server_ended_succeeds(client, db, user, monkeypatch, impatient):
    """The whole path: a request handler's session is ended by the server
    while idle, and the next request, on that same pooled connection, is a 200."""
    from core import dependencies

    set_price(db, "BTC", "50000")
    monkeypatch.setitem(dependencies.RequestSessionLocal.kw, "bind", impatient)

    assert client.get("/api/transfers", headers=user.headers).status_code == 200
    # The pool's only connection: open a transaction on it, and hang.
    hung = impatient.connect()
    pid = hung.execute(text("SELECT pg_backend_pid()")).scalar()
    eventually_gone(db, pid)
    with pytest.raises(DBAPIError):  # only the one that hung is told
        hung.close()

    assert impatient.pool.checkedout() == 0  # its place in the pool is free again
    for _ in range(2):
        response = client.get("/api/transfers", headers=user.headers)
        assert response.status_code == 200, response.text
    assert client.get("/health").status_code == 200
