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
    # under Postgres' max_connections (100 by default). The defaults allow 10
    # connections per process, i.e. 40 for the stock two-worker deployment.
    # Raising WEB_CONCURRENCY multiplies the total, so size these with it.
    engine = create_engine(
        DATABASE_URL,
        echo=False,
        pool_size=int(os.getenv("DB_POOL_SIZE", "5")),
        max_overflow=int(os.getenv("DB_MAX_OVERFLOW", "5")),
        pool_pre_ping=True,
        poolclass=QueuePool,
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

# Create session factory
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
