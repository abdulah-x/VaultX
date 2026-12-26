from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool, QueuePool
import os
from pathlib import Path

# Create database directory
DB_DIR = Path(__file__).parent.parent.parent / "data"
DB_DIR.mkdir(exist_ok=True)

# Create backup directory
BACKUP_DIR = Path(__file__).parent.parent.parent / "backups"
BACKUP_DIR.mkdir(exist_ok=True)

# Database configuration. PostgreSQL is the committed database; DATABASE_URL is
# REQUIRED. We no longer silently fall back to SQLite — a missing URL used to
# create a throwaway .db file that looked like it worked but diverged from prod.
DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL is not set. VaultX requires a PostgreSQL connection string, "
        "e.g. postgresql://user:pass@host:5432/dbname"
    )
TEST_DATABASE_URL = f"sqlite:///{DB_DIR}/test_portfolio.db"

# Detect database type (SQLite retained only for the isolated test database)
IS_SQLITE = DATABASE_URL.startswith("sqlite")
IS_POSTGRES = DATABASE_URL.startswith("postgresql")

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

# Create engine with appropriate settings
if IS_SQLITE:
    engine = create_engine(
        DATABASE_URL,
        echo=False,
        connect_args={
            "check_same_thread": False,
            "timeout": 20,
        },
        poolclass=StaticPool,
    )
else:
    # PostgreSQL configuration.
    #
    # The pool is per PROCESS: every uvicorn worker and each pipeline service
    # (price-ingest, stream-writer) holds its own, and together they must stay
    # under Postgres' max_connections (100 by default, 3 of them reserved for
    # superusers).
    #
    # Sizing. Request handlers and the auth dependency run in FastAPI's
    # threadpool (40 threads per worker), and each in-flight request holds one
    # connection from its first query until its session closes. Unless
    # DB_POOL_SIZE / DB_MAX_OVERFLOW are set, the pool is derived from
    # WEB_CONCURRENCY so that all workers together stay within
    # API_CONNECTION_BUDGET, up to 10 kept-open + 20 on demand per worker:
    #
    #   workers   pool + overflow   API total (+1 per worker for /health)
    #      2         10 + 20            62
    #      4         10 +  9            80
    #      6         10 +  2            78
    #
    # The remaining ~20 of 100 cover the two pipeline services (2 + 2 each,
    # set in docker-compose.yml), migrations, pg_dump and a psql session.
    # Explicit values are taken as given: check the sum yourself.
    #
    # DB_POOL_TIMEOUT is how long a request waits for a free connection once
    # all of them are out. SQLAlchemy's default is 30 s, which under overload
    # parks every thread for half a minute and makes the whole API look hung;
    # a short wait fails the excess requests quickly (503 from the auth
    # dependency) while the ones holding connections finish.
    #
    # DB_POOL_RECYCLE replaces connections older than that many seconds, ahead
    # of any idle timeout on a proxy or firewall between the API and Postgres.
    # pool_pre_ping still covers a database restart; LIFO reuse keeps the
    # busiest connections warm and lets the rest age out.
    engine = create_engine(
        DATABASE_URL,
        echo=False,
        pool_size=POOL_SIZE,
        max_overflow=MAX_OVERFLOW,
        pool_timeout=POOL_TIMEOUT,
        pool_recycle=POOL_RECYCLE,
        pool_use_lifo=True,
        pool_pre_ping=True,
        poolclass=QueuePool,
    )

# One connection of its own for /health (main.py). Checking out of the request
# pool would make the health probe queue behind the very load it is supposed
# to report on, and turn "busy" into "unhealthy".
if IS_SQLITE:
    health_engine = engine
else:
    health_engine = create_engine(
        DATABASE_URL,
        echo=False,
        pool_size=1,
        max_overflow=0,
        pool_timeout=2,
        pool_recycle=POOL_RECYCLE,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 3},
    )

# Enable foreign key constraints and optimizations for SQLite
@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    """Enable SQLite optimizations and constraints"""
    if IS_SQLITE:
        cursor = dbapi_connection.cursor()
        
        # Enable foreign key constraints
        cursor.execute("PRAGMA foreign_keys=ON")
        
        # Performance optimizations
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA cache_size=10000")
        cursor.execute("PRAGMA temp_store=MEMORY")
        cursor.execute("PRAGMA mmap_size=268435456")
        
        cursor.close()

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
            if IS_POSTGRES:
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
