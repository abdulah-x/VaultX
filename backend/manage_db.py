#!/usr/bin/env python3
"""
Database Management CLI for VaultX (PostgreSQL)
Usage: python manage_db.py <command>

Backups and restores are not handled here: they go through the admin API
(api/backup.py), which wraps pg_dump/pg_restore.
"""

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


def drop_tables(args):
    """Drop all database tables"""
    if not _confirmed(args, "DELETE"):
        print("❌ Operation cancelled.")
        return 1
    drop_all_tables()
    print("🗑️ All tables dropped successfully!")
    return 0


def reset_database(args):
    """Reset database (drop all tables, then run the migrations again)"""
    if not _confirmed(args, "RESET"):
        print("❌ Operation cancelled.")
        return 1
    print("🔄 Resetting database...")
    drop_all_tables()
    migrate(args)
    print("✅ Database reset completed!")
    return 0


def optimize_database(args):
    """Reclaim dead rows and refresh planner statistics (VACUUM ANALYZE)"""
    print("⚡ Optimizing database...")
    # VACUUM cannot run inside a transaction block.
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(text("VACUUM (ANALYZE)"))
    print("✅ Database optimized successfully!")
    return 0


COMMANDS = {
    "info": show_info,
    "migrate": migrate,
    "drop": drop_tables,
    "reset": reset_database,
    "optimize": optimize_database,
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

    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
