#!/usr/bin/env python3
"""
Database Management CLI for VaultX (PostgreSQL)
Usage: python manage_db.py <command>

Backups and restores are not handled here. They go through the admin API
(api/backup.py) or, without the API, through the same service's command line:

    PYTHONPATH=app python -m services.backup_service --help
"""

import os
import secrets
import sys
import argparse
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent

# Add the app directory to Python path
sys.path.append(str(BACKEND_DIR / "app"))

from database import drop_all_tables, get_database_info, engine
from sqlalchemy import text


def show_info(args):
    """Show database information"""
    info = get_database_info()
    print("📊 Database Information:")
    print(f"   Host: {info['host']}:{info['port']}")
    print(f"   Database: {info['database']}")
    print(f"   Reachable: {info['reachable']}")

    if not info['reachable']:
        print(f"   Error: {info.get('error', 'unknown')}")
        return 1

    print(f"   Size: {info['size_mb']} MB")
    print(f"   Alembic revision: {info['revision'] or 'not migrated'}")

    print("\n📋 Table Information:")
    with engine.connect() as connection:
        for table in info['tables']:
            count = connection.execute(text(f'SELECT count(*) FROM "{table}"')).scalar()
            print(f"   {table}: {count} records")
    return 0


def migrate(args):
    """Bring the schema up to date (alembic upgrade head)"""
    from alembic import command
    from alembic.config import Config

    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    print("🏗️ Applying database migrations...")
    command.upgrade(config, "head")
    print("✅ Database schema is up to date!")
    return 0


def _confirmed(args, word):
    if args.yes:
        return True
    database = get_database_info()['database']
    answer = input(f"⚠️ This will DELETE ALL DATA in '{database}'! Type '{word}' to confirm: ")
    return answer == word


def _drop_everything():
    """drop_all_tables(), plus what the models know nothing about.

    The continuous aggregate on price_history is created by a migration, not
    by a model, and it has to go before the hypertable can. Tables that only
    migrations know (ones a model was removed for, a downgrade's tick archive,
    leftovers of removed features) would otherwise survive and make the next
    `migrate` fail on "already exists".
    """
    with engine.begin() as connection:
        has_timescale = connection.execute(
            text("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")
        ).first()
        if has_timescale:
            views = connection.execute(
                text(
                    "SELECT format('%I.%I', view_schema, view_name) "
                    "FROM timescaledb_information.continuous_aggregates"
                )
            ).scalars().all()
            for view in views:
                connection.execute(text(f"DROP MATERIALIZED VIEW IF EXISTS {view} CASCADE"))

    drop_all_tables()

    with engine.begin() as connection:
        leftovers = connection.execute(
            text("SELECT format('%I', tablename) FROM pg_tables WHERE schemaname = current_schema()")
        ).scalars().all()
        for table in leftovers:
            connection.execute(text(f"DROP TABLE IF EXISTS {table} CASCADE"))


def drop_tables(args):
    """Drop all database tables"""
    if not _confirmed(args, "DELETE"):
        print("❌ Operation cancelled.")
        return 1
    _drop_everything()
    print("🗑️ All tables dropped successfully!")
    return 0


def reset_database(args):
    """Reset database (drop all tables, then run the migrations again)"""
    if not _confirmed(args, "RESET"):
        print("❌ Operation cancelled.")
        return 1
    print("🔄 Resetting database...")
    _drop_everything()
    migrate(args)
    print("✅ Database reset completed!")
    return 0


def optimize_database(args):
    """Reclaim dead rows and refresh planner statistics (VACUUM ANALYZE)"""
    print("⚡ Optimizing database...")
    # VACUUM cannot run inside a transaction block.
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        # Not bound by the app's limit on a statement (database/connection.py).
        connection.execute(text("SET statement_timeout = 0"))
        connection.execute(text("VACUUM (ANALYZE)"))
    print("✅ Database optimized successfully!")
    return 0


def create_user(args):
    """Create a verified account (e.g. the first admin) without the sign-up flow"""
    from sqlalchemy import func, or_

    from core.auth import auth_manager
    from core.validators import normalize_email, validate_password_strength, validate_username
    from database import SessionLocal, User

    try:
        email = normalize_email(args.email)
        local, _, domain = email.partition("@")
        if not local or "." not in domain or " " in email:
            raise ValueError("That does not look like an email address")
        username = validate_username(args.username)
        # Never taken from the command line: it would end up in the shell history.
        password = os.getenv("NEW_USER_PASSWORD")
        generated = not password
        if generated:
            password = secrets.token_urlsafe(18)
        else:
            validate_password_strength(password)
    except ValueError as e:
        print(f"❌ {e}")
        return 1

    db = SessionLocal()
    try:
        taken = db.query(User).filter(
            or_(func.lower(User.email) == email.lower(), func.lower(User.username) == username.lower())
        ).first()
        if taken is not None:
            print(f"❌ An account with that email or username already exists (id={taken.id}).")
            return 1
        user = User(
            username=username,
            email=email,
            hashed_password=auth_manager.get_password_hash(password),
            is_active=True,
            is_verified=not args.unverified,
            timezone="UTC",
            preferred_currency="USD",
        )
        db.add(user)
        db.commit()
        print(f"✅ Created user {username} <{email}> (id={user.id}, verified={user.is_verified})")
        if generated:
            print(f"   Password (shown only now): {password}")
        print(f"   To make this account an administrator, add {email} to ADMIN_EMAILS and restart the API.")
        return 0
    finally:
        db.close()


COMMANDS = {
    "info": show_info,
    "migrate": migrate,
    "drop": drop_tables,
    "reset": reset_database,
    "optimize": optimize_database,
    "create-user": create_user,
}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Database management for VaultX (PostgreSQL)")
    subparsers = parser.add_subparsers(dest="command", required=True, metavar="command")
    for name, handler in COMMANDS.items():
        subparser = subparsers.add_parser(name, help=handler.__doc__)
        subparser.set_defaults(handler=handler)
        if name in ("drop", "reset"):
            subparser.add_argument(
                "--yes", action="store_true", help="skip the confirmation prompt"
            )
        if name == "create-user":
            subparser.add_argument("--email", required=True)
            subparser.add_argument("--username", required=True)
            subparser.add_argument(
                "--unverified", action="store_true", help="leave the email address unverified"
            )
            subparser.epilog = (
                "The password is read from the NEW_USER_PASSWORD environment variable; "
                "without it a random one is generated and printed once."
            )

    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
