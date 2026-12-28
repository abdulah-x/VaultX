from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool
import os
from pathlib import Path

from dotenv import load_dotenv

# DATABASE_URL and the pool numbers below are plain environment variables, not
# fields of core.config.Settings: Alembic and the maintenance scripts import
# this module and must not need the rest of the API's configuration. Outside
# Docker they come from backend/.env; variables already set win.
load_dotenv()

# Create database directory
DB_DIR = Path(__file__).parent.parent.parent / "data"
DB_DIR.mkdir(exist_ok=True)

# Create backup directory
BACKUP_DIR = Path(__file__).parent.parent.parent / "backups"
BACKUP_DIR.mkdir(exist_ok=True)

# PostgreSQL (with TimescaleDB) is the only supported database and
# DATABASE_URL is REQUIRED: the schema uses hypertables and PostgreSQL-only
# SQL, so there is no SQLite mode, not even for tests.
DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL is not set. VaultX requires a PostgreSQL connection string, "
        "e.g. postgresql://user:pass@host:5432/dbname"
    )
if not DATABASE_URL.startswith("postgresql"):
    raise RuntimeError(
        "DATABASE_URL must be a PostgreSQL connection string "
        "(postgresql://user:pass@host:5432/dbname). SQLite is not supported."
    )

# Kept for services/backup_service.py, which branches on it. Always True.
IS_POSTGRES = True

def _env_number(name: str, default, cast=int):
    """An env var as a number; unset or empty (compose passes "") means default."""
    raw = (os.getenv(name) or "").strip()
    return cast(raw) if raw else default


# Connections all API workers together may open (see the sizing note below).
API_CONNECTION_BUDGET = 80
_workers = max(1, _env_number("WEB_CONCURRENCY", 2))
_per_worker = max(2, API_CONNECTION_BUDGET // _workers - 1)  # -1: /health's own
POOL_SIZE = _env_number("DB_POOL_SIZE", min(10, _per_worker))
MAX_OVERFLOW = _env_number("DB_MAX_OVERFLOW", max(0, min(20, _per_worker - POOL_SIZE)))
POOL_TIMEOUT = _env_number("DB_POOL_TIMEOUT", 10.0, float)
POOL_RECYCLE = _env_number("DB_POOL_RECYCLE", 1800)

# The pool is per PROCESS: every uvicorn worker and the background worker
# container (worker.py) holds its own, and together they must stay
# under Postgres' max_connections (100 by default, 3 of them reserved for
# superusers).
#
# Sizing. Unless DB_POOL_SIZE / DB_MAX_OVERFLOW are set, the pool is derived
# from WEB_CONCURRENCY so that all workers together stay within
# API_CONNECTION_BUDGET, up to 10 kept-open + 20 on demand per worker:
#
#   workers   pool + overflow   API total (+1 per worker for /health)
#      2         10 + 20            62
#      4         10 +  9            80
#      6         10 +  2            78
#
# The remaining ~20 of 100 cover the worker service (4 + 4, set in
# docker-compose.yml), migrations, pg_dump and a psql session. Explicit values
# are taken as given: check the sum yourself.
#
# DB_POOL_TIMEOUT is how long a thread waits for a free connection once all of
# them are out (then 503). With request slots (below) request handling does
# not normally get that far; it is the backstop for sessions opened outside a
# request slot.
#
# DB_POOL_RECYCLE replaces connections older than that many seconds, ahead of
# any idle timeout on a proxy or firewall between the API and Postgres.
# pool_pre_ping still covers a database restart; LIFO reuse keeps the busiest
# connections warm and lets the rest age out.

# Server-side limits on every connection of the two engines below, so that a
# process that hangs cannot hold locks for good. A transaction that is left
# open keeps the user's ledger lock (services/ledger/holdings.py) and its row
# locks, and everybody else who writes to that account waits behind it.
#
# DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS  PostgreSQL ends a session that has
#     had a transaction open for this long WITHOUT running a statement. Time
#     spent computing between two statements counts: the longest known is a
#     replay of 20,000 trades, about 1.5 s. Nothing here holds a transaction
#     over a call to Binance, and an account export (one open cursor, read as
#     fast as the client downloads) sends 1,000 rows between two reads.
# DB_STATEMENT_TIMEOUT_SECONDS  a single statement is cancelled after this
#     long, waiting for a lock included. Longer than the limit above on
#     purpose: whoever waits for a lock gets it when the idle holder is ended.
#
# 0 switches a limit off. The next user of a connection that was ended this
# way never sees it: pool_pre_ping replaces it at checkout.
#
# Not covered, on purpose: Alembic (alembic/env.py) and the backup service
# (services/backup_service.py, pg_dump and pg_restore) open connections of
# their own, and TimescaleDB's background jobs are not sessions of ours. The
# maintenance commands that may legitimately run longer (the backfill's
# refresh, `manage_db.py optimize`) lift the statement limit themselves.
IDLE_IN_TRANSACTION_TIMEOUT = max(0.0, _env_number("DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS", 300.0, float))
STATEMENT_TIMEOUT = max(0.0, _env_number("DB_STATEMENT_TIMEOUT_SECONDS", 900.0, float))


def session_options(idle_in_transaction: float, statement: float) -> dict:
    """connect_args that make PostgreSQL apply the two limits (in seconds).

    Sent with the connection's start-up packet, so they cost no round trip and
    a ROLLBACK or the pool's reset does not undo them. Added to whatever
    `options` DATABASE_URL carries, which connect_args would otherwise replace.
    """
    limits = [
        f"-c {name}={int(seconds * 1000)}"
        for name, seconds in (
            ("idle_in_transaction_session_timeout", idle_in_transaction), ("statement_timeout", statement),
        )
        if seconds > 0
    ]
    if not limits:
        return {}
    from_url = make_url(DATABASE_URL).query.get("options") or ()
    if isinstance(from_url, str):
        from_url = (from_url,)
    return {"options": " ".join([*limits, *from_url])}


_session_options = session_options(IDLE_IN_TRANSACTION_TIMEOUT, STATEMENT_TIMEOUT)

# hide_parameters: a database error is logged with its statement, and the bound
# values would put password hashes and encrypted API keys into the log.
engine = create_engine(
    DATABASE_URL,
    connect_args=_session_options,
    echo=False,
    hide_parameters=True,
    pool_size=POOL_SIZE,
    max_overflow=MAX_OVERFLOW,
    pool_timeout=POOL_TIMEOUT,
    pool_recycle=POOL_RECYCLE,
    pool_use_lifo=True,
    pool_pre_ping=True,
    poolclass=QueuePool,
)

# Request slots: how many requests of this process may have a database session
# open at once (core.dependencies.get_db). A request takes its slot on the
# event loop BEFORE it uses a worker thread, so a thread never blocks waiting
# for a connection while the requests holding the connections wait for a
# thread, which is how the API used to seize up for DB_POOL_TIMEOUT under load.
# Requests over the limit queue on the event loop, where waiting is free, for
# at most DB_SLOT_TIMEOUT seconds (then 503 with Retry-After).
#
# The slots are fewer than the pool by a small reserve, for the sessions that
# do not take one: the WebSocket login, the password-reset worker, a session
# reused after release_db() when no slot happened to be free.
_pool_capacity = max(1, POOL_SIZE + max(0, MAX_OVERFLOW))
REQUEST_SLOTS = max(
    1,
    min(
        _pool_capacity,
        _env_number("DB_REQUEST_SLOTS", _pool_capacity - max(1, min(6, _pool_capacity // 5))),
    ),
)
SLOT_TIMEOUT = max(0.1, _env_number("DB_SLOT_TIMEOUT", 30.0, float))

# One connection of its own for /health (main.py). Checking out of the request
# pool would make the health probe queue behind the very load it is supposed
# to report on, and turn "busy" into "unhealthy".
health_engine = create_engine(
    DATABASE_URL,
    echo=False,
    hide_parameters=True,
    pool_size=1,
    max_overflow=0,
    pool_timeout=2,
    pool_recycle=POOL_RECYCLE,
    pool_pre_ping=True,
    connect_args={"connect_timeout": 3, **_session_options},
)

# Create session factory.
#
# expire_on_commit stays at its default (True) on purpose. Turning it off would
# save the reload after each commit, but handlers return ORM objects after
# committing without an explicit refresh and rely on that reload to pick up
# database-side values (server defaults, onupdate timestamps).
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Create declarative base
Base = declarative_base()

def get_database():
    """Dependency to get database session"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def create_all_tables():
    """Create all database tables"""
    Base.metadata.create_all(bind=engine)
    print("✅ All database tables created successfully!")

def drop_all_tables():
    """Drop all database tables (use with caution!)"""
    Base.metadata.drop_all(bind=engine)
    # Alembic's bookkeeping has to go with them: left behind, it would claim the
    # schema is at head and `alembic upgrade head` would recreate nothing.
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS alembic_version"))
    print("⚠️ All database tables dropped!")

def get_database_info():
    """Get information about the database"""
    url = make_url(DATABASE_URL)
    info = {
        "host": url.host,
        "port": url.port,
        "database": url.database,
        "reachable": False,
        "size_mb": 0,
        "revision": None,
        "tables": [],
    }

    try:
        with engine.connect() as connection:
            info["reachable"] = True
            size_bytes = connection.execute(
                text("SELECT pg_database_size(current_database())")
            ).scalar()
            info["size_mb"] = round(size_bytes / (1024 * 1024), 2)
            info["tables"] = sorted(
                connection.execute(
                    text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
                ).scalars()
            )
            if "alembic_version" in info["tables"]:
                info["revision"] = connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar()
    except Exception as e:
        info["error"] = type(e).__name__

    return info
