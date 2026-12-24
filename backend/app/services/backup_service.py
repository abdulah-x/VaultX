"""
Database Backup and Restore Service
Handles automated backups, restoration, and database management
"""

import json
import logging
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from sqlalchemy.engine import make_url

from database.connection import BACKUP_DIR, IS_POSTGRES, DATABASE_URL

logger = logging.getLogger(__name__)

# pg_dump / pg_restore are killed after this long so a stuck lock cannot hold a
# request (and the worker thread running it) forever.
PG_TOOL_TIMEOUT_SECONDS = 900

BACKUP_SUFFIX = ".sql"

_BACKUP_NAME_RE = re.compile(r'[A-Za-z0-9_-]{1,64}')
# What _backup_postgres can produce: <name>_<YYYYmmdd>_<HHMMSS>.sql
_BACKUP_FILE_RE = re.compile(r'[A-Za-z0-9_-]{1,96}\.sql')


class BackupError(Exception):
    """A backup or restore could not be completed. The message is safe to show."""


class InvalidBackupName(ValueError):
    """A backup name or file name that is not acceptable."""


class BackupService:
    """Service for managing database backups and restoration"""

    def __init__(self):
        self.backup_dir = BACKUP_DIR
        self.is_postgres = IS_POSTGRES

    # ---- Name and path validation ----

    @staticmethod
    def validate_backup_name(backup_name: Optional[str]) -> Optional[str]:
        """A caller-chosen label for a new backup: letters, digits, `_`, `-`, max 64."""
        if backup_name is None:
            return None
        if not isinstance(backup_name, str) or not _BACKUP_NAME_RE.fullmatch(backup_name):
            raise InvalidBackupName(
                "backup_name may only contain letters, numbers, '_' and '-' (1-64 characters)"
            )
        return backup_name

    def resolve_backup_file(self, backup_file: str) -> Path:
        """Map a backup file name to its path inside the backup directory.

        Only a bare file name is accepted - no directory part with either
        separator, no drive, no dot-segments - and the resolved path must still
        sit directly in the backup directory, so a symlink cannot lead out of it.
        """
        if not isinstance(backup_file, str) or not _BACKUP_FILE_RE.fullmatch(backup_file):
            raise InvalidBackupName("backup_file must be the name of an existing backup file")
        root = self.backup_dir.resolve()
        path = (root / backup_file).resolve()
        if path.parent != root:
            raise InvalidBackupName("backup_file must be the name of an existing backup file")
        if not path.is_file():
            raise FileNotFoundError("Backup file not found")
        return path

    # ---- pg tooling ----

    def _connection(self) -> Dict[str, str]:
        if not self.is_postgres:
            raise BackupError("Backups are only supported for PostgreSQL")
        url = make_url(DATABASE_URL)
        return {
            "host": url.host or "localhost",
            "port": str(url.port or 5432),
            "username": url.username or "",
            "password": url.password or "",
            "database": url.database or "",
        }

    def _run_pg_tool(self, cmd: List[str], password: str, action: str) -> None:
        env = os.environ.copy()
        env['PGPASSWORD'] = password
        try:
            subprocess.run(
                cmd, env=env, check=True, capture_output=True, text=True,
                timeout=PG_TOOL_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            logger.error("%s timed out after %ss", cmd[0], PG_TOOL_TIMEOUT_SECONDS)
            raise BackupError(f"{action} timed out")
        except subprocess.CalledProcessError as e:
            logger.error("%s exited with %s: %s", cmd[0], e.returncode, (e.stderr or "").strip()[:2000])
            raise BackupError(f"{action} failed")
        except OSError as e:
            logger.error("%s could not be started: %s", cmd[0], e)
            raise BackupError(f"{action} failed")

    # ---- Operations (blocking: call from a threadpool) ----

    def create_backup(self, backup_name: Optional[str] = None) -> Dict[str, any]:
        """
        Create a backup of the current database

        Args:
            backup_name: Optional custom name for backup

        Returns:
            Dictionary with backup information
        """
        backup_name = self.validate_backup_name(backup_name)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return self._backup_postgres(timestamp, backup_name)

    def _backup_postgres(self, timestamp: str, backup_name: Optional[str] = None) -> Dict:
        """Create PostgreSQL backup using pg_dump"""
        conn = self._connection()
        backup_file = self.backup_dir / f"{backup_name or 'backup'}_{timestamp}{BACKUP_SUFFIX}"

        cmd = [
            "pg_dump",
            "-h", conn["host"],
            "-p", conn["port"],
            "-U", conn["username"],
            "-d", conn["database"],
            "-F", "c",  # Custom format for better compression
            "-f", str(backup_file)
        ]

        try:
            self._run_pg_tool(cmd, conn["password"], "Backup")
        except BackupError:
            backup_file.unlink(missing_ok=True)
            raise

        backup_size = backup_file.stat().st_size

        metadata = {
            "timestamp": timestamp,
            "backup_file": str(backup_file.name),
            "backup_size_bytes": backup_size,
            "database_type": "postgresql",
            "created_at": datetime.now().isoformat(),
            "host": conn["host"],
            "database": conn["database"]
        }

        metadata_file = self.backup_dir / f"{backup_file.stem}_metadata.json"
        with open(metadata_file, 'w') as f:
            json.dump(metadata, f, indent=2)

        return {
            "success": True,
            "backup_file": backup_file.name,
            "size_mb": round(backup_size / (1024 * 1024), 2),
            "timestamp": timestamp,
            "metadata": metadata
        }

    def restore_backup(self, backup_file: str) -> Dict[str, any]:
        """
        Restore database from a backup file. The current database is dumped to
        a `pre_restore_*` backup first; if that dump fails, nothing is restored.

        Args:
            backup_file: Name of the backup file to restore

        Returns:
            Dictionary with restoration information
        """
        backup_path = self.resolve_backup_file(backup_file)
        conn = self._connection()

        pre_restore = self._backup_postgres(datetime.now().strftime("%Y%m%d_%H%M%S"), "pre_restore")

        # Known limit: price_history is a TimescaleDB hypertable, and the DROP
        # statements `-c` generates for it are refused by the extension. With
        # --single-transaction that aborts the whole restore and leaves the
        # database untouched; without it the same errors are skipped and the
        # run goes on to drop the extension and half the schema. Restoring a
        # hypertable dump properly needs a fresh database and
        # timescaledb_pre_restore()/timescaledb_post_restore().
        cmd = [
            "pg_restore",
            "-h", conn["host"],
            "-p", conn["port"],
            "-U", conn["username"],
            "-d", conn["database"],
            "-c",  # Clean before restore
            "--if-exists",  # objects missing from the live schema must not abort the transaction
            "--single-transaction",  # all or nothing: a failed restore leaves the database as it was
            "-F", "c",  # Custom format
            str(backup_path)
        ]

        self._run_pg_tool(cmd, conn["password"], "Restore")

        return {
            "success": True,
            "restored_from": backup_path.name,
            "pre_restore_backup": pre_restore["backup_file"],
            "database": conn["database"],
            "host": conn["host"]
        }

    def list_backups(self) -> List[Dict]:
        """List all available backups with metadata"""
        backups = []

        backup_files = sorted(
            self.backup_dir.glob(f"*{BACKUP_SUFFIX}"), key=lambda x: x.stat().st_mtime, reverse=True
        )

        for backup_file in backup_files:
            metadata_file = self.backup_dir / f"{backup_file.stem}_metadata.json"
            metadata = None

            if metadata_file.exists():
                try:
                    with open(metadata_file, 'r') as f:
                        metadata = json.load(f)
                except (OSError, ValueError):
                    metadata = None
            if not isinstance(metadata, dict):
                metadata = {
                    "backup_file": backup_file.name,
                    "backup_size_bytes": backup_file.stat().st_size,
                    "created_at": datetime.fromtimestamp(backup_file.stat().st_mtime).isoformat()
                }

            backups.append({
                "filename": backup_file.name,
                "size_mb": round(backup_file.stat().st_size / (1024 * 1024), 2),
                "created_at": metadata.get("created_at"),
                "metadata": metadata
            })

        return backups

    def delete_backup(self, backup_file: str) -> Dict[str, any]:
        """Delete a specific backup file"""
        backup_path = self.resolve_backup_file(backup_file)
        metadata_file = backup_path.with_name(f"{backup_path.stem}_metadata.json")

        backup_path.unlink()

        if metadata_file.is_file():
            metadata_file.unlink()

        return {
            "success": True,
            "deleted": backup_path.name
        }

    def auto_cleanup(self, keep_last_n: int = 30) -> Dict[str, any]:
        """
        Automatically clean up old backups, keeping only the most recent N backups

        Args:
            keep_last_n: Number of recent backups to keep (default: 30, minimum 1)

        Returns:
            Dictionary with cleanup information
        """
        if not isinstance(keep_last_n, int) or isinstance(keep_last_n, bool) or keep_last_n < 1:
            raise ValueError("keep_last_n must be at least 1")

        backups = self.list_backups()

        if len(backups) <= keep_last_n:
            return {
                "success": True,
                "deleted_count": 0,
                "remaining_count": len(backups),
                "message": f"No cleanup needed. Current backups: {len(backups)}"
            }

        # Delete old backups
        backups_to_delete = backups[keep_last_n:]
        deleted_count = 0

        for backup in backups_to_delete:
            try:
                self.delete_backup(backup["filename"])
                deleted_count += 1
            except Exception as e:
                logger.warning("Could not delete backup %s: %s", backup["filename"], type(e).__name__)

        return {
            "success": True,
            "deleted_count": deleted_count,
            "remaining_count": len(backups) - deleted_count,
            "message": f"Cleaned up {deleted_count} old backups"
        }

    def get_database_info(self) -> Dict[str, any]:
        """Get information about the current database"""
        conn = self._connection()
        return {
            "database_type": "postgresql",
            "database_url": f"{conn['host']}:{conn['port']}/{conn['database']}",
            "exists": True
        }


# Singleton instance
backup_service = BackupService()
