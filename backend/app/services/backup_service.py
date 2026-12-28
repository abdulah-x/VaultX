"""
Database backup, restore and switch-over (PostgreSQL + TimescaleDB).

Backup
    `pg_dump -Fc` of the live database, taken on an exported snapshot, with a
    JSON manifest next to it (`<name>_metadata.json`): alembic revision,
    TimescaleDB and server version, row count of every table, hypertables,
    policies, continuous aggregates, a schema fingerprint, size and SHA-256.
    The counts are read on the same snapshot pg_dump uses, so they describe
    exactly what is in the file even while the price pipeline keeps writing.

Restore
    A dump of a TimescaleDB database cannot be restored over a live one
    (pg_restore's DROP/ALTER ... ONLY statements are refused on hypertables).
    The procedure TimescaleDB documents is followed instead: a NEW database is
    created, the extension is installed in it, `timescaledb_pre_restore()`,
    `pg_restore`, `timescaledb_post_restore()`. The restored database is then
    checked against the manifest and left next to the live one as
    `<db>_restored_<id>`. Restoring never touches the live database.

Switch-over
    Two ways to start using a restored database:
      A. point DATABASE_URL at `<db>_restored_<id>` and restart the stack;
      B. `promote_restore(id)`: inside ONE transaction the live database is
         renamed to `<db>_before_restore_<id>` and the restored one takes its
         name. Every connection to both is terminated first; all of them are
         replaced on next use (the pools run with pool_pre_ping). Nothing is
         deleted, and `rollback_restore(id)` swaps the two back the same way.

Scheduled backups
    `run_scheduled_backup()` (also `python -m services.backup_service
    scheduled`) creates a backup and prunes older scheduled ones, keeping N
    daily and M weekly. No cleanup ever deletes the newest valid backup.

Everything here blocks (subprocesses, database I/O): call it from a worker
thread, never from the event loop.
"""

import argparse
import contextlib
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.pool import NullPool

from database.connection import BACKUP_DIR, IS_POSTGRES, DATABASE_URL

logger = logging.getLogger(__name__)

BACKEND_DIR = Path(__file__).resolve().parents[2]


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        logger.warning("%s=%r is not a number; using %s", name, raw, default)
        value = default
    return max(minimum, value)


# pg_dump / pg_restore are killed after this long so a stuck lock cannot hold a
# request (and the worker thread running it) forever.
PG_TOOL_TIMEOUT_SECONDS = _env_int("BACKUP_TOOL_TIMEOUT_SECONDS", 900, minimum=10)

# The database the service connects to for CREATE/ALTER/DROP DATABASE and for
# its locks. It must exist on the same server and must not be the live one.
MAINTENANCE_DATABASE = (os.getenv("BACKUP_MAINTENANCE_DB") or "postgres").strip()

# Retention of scheduled backups (run_scheduled_backup).
KEEP_DAILY = _env_int("BACKUP_KEEP_DAILY", 7, minimum=1)
KEEP_WEEKLY = _env_int("BACKUP_KEEP_WEEKLY", 4, minimum=0)
# run_scheduled_backup() does nothing while the newest scheduled backup is
# younger than this, so a scheduler may simply call it on every tick.
SCHEDULED_INTERVAL_HOURS = _env_int("BACKUP_INTERVAL_HOURS", 24, minimum=0)

MANIFEST_VERSION = 2
BACKUP_SUFFIX = ".dump"
# Backups made before the manifest existed are custom-format dumps named .sql.
LEGACY_SUFFIX = ".sql"
PARTIAL_SUFFIX = ".partial"
SCHEDULED_NAME = "scheduled"
# Name prefixes of backups that scheduled runs created ("daily" is what the
# /auto-backup endpoint used before).
_SCHEDULED_PREFIXES = (f"{SCHEDULED_NAME}_", "daily_")

RESTORED_INFIX = "_restored_"
PARKED_INFIX = "_before_restore_"
_MAX_IDENTIFIER_LENGTH = 63

_BACKUP_NAME_RE = re.compile(r'[A-Za-z0-9_-]{1,64}')
# What a backup run can produce: <name>_<YYYYmmdd>_<HHMMSS>.dump (or the legacy .sql)
_BACKUP_FILE_RE = re.compile(r'[A-Za-z0-9_-]{1,96}\.(?:dump|sql)')
_RESTORE_ID_RE = re.compile(r'\d{8}_\d{6}')
_MARKER_PREFIX = "vaultx-restore:"

# pg_advisory_lock keys, taken in the maintenance database so that every API
# worker and every CLI run of ONE installation contends for the same lock.
# The lock is the pair (namespace of the live database's name, role): another
# installation, or a test run, with its own database on the same server has
# its own three locks and is not held up by this one (see _lock_namespace).
_LOCK_NAMESPACE_PREFIX = "vaultx-backup:"
_LOCK_RESTORE = 1   # one restore / promote / rollback / drop at a time
_LOCK_SWAP = 2      # exclusive: promote and rollback; shared: a running pg_dump
_LOCK_SCHEDULED = 3  # one scheduled run at a time


def _lock_namespace(database: str) -> int:
    """The first advisory-lock key of the installation whose live database is
    called `database`: a stable 31-bit number, so it fits the int4 argument of
    pg_try_advisory_lock(int4, int4) as a non-negative value.

    `database` must be the CONFIGURED name of the live database (the one in
    DATABASE_URL), never `current_database()` or a name read from the server:
    promote and rollback rename databases while they hold these locks, and the
    configured name is the one thing every process agrees on before, during
    and after a switch (the name stays, the database behind it changes).

    Two different names can share a number (1 in 2^31); they would then
    exclude each other as all installations did before, nothing worse.
    """
    return zlib.crc32((_LOCK_NAMESPACE_PREFIX + database).encode("utf-8")) & 0x7FFFFFFF

# First id TimescaleDB gives to a job a user (or a migration) created; the ids
# below it are the extension's own housekeeping jobs.
_FIRST_USER_JOB_ID = 1000

# How long the swap waits for the database-level lock and for one statement.
_SWAP_LOCK_TIMEOUT = "20s"
_SWAP_STATEMENT_TIMEOUT = "60s"
_REAPER_INTERVAL_SECONDS = 0.05

MAINTENANCE_INFO_KEY = "vaultx:maintenance:db_switch"
# Written to the backup directory for the duration of a switch-over, so that a
# process that died in the middle of one is noticed and cleaned up after.
SWITCH_JOURNAL_NAME = ".switch_in_progress"
_MAINTENANCE_TTL_SECONDS = 300
_CACHE_PREFIX = "vaultx:cache:"


class BackupError(Exception):
    """A backup or restore could not be completed. The message is safe to show."""


class InvalidBackupName(ValueError):
    """A backup name, file name or restore id that is not acceptable."""


class BackupBusy(BackupError):
    """Another restore, switch-over or scheduled run holds the lock."""


class BackupRefused(BackupError):
    """The operation was refused before anything was changed. `code` says why."""

    def __init__(self, message: str, code: str = "BACKUP_REFUSED"):
        super().__init__(message)
        self.code = code


class RestoreValidationError(BackupError):
    """The restored database does not match the backup's manifest."""

    def __init__(self, problems: List[str]):
        self.problems = list(problems)
        shown = "; ".join(self.problems[:5])
        more = f" (+{len(self.problems) - 5} more)" if len(self.problems) > 5 else ""
        super().__init__(f"The restored database failed validation: {shown}{more}")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ident(name: str) -> str:
    """A double-quoted SQL identifier."""
    return '"' + str(name).replace('"', '""') + '"'


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _major(version: Optional[str]) -> Optional[str]:
    return str(version).split(".")[0] if version else None


class BackupService:
    """Backups, restores into a fresh database, and the switch-over."""

    def __init__(self, database_url: Optional[Any] = None):
        # The live database this service works for. None (the application's
        # own instance) follows DATABASE_URL; a URL makes an instance for
        # another database on purpose.
        self._database_url = database_url
        # BACKUP_DIR overrides the default (backend/backups, a named volume
        # under Docker Compose), e.g. to write to a mounted off-host disk.
        self.backup_dir = Path(os.getenv("BACKUP_DIR") or BACKUP_DIR)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        # A dump is the whole database: readable by the application user only.
        try:
            self.backup_dir.chmod(0o700)
        except OSError as e:
            logger.warning("The backup directory could not be made private: %s", type(e).__name__)
        self.is_postgres = IS_POSTGRES
        self._validity_cache: Dict[Tuple[str, int, int], bool] = {}

    # ------------------------------------------------------------------
    # Name and path validation
    # ------------------------------------------------------------------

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

    @staticmethod
    def validate_restore_id(restore_id: str) -> str:
        """The id a restore returned: YYYYmmdd_HHMMSS."""
        if not isinstance(restore_id, str) or not _RESTORE_ID_RE.fullmatch(restore_id):
            raise InvalidBackupName("restore_id must look like 20260131_235959")
        return restore_id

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

    @staticmethod
    def _manifest_path(backup_path: Path) -> Path:
        return backup_path.with_name(f"{backup_path.stem}_metadata.json")

    # ------------------------------------------------------------------
    # Connections and pg tooling
    # ------------------------------------------------------------------

    def _url(self):
        return make_url(self._database_url if self._database_url is not None else DATABASE_URL)

    def _connection(self) -> Dict[str, str]:
        if not self.is_postgres:
            raise BackupError("Backups are only supported for PostgreSQL")
        url = self._url()
        return {
            "host": url.host or "localhost",
            "port": str(url.port or 5432),
            "username": url.username or "",
            "password": url.password or "",
            "database": url.database or "",
        }

    @contextlib.contextmanager
    def _connect(self, database: Optional[str] = None, autocommit: bool = True) -> Iterator[Connection]:
        """One short-lived connection of its own (never from the request pool)."""
        if not self.is_postgres:
            raise BackupError("Backups are only supported for PostgreSQL")
        url = self._url()
        if database is not None:
            url = url.set(database=database)
        engine = create_engine(
            url,
            poolclass=NullPool,
            hide_parameters=True,
            connect_args={"connect_timeout": 10, "application_name": "vaultx-backup"},
        )
        try:
            with engine.connect() as connection:
                if autocommit:
                    connection = connection.execution_options(isolation_level="AUTOCOMMIT")
                yield connection
        finally:
            engine.dispose()

    def _maintenance(self) -> "contextlib.AbstractContextManager[Connection]":
        if MAINTENANCE_DATABASE == self._connection()["database"]:
            raise BackupError("BACKUP_MAINTENANCE_DB must not be the live database")
        return self._connect(MAINTENANCE_DATABASE)

    def _run_pg_tool(self, cmd: List[str], password: str, action: str) -> None:
        env = os.environ.copy()
        env['PGPASSWORD'] = password
        try:
            subprocess.run(
                cmd, env=env, check=True, capture_output=True, text=True,
                timeout=PG_TOOL_TIMEOUT_SECONDS,
                umask=0o077,  # a dump file is private from its first byte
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

    # ------------------------------------------------------------------
    # Locks
    # ------------------------------------------------------------------

    @contextlib.contextmanager
    def _lock(self, key: int, what: str, shared: bool = False) -> Iterator[None]:
        """A session-level advisory lock, or BackupBusy when it is taken.

        Held on a connection of its own for as long as the block runs, so it is
        visible to every worker process and released by the server if this
        process dies.

        The lock belongs to this installation's live database: it is keyed by
        that database's configured name (never by what a connection is
        attached to; this one is attached to the maintenance database), so it
        means the same before, during and after a promote or rollback, and it
        does not contend with another database's backups on the same server.
        """
        function = "pg_try_advisory_lock_shared" if shared else "pg_try_advisory_lock"
        namespace = _lock_namespace(self._connection()["database"])
        with self._maintenance() as connection:
            acquired = connection.execute(
                text(f"SELECT {function}(:namespace, :key)"),
                {"namespace": namespace, "key": key},
            ).scalar()
            if not acquired:
                raise BackupBusy(f"{what} is already in progress. Try again when it has finished.")
            # Closing the connection releases the lock.
            yield

    # ------------------------------------------------------------------
    # Database state (the manifest's content, and what a restore is checked against)
    # ------------------------------------------------------------------

    @staticmethod
    def _collect_state(connection: Connection) -> Dict[str, Any]:
        """Everything a restored database has to reproduce."""
        state: Dict[str, Any] = {}
        state["server_version"] = connection.execute(text("SHOW server_version")).scalar()
        state["timescaledb_version"] = connection.execute(
            text("SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
        ).scalar()
        state["database_size_bytes"] = int(
            connection.execute(text("SELECT pg_database_size(current_database())")).scalar()
        )

        tables = list(
            connection.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema() ORDER BY 1")
            ).scalars()
        )
        state["alembic_revision"] = (
            sorted(connection.execute(text("SELECT version_num FROM alembic_version")).scalars())
            if "alembic_version" in tables
            else []
        )
        # count(*) on a hypertable covers its chunks, compressed ones included.
        state["tables"] = {
            table: int(connection.execute(text(f"SELECT count(*) FROM {_ident(table)}")).scalar())
            for table in tables
        }

        state["hypertables"] = []
        state["continuous_aggregates"] = []
        state["jobs"] = []
        if state["timescaledb_version"]:
            compressed = {
                (schema, name): int(count)
                for schema, name, count in connection.execute(
                    text(
                        "SELECT hypertable_schema, hypertable_name, count(*) "
                        "FROM timescaledb_information.chunks WHERE is_compressed GROUP BY 1, 2"
                    )
                )
            }
            for schema, name, chunks, enabled in connection.execute(
                text(
                    "SELECT hypertable_schema, hypertable_name, num_chunks, compression_enabled "
                    "FROM timescaledb_information.hypertables ORDER BY 1, 2"
                )
            ):
                state["hypertables"].append({
                    "schema": schema,
                    "name": name,
                    "num_chunks": int(chunks),
                    "compression_enabled": bool(enabled),
                    "compressed_chunks": compressed.get((schema, name), 0),
                })
            for view_schema, view, mat_schema, mat_name, materialized_only in list(connection.execute(
                text(
                    "SELECT view_schema, view_name, materialization_hypertable_schema, "
                    "materialization_hypertable_name, materialized_only "
                    "FROM timescaledb_information.continuous_aggregates ORDER BY 1, 2"
                )
            )):
                state["continuous_aggregates"].append({
                    "schema": view_schema,
                    "name": view,
                    "materialized_only": bool(materialized_only),
                    # Reading the view is the "is it queryable" check as well.
                    "rows": int(connection.execute(
                        text(f"SELECT count(*) FROM {_ident(view_schema)}.{_ident(view)}")
                    ).scalar()),
                    "materialized_rows": int(connection.execute(
                        text(f"SELECT count(*) FROM {_ident(mat_schema)}.{_ident(mat_name)}")
                    ).scalar()),
                })
            for job_id, proc, schema, name, interval, config, scheduled in connection.execute(
                text(
                    "SELECT job_id, proc_name, hypertable_schema, hypertable_name, "
                    "schedule_interval, config, scheduled "
                    "FROM timescaledb_information.jobs WHERE job_id >= :first ORDER BY job_id"
                ),
                {"first": _FIRST_USER_JOB_ID},
            ):
                state["jobs"].append({
                    "job_id": int(job_id),
                    "proc_name": proc,
                    "hypertable": f"{schema}.{name}" if name else None,
                    "schedule_interval": str(interval),
                    "config": config,
                    "scheduled": bool(scheduled),
                })

        fingerprint_source = {
            "columns": [list(row) for row in connection.execute(text(
                "SELECT table_name, column_name, udt_name, is_nullable, character_maximum_length, "
                "numeric_precision, numeric_scale, column_default "
                "FROM information_schema.columns WHERE table_schema = current_schema() "
                "ORDER BY table_name, ordinal_position"
            ))],
            "indexes": [list(row) for row in connection.execute(text(
                "SELECT tablename, indexname, indexdef FROM pg_indexes "
                "WHERE schemaname = current_schema() ORDER BY 1, 2"
            ))],
            "constraints": [list(row) for row in connection.execute(text(
                "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) "
                "FROM pg_constraint WHERE connamespace = current_schema()::regnamespace "
                "ORDER BY 1, 2"
            ))],
        }
        state["schema_fingerprint"] = hashlib.sha256(
            json.dumps(fingerprint_source, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        return state

    @staticmethod
    def _compare_state(expected: Dict[str, Any], actual: Dict[str, Any]) -> List[str]:
        """Differences between a manifest and a restored database, as sentences."""
        problems: List[str] = []

        if list(expected.get("alembic_revision") or []) != list(actual.get("alembic_revision") or []):
            problems.append(
                f"alembic revision is {actual.get('alembic_revision')}, "
                f"the backup was taken at {expected.get('alembic_revision')}"
            )
        if expected.get("timescaledb_version") != actual.get("timescaledb_version"):
            problems.append(
                f"TimescaleDB version is {actual.get('timescaledb_version')}, "
                f"the backup was taken with {expected.get('timescaledb_version')}"
            )

        want_tables = expected.get("tables") or {}
        have_tables = actual.get("tables") or {}
        for table in sorted(set(want_tables) | set(have_tables)):
            if table not in have_tables:
                problems.append(f"table {table} is missing")
            elif table not in want_tables:
                problems.append(f"unexpected table {table}")
            elif int(want_tables[table]) != int(have_tables[table]):
                problems.append(
                    f"table {table} has {have_tables[table]} rows, the backup recorded {want_tables[table]}"
                )

        def keyed(items, *fields):
            return {tuple(item.get(field) for field in fields): item for item in items or []}

        want = keyed(expected.get("hypertables"), "schema", "name")
        have = keyed(actual.get("hypertables"), "schema", "name")
        for key in sorted(set(want) | set(have), key=str):
            label = ".".join(str(part) for part in key)
            if key not in have:
                problems.append(f"hypertable {label} is missing")
            elif key not in want:
                problems.append(f"unexpected hypertable {label}")
            else:
                for field in ("num_chunks", "compression_enabled", "compressed_chunks"):
                    if want[key].get(field) != have[key].get(field):
                        problems.append(
                            f"hypertable {label}: {field} is {have[key].get(field)}, "
                            f"the backup recorded {want[key].get(field)}"
                        )

        want = keyed(expected.get("continuous_aggregates"), "schema", "name")
        have = keyed(actual.get("continuous_aggregates"), "schema", "name")
        for key in sorted(set(want) | set(have), key=str):
            label = ".".join(str(part) for part in key)
            if key not in have:
                problems.append(f"continuous aggregate {label} is missing")
            elif key not in want:
                problems.append(f"unexpected continuous aggregate {label}")
            else:
                for field in ("materialized_only", "rows", "materialized_rows"):
                    if want[key].get(field) != have[key].get(field):
                        problems.append(
                            f"continuous aggregate {label}: {field} is {have[key].get(field)}, "
                            f"the backup recorded {want[key].get(field)}"
                        )

        def job_key(job):
            return (
                job.get("proc_name"),
                job.get("hypertable"),
                job.get("schedule_interval"),
                json.dumps(job.get("config"), sort_keys=True, default=str),
            )

        want_jobs = sorted(job_key(job) for job in expected.get("jobs") or [])
        have_jobs = sorted(job_key(job) for job in actual.get("jobs") or [])
        if want_jobs != have_jobs:
            missing = [job[0] for job in want_jobs if job not in have_jobs]
            extra = [job[0] for job in have_jobs if job not in want_jobs]
            problems.append(f"policies differ (missing: {missing or 'none'}, unexpected: {extra or 'none'})")

        if expected.get("schema_fingerprint") and (
            expected.get("schema_fingerprint") != actual.get("schema_fingerprint")
        ):
            problems.append("columns, indexes or constraints differ from the backup's schema")

        return problems

    # ------------------------------------------------------------------
    # Manifests
    # ------------------------------------------------------------------

    def _load_manifest(self, backup_path: Path) -> Optional[Dict[str, Any]]:
        manifest_file = self._manifest_path(backup_path)
        if not manifest_file.is_file():
            return None
        try:
            with open(manifest_file, "r", encoding="utf-8") as handle:
                manifest = json.load(handle)
        except (OSError, ValueError):
            return None
        return manifest if isinstance(manifest, dict) else None

    @staticmethod
    def _is_restorable_manifest(manifest: Optional[Dict[str, Any]]) -> bool:
        return bool(
            manifest
            and manifest.get("manifest_version", 0) >= MANIFEST_VERSION
            and manifest.get("sha256")
            and isinstance(manifest.get("tables"), dict)
        )

    def verify_backup(self, backup_file: str) -> Dict[str, Any]:
        """Recompute a backup's size and SHA-256 and compare them with its manifest."""
        path = self.resolve_backup_file(backup_file)
        manifest = self._load_manifest(path)
        result: Dict[str, Any] = {
            "backup_file": path.name,
            "size_bytes": path.stat().st_size,
            "has_manifest": self._is_restorable_manifest(manifest),
            "valid": False,
        }
        if not result["has_manifest"]:
            result["reason"] = "no manifest with a checksum (a backup made by an older version)"
            return result
        result["sha256"] = _sha256_file(path)
        if result["size_bytes"] != manifest.get("backup_size_bytes"):
            result["reason"] = "size differs from the manifest"
        elif result["sha256"] != manifest.get("sha256"):
            result["reason"] = "checksum differs from the manifest"
        else:
            result["valid"] = True
        return result

    def _is_valid(self, backup_path: Path) -> bool:
        """verify_backup()["valid"], remembered per (file, size, mtime)."""
        try:
            stat = backup_path.stat()
        except OSError:
            return False
        key = (backup_path.name, stat.st_size, stat.st_mtime_ns)
        if key not in self._validity_cache:
            try:
                self._validity_cache[key] = bool(self.verify_backup(backup_path.name)["valid"])
            except (OSError, ValueError):
                self._validity_cache[key] = False
        return self._validity_cache[key]

    # ------------------------------------------------------------------
    # Backup
    # ------------------------------------------------------------------

    def create_backup(self, backup_name: Optional[str] = None, kind: str = "manual") -> Dict[str, Any]:
        """
        Create a backup of the live database and its manifest.

        Args:
            backup_name: Optional label; the file is `<label>_<UTC timestamp>.dump`
            kind: "manual" or "scheduled" (recorded in the manifest; retention
                treats the two separately)

        Returns:
            Dictionary with backup information
        """
        backup_name = self.validate_backup_name(backup_name)
        timestamp = _utcnow().strftime("%Y%m%d_%H%M%S")
        return self._backup_postgres(timestamp, backup_name, kind)

    def _backup_postgres(self, timestamp: str, backup_name: Optional[str] = None, kind: str = "manual") -> Dict:
        conn = self._connection()
        backup_file = self.backup_dir / f"{backup_name or 'backup'}_{timestamp}{BACKUP_SUFFIX}"
        partial_file = backup_file.with_name(backup_file.name + PARTIAL_SUFFIX)
        if backup_file.exists() or partial_file.exists():
            raise BackupRefused("A backup with this name and timestamp already exists", "BACKUP_EXISTS")
        self._recover_interrupted_switch()

        try:
            # Shared with promote/rollback's exclusive lock: a switch-over
            # terminates every connection to the live database, pg_dump's too.
            with self._lock(_LOCK_SWAP, "A database switch-over", shared=True):
                with self._connect(autocommit=False) as connection:
                    # The snapshot the row counts are read on is handed to
                    # pg_dump, so manifest and dump describe the same instant.
                    connection = connection.execution_options(isolation_level="REPEATABLE READ")
                    connection.execute(text("SET TRANSACTION READ ONLY"))
                    snapshot = connection.execute(text("SELECT pg_export_snapshot()")).scalar()
                    state = self._collect_state(connection)

                    # The format and options TimescaleDB documents for a logical
                    # backup: a plain custom-format dump of the whole database
                    # (never of single hypertables). Ownership and privileges
                    # are left out at restore time instead.
                    cmd = [
                        "pg_dump",
                        "-h", conn["host"],
                        "-p", conn["port"],
                        "-U", conn["username"],
                        "-d", conn["database"],
                        "-F", "c",
                        f"--snapshot={snapshot}",
                        "-f", str(partial_file),
                    ]
                    self._run_pg_tool(cmd, conn["password"], "Backup")
                    connection.rollback()

            backup_size = partial_file.stat().st_size
            checksum = _sha256_file(partial_file)
            partial_file.replace(backup_file)
        except BaseException:
            partial_file.unlink(missing_ok=True)
            raise

        metadata = {
            "manifest_version": MANIFEST_VERSION,
            "kind": kind,
            "timestamp": timestamp,
            "backup_file": backup_file.name,
            "backup_size_bytes": backup_size,
            "sha256": checksum,
            "format": "pg_dump custom (-Fc)",
            "database_type": "postgresql",
            "created_at": _utcnow().isoformat(),
            "host": conn["host"],
            "database": conn["database"],
            "consistent_snapshot": True,
        }
        metadata.update(state)

        manifest_file = self._manifest_path(backup_file)
        manifest_tmp = manifest_file.with_name(manifest_file.name + PARTIAL_SUFFIX)
        with open(manifest_tmp, "w", encoding="utf-8") as handle:
            json.dump(metadata, handle, indent=2, default=str)
        manifest_tmp.replace(manifest_file)

        return {
            "success": True,
            "backup_file": backup_file.name,
            "size_mb": round(backup_size / (1024 * 1024), 2),
            "sha256": checksum,
            "timestamp": timestamp,
            "metadata": metadata,
        }

    # ------------------------------------------------------------------
    # Restore into a new database
    # ------------------------------------------------------------------

    def _known_alembic_revisions(self) -> Optional[set]:
        """Every revision id of this code base, or None if they cannot be read."""
        try:
            from alembic.config import Config
            from alembic.script import ScriptDirectory

            config = Config(str(BACKEND_DIR / "alembic.ini"))
            config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
            return {script.revision for script in ScriptDirectory.from_config(config).walk_revisions()}
        except Exception as e:  # missing files, a broken revision graph
            logger.warning("Alembic revisions could not be read: %s", type(e).__name__)
            return None

    def _check_lineage(
        self,
        manifest: Optional[Dict[str, Any]],
        server: Dict[str, Any],
        allow_version_mismatch: bool,
        allow_unknown_revision: bool,
    ) -> List[str]:
        """Refuse a dump this installation cannot be expected to run. Returns warnings."""
        warnings: List[str] = []
        if manifest is None:
            return warnings

        dump_version = manifest.get("timescaledb_version")
        if dump_version and dump_version != server["timescaledb_default_version"]:
            if dump_version not in server["timescaledb_available_versions"]:
                raise BackupRefused(
                    f"The backup was taken with TimescaleDB {dump_version}, which is not installed "
                    f"on this server (it runs {server['timescaledb_default_version']}). "
                    "A dump can only be restored into the same TimescaleDB version.",
                    "TIMESCALEDB_VERSION_UNAVAILABLE",
                )
            if _major(dump_version) != _major(server["timescaledb_default_version"]) and not allow_version_mismatch:
                raise BackupRefused(
                    f"The backup was taken with TimescaleDB {dump_version}; this server runs "
                    f"{server['timescaledb_default_version']}, a different major version. "
                    "Pass allow_version_mismatch to restore it anyway.",
                    "TIMESCALEDB_VERSION_MISMATCH",
                )
            warnings.append(
                f"The restored database runs TimescaleDB {dump_version} (as in the backup), not the "
                f"server's {server['timescaledb_default_version']}. Run ALTER EXTENSION timescaledb "
                "UPDATE in it before or right after switching to it."
            )

        if _major(manifest.get("server_version")) != _major(server["server_version"]):
            warnings.append(
                f"The backup comes from PostgreSQL {manifest.get('server_version')}; "
                f"this server is {server['server_version']}."
            )

        revisions = list(manifest.get("alembic_revision") or [])
        known = self._known_alembic_revisions()
        unknown = [r for r in revisions if known is not None and r not in known]
        if (not revisions or unknown or known is None) and not allow_unknown_revision:
            if not revisions:
                reason = "has no alembic revision"
            elif known is None:
                reason = "could not be compared with this installation's migrations"
            else:
                reason = f"is at alembic revision {', '.join(unknown)}, which this code base does not know"
            raise BackupRefused(
                f"The backup {reason}: it was made by a different (probably newer) version of the "
                "application. Pass allow_unknown_revision to restore it anyway.",
                "ALEMBIC_REVISION_UNKNOWN",
            )
        return warnings

    def _server_info(self) -> Dict[str, Any]:
        live = self._connection()["database"]
        with self._maintenance() as connection:
            row = connection.execute(
                text(
                    "SELECT pg_encoding_to_char(encoding), datcollate, datctype "
                    "FROM pg_database WHERE datname = :name"
                ),
                {"name": live},
            ).first()
            if row is None:
                raise BackupError("The live database could not be found on the server")
            role = connection.execute(
                text("SELECT rolsuper, rolcreatedb FROM pg_roles WHERE rolname = current_user")
            ).first()
            return {
                "server_version": connection.execute(text("SHOW server_version")).scalar(),
                "encoding": row[0],
                "collate": row[1],
                "ctype": row[2],
                "is_superuser": bool(role and role[0]),
                "can_create_database": bool(role and (role[0] or role[1])),
                "timescaledb_default_version": connection.execute(text(
                    "SELECT default_version FROM pg_available_extensions WHERE name = 'timescaledb'"
                )).scalar(),
                "timescaledb_available_versions": set(connection.execute(text(
                    "SELECT version FROM pg_available_extension_versions WHERE name = 'timescaledb'"
                )).scalars()),
            }

    def _database_exists(self, connection: Connection, name: str) -> bool:
        return connection.execute(
            text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": name}
        ).first() is not None

    def _read_marker(self, connection: Connection, name: str) -> Optional[Dict[str, Any]]:
        comment = connection.execute(
            text(
                "SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = :name"
            ),
            {"name": name},
        ).scalar()
        if not comment or not comment.startswith(_MARKER_PREFIX):
            return None
        try:
            marker = json.loads(comment[len(_MARKER_PREFIX):])
        except ValueError:
            return None
        return marker if isinstance(marker, dict) else None

    @staticmethod
    def _marker_sql(name: str, marker: Optional[Dict[str, Any]]) -> str:
        if marker is None:
            return f"COMMENT ON DATABASE {_ident(name)} IS NULL"
        payload = _MARKER_PREFIX + json.dumps(marker, sort_keys=True, default=str)
        return f"COMMENT ON DATABASE {_ident(name)} IS '" + payload.replace("'", "''") + "'"

    def _drop_database(self, name: str) -> None:
        """DROP DATABASE for one of this service's own databases, never the live one."""
        live = self._connection()["database"]
        if name == live or not (name.startswith(live + RESTORED_INFIX) or name.startswith(live + PARKED_INFIX)):
            raise BackupError("Refusing to drop a database this service did not create")
        self._background_workers(name, "stop")
        with self._maintenance() as connection:
            connection.execute(text(f"DROP DATABASE IF EXISTS {_ident(name)} WITH (FORCE)"))

    def _background_workers(self, database: str, action: str) -> bool:
        """start / stop / restart TimescaleDB's job scheduler for one database."""
        # The schema these functions live in was renamed in TimescaleDB 2.12.
        failure = ""
        for schema in ("_timescaledb_functions", "_timescaledb_internal"):
            try:
                with self._connect(database) as connection:
                    connection.execute(text(f"SELECT {schema}.{action}_background_workers()"))
                return True
            except Exception as e:
                failure = type(e).__name__
        logger.warning("Could not %s TimescaleDB background workers in %s: %s", action, database, failure)
        return False

    def restore_backup(
        self,
        backup_file: str,
        allow_unverified: bool = False,
        allow_version_mismatch: bool = False,
        allow_unknown_revision: bool = False,
        keep_failed: bool = False,
    ) -> Dict[str, Any]:
        """
        Restore a backup into a NEW database, `<db>_restored_<id>`, and validate it.

        The live database is not touched. Use the result's `restore_id` with
        `promote_restore` to switch over, or point DATABASE_URL at the new
        database and restart.

        Args:
            backup_file: Name of the backup file to restore
            allow_unverified: accept a backup without a manifest/checksum (one
                made by an older version); the restore is then only checked
                structurally, not against recorded row counts
            allow_version_mismatch: accept a dump from another TimescaleDB
                major version, if that version is installed on the server
            allow_unknown_revision: accept a dump whose alembic revision this
                code base does not know
            keep_failed: leave the new database in place when validation fails

        Raises:
            BackupRefused: checksum mismatch, missing manifest, wrong lineage
            RestoreValidationError: restored, but it does not match the manifest
            BackupBusy: another restore or switch-over is running
        """
        backup_path = self.resolve_backup_file(backup_file)
        conn = self._connection()
        live = conn["database"]

        manifest = self._load_manifest(backup_path)
        if not self._is_restorable_manifest(manifest):
            if not allow_unverified:
                raise BackupRefused(
                    "This backup has no manifest with a checksum (it was made by an older version), "
                    "so it cannot be verified. Pass allow_unverified to restore it anyway.",
                    "BACKUP_UNVERIFIED",
                )
            manifest = None
        else:
            if backup_path.stat().st_size != manifest.get("backup_size_bytes"):
                raise BackupRefused(
                    "The backup file's size differs from its manifest: the file is incomplete or was replaced.",
                    "BACKUP_CHECKSUM_MISMATCH",
                )
            if _sha256_file(backup_path) != manifest.get("sha256"):
                raise BackupRefused(
                    "The backup file's checksum differs from its manifest: the file is damaged or was replaced.",
                    "BACKUP_CHECKSUM_MISMATCH",
                )

        server = self._server_info()
        if not server["can_create_database"]:
            raise BackupRefused(
                "The database role may not create databases, which a restore needs.",
                "INSUFFICIENT_PRIVILEGE",
            )
        warnings = self._check_lineage(manifest, server, allow_version_mismatch, allow_unknown_revision)

        with self._lock(_LOCK_RESTORE, "Another restore or switch-over"):
            restore_id = _utcnow().strftime("%Y%m%d_%H%M%S")
            target = f"{live}{RESTORED_INFIX}{restore_id}"
            if len(target) > _MAX_IDENTIFIER_LENGTH:
                raise BackupError("The database name is too long to derive a restore target from")

            with self._maintenance() as connection:
                if self._database_exists(connection, target):
                    raise BackupBusy("A restore with this id already exists. Try again in a moment.")
                # template0, not template1: the image's template1 already has the
                # extension, in the server's version; the dump's version is
                # installed explicitly below.
                connection.execute(text(
                    f"CREATE DATABASE {_ident(target)} TEMPLATE template0 "
                    f"ENCODING '{server['encoding']}' "
                    f"LC_COLLATE '{server['collate']}' LC_CTYPE '{server['ctype']}'"
                ))

            try:
                validation = self._restore_into(target, backup_path, manifest, conn)
                # After the validation, which compares with the manifest. Here
                # and not only in the switch: DATABASE_URL may be pointed at
                # the restored database by hand.
                self._end_sessions_in(target, "database_restored")
                marker = {
                    "restore_id": restore_id,
                    "state": "restored",
                    "backup_file": backup_path.name,
                    "sha256": manifest.get("sha256") if manifest else None,
                    "validated": validation["level"],
                    "alembic_revision": validation["alembic_revision"],
                    "restored_at": _utcnow().isoformat(),
                }
                with self._maintenance() as connection:
                    connection.execute(text(self._marker_sql(target, marker)))
            except BaseException:
                if keep_failed:
                    logger.warning("Restore failed; database %s was kept for inspection", target)
                else:
                    try:
                        self._drop_database(target)
                    except Exception as e:
                        logger.error("Could not drop %s after a failed restore: %s", target, type(e).__name__)
                raise

        return {
            "success": True,
            "restore_id": restore_id,
            "restored_from": backup_path.name,
            "restored_database": target,
            "live_database": live,
            "live_database_changed": False,
            "host": conn["host"],
            "validation": validation,
            "warnings": warnings,
            "next_steps": [
                f"The live database '{live}' was not changed. The backup was restored into "
                f"'{target}' and checked.",
                f"To switch without restarting: POST /api/backup/restore/{restore_id}/promote with "
                f"{{\"confirm\": \"{live}\"}}. The live database is kept as "
                f"'{live}{PARKED_INFIX}{restore_id}' and can be switched back with .../rollback.",
                f"To switch by hand: stop the stack, set the database name in DATABASE_URL "
                f"(POSTGRES_DB under Docker Compose) to '{target}', and start it again.",
                f"To discard it: DELETE /api/backup/restore/{restore_id}.",
            ],
        }

    def _restore_into(
        self, target: str, backup_path: Path, manifest: Optional[Dict[str, Any]], conn: Dict[str, str]
    ) -> Dict[str, Any]:
        """TimescaleDB's documented restore into the empty database `target`, then validation."""
        timescale = manifest.get("timescaledb_version") if manifest else True
        if timescale:
            with self._connect(target) as connection:
                version = f" VERSION '{timescale}'" if isinstance(timescale, str) else ""
                connection.execute(text(f"CREATE EXTENSION IF NOT EXISTS timescaledb{version}"))
                connection.execute(text("SELECT timescaledb_pre_restore()"))

        cmd = [
            "pg_restore",
            "-h", conn["host"],
            "-p", conn["port"],
            "-U", conn["username"],
            "-d", target,
            "--no-owner",
            "--no-privileges",
            "--no-tablespaces",
            "--exit-on-error",
            "-F", "c",
            str(backup_path),
        ]
        self._run_pg_tool(cmd, conn["password"], "Restore")

        # A new session: the one that ran pre_restore has restoring = on.
        with self._connect(target) as connection:
            paused: List[int] = []
            if timescale:
                connection.execute(text("SELECT timescaledb_post_restore()"))
                # post_restore restarts the job scheduler. Compression,
                # retention and refresh policies would change the very numbers
                # the validation compares, so they are held until it is done.
                paused = [int(job_id) for job_id in connection.execute(
                    text(
                        "SELECT job_id FROM timescaledb_information.jobs "
                        "WHERE job_id >= :first AND scheduled"
                    ),
                    {"first": _FIRST_USER_JOB_ID},
                ).scalars()]
                for job_id in paused:
                    connection.execute(
                        text("SELECT alter_job(:job_id, scheduled => false)"), {"job_id": job_id}
                    )
                if connection.execute(text("SHOW timescaledb.restoring")).scalar() != "off":
                    raise RestoreValidationError(["timescaledb.restoring is still on"])

            state = self._collect_state(connection)
            for job in state["jobs"]:
                if job["job_id"] in paused:
                    job["scheduled"] = True

            if manifest is not None:
                problems = self._compare_state(manifest, state)
                level = "manifest"
            else:
                # Nothing to compare with: the dump restored without error and
                # every table, hypertable and continuous aggregate was read.
                problems = [] if state["alembic_revision"] else ["no alembic_version table or revision"]
                level = "structural"
            if problems:
                raise RestoreValidationError(problems)

            # Planner statistics are not part of a dump.
            connection.execute(text("ANALYZE"))
            for job_id in paused:
                connection.execute(
                    text("SELECT alter_job(:job_id, scheduled => true)"), {"job_id": job_id}
                )

        return {
            "passed": True,
            "level": level,
            "alembic_revision": state["alembic_revision"],
            "timescaledb_version": state["timescaledb_version"],
            "tables": state["tables"],
            "hypertables": state["hypertables"],
            "continuous_aggregates": state["continuous_aggregates"],
            "policies": [job["proc_name"] for job in state["jobs"]],
            "schema_matches": bool(manifest and manifest.get("schema_fingerprint")),
        }

    def list_restores(self) -> List[Dict[str, Any]]:
        """Restored and parked (pre-switch) databases that belong to the live one."""
        self._recover_interrupted_switch()
        live = self._connection()["database"]
        restores: List[Dict[str, Any]] = []
        with self._maintenance() as connection:
            rows = connection.execute(
                text(
                    "SELECT datname, pg_database_size(oid) FROM pg_database "
                    "WHERE left(datname, :length) = :prefix ORDER BY datname"
                ),
                {"prefix": live + "_", "length": len(live) + 1},
            ).all()
            for name, size in rows:
                for infix, role in ((RESTORED_INFIX, "restored"), (PARKED_INFIX, "previous")):
                    restore_id = name[len(live) + len(infix):]
                    if name.startswith(live + infix) and _RESTORE_ID_RE.fullmatch(restore_id):
                        marker = self._read_marker(connection, name) or {}
                        restores.append({
                            "restore_id": restore_id,
                            "database": name,
                            "role": role,
                            "state": marker.get("state"),
                            "backup_file": marker.get("backup_file"),
                            "validated": marker.get("validated"),
                            "alembic_revision": marker.get("alembic_revision"),
                            "restored_at": marker.get("restored_at"),
                            "size_mb": round(int(size) / (1024 * 1024), 2),
                        })
        return restores

    def live_restore_state(self) -> Dict[str, Any]:
        """Whether the live database is a promoted restore, and from which backup."""
        live = self._connection()["database"]
        with self._maintenance() as connection:
            marker = self._read_marker(connection, live) or {}
        return {
            "live_database": live,
            "promoted_restore_id": marker.get("restore_id") if marker.get("state") == "promoted" else None,
            "promoted_from_backup": marker.get("backup_file") if marker.get("state") == "promoted" else None,
            "promoted_at": marker.get("promoted_at"),
        }

    def drop_restore(self, restore_id: str, target: str = "restored") -> Dict[str, Any]:
        """Drop `<db>_restored_<id>` (target="restored") or `<db>_before_restore_<id>` ("previous")."""
        restore_id = self.validate_restore_id(restore_id)
        if target not in ("restored", "previous"):
            raise InvalidBackupName("target must be 'restored' or 'previous'")
        live = self._connection()["database"]
        name = f"{live}{RESTORED_INFIX if target == 'restored' else PARKED_INFIX}{restore_id}"
        with self._lock(_LOCK_RESTORE, "Another restore or switch-over"):
            with self._maintenance() as connection:
                if not self._database_exists(connection, name):
                    raise FileNotFoundError("No such restored database")
            self._drop_database(name)
        return {"success": True, "dropped_database": name}

    # ------------------------------------------------------------------
    # Switch-over (promote / rollback)
    # ------------------------------------------------------------------

    def _alembic_revision_of(self, database: str) -> List[str]:
        with self._connect(database) as connection:
            if not connection.execute(text("SELECT to_regclass('alembic_version') IS NOT NULL")).scalar():
                return []
            return sorted(connection.execute(text("SELECT version_num FROM alembic_version")).scalars())

    def _user_ids_of(self, database: str) -> List[int]:
        try:
            with self._connect(database) as connection:
                return [int(i) for i in connection.execute(text("SELECT id FROM users")).scalars()]
        except Exception as e:
            logger.warning("Could not read user ids from %s: %s", database, type(e).__name__)
            return []

    def _swap_step(self, connection: Connection, statement: str) -> None:
        """One statement of the switch-over transaction (a seam for failure tests)."""
        connection.execute(text(statement))

    def _terminate_connections(self, stop: threading.Event, databases: List[str], errors: List[str]) -> None:
        """Keep terminating every session in `databases` until told to stop.

        Runs next to the rename: ALTER DATABASE ... RENAME takes an exclusive
        lock on the database first, which makes new connections wait, and then
        gives the sessions that are still connected a few seconds to go away.
        This is what makes them go away.
        """
        try:
            with self._maintenance() as connection:
                while not stop.is_set():
                    connection.execute(
                        text(
                            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                            "WHERE datname = ANY(:names) AND pid <> pg_backend_pid()"
                        ),
                        {"names": databases},
                    )
                    stop.wait(_REAPER_INTERVAL_SECONDS)
        except Exception as e:
            errors.append(type(e).__name__)

    def _swap_databases(
        self,
        live: str,
        incoming: str,
        park_as: str,
        live_marker: Dict[str, Any],
        parked_marker: Dict[str, Any],
    ) -> None:
        """`live` -> `park_as` and `incoming` -> `live`, atomically.

        Both renames and both markers are one transaction in the maintenance
        database: it either commits as a whole or leaves every name as it was.
        A client that is connecting meanwhile waits on the database lock and is
        then refused ("it seems to have just been dropped or renamed"); its
        retry resolves the name again and lands in the new live database. No
        connection can end up in the wrong one.
        """
        stop = threading.Event()
        reaper_errors: List[str] = []
        reaper = threading.Thread(
            target=self._terminate_connections,
            args=(stop, [live, incoming], reaper_errors),
            name="vaultx-db-switch-reaper",
            daemon=True,
        )
        try:
            with self._connect(MAINTENANCE_DATABASE, autocommit=False) as connection:
                connection.execute(text(f"SET LOCAL lock_timeout = '{_SWAP_LOCK_TIMEOUT}'"))
                connection.execute(text(f"SET LOCAL statement_timeout = '{_SWAP_STATEMENT_TIMEOUT}'"))
                reaper.start()
                try:
                    self._swap_step(connection, f"ALTER DATABASE {_ident(live)} RENAME TO {_ident(park_as)}")
                    self._swap_step(connection, f"ALTER DATABASE {_ident(incoming)} RENAME TO {_ident(live)}")
                    self._swap_step(connection, self._marker_sql(live, live_marker))
                    self._swap_step(connection, self._marker_sql(park_as, parked_marker))
                    connection.commit()
                except BaseException:
                    connection.rollback()
                    raise
        finally:
            stop.set()
            if reaper.is_alive():
                reaper.join(timeout=5)

    def _set_maintenance(self, info: Optional[Dict[str, Any]]) -> Optional[bool]:
        """Announce (or clear) the switch-over in Redis, and pause Binance access for it.

        The database itself is what stops requests during the switch; the flags
        keep sync and import calls from talking to the exchange and then
        failing to store the result. Both expire on their own, so a crashed
        process cannot leave them set. Returns whether this call set the
        Binance flag (None when Redis could not be used).
        """
        try:
            from services.binance.client import MAINTENANCE_FLAG_KEY, raw_redis
            redis_connection = raw_redis()
            if redis_connection is None:
                return None
            if info is not None:
                redis_connection.set(MAINTENANCE_INFO_KEY, json.dumps(info), ex=_MAINTENANCE_TTL_SECONDS)
                # nx: a flag an operator set by hand is left alone (and not cleared later).
                return bool(redis_connection.set(MAINTENANCE_FLAG_KEY, "1", ex=_MAINTENANCE_TTL_SECONDS, nx=True))
            redis_connection.delete(MAINTENANCE_INFO_KEY)
            return None
        except Exception as e:
            logger.warning("Maintenance flag could not be updated: %s", type(e).__name__)
            return None

    def _clear_binance_maintenance(self) -> None:
        try:
            from services.binance.client import MAINTENANCE_FLAG_KEY, raw_redis
            redis_connection = raw_redis()
            if redis_connection is not None:
                redis_connection.delete(MAINTENANCE_FLAG_KEY)
        except Exception as e:
            logger.warning("Binance maintenance flag could not be cleared: %s", type(e).__name__)

    def _recover_interrupted_switch(self) -> bool:
        """Clean up after a promote/rollback whose process died half-way.

        The renames are one transaction, so the server undid them by itself.
        What it cannot undo: the live database's TimescaleDB job scheduler was
        terminated with every other session and nobody restarted it, so
        compression, retention and aggregate refresh stand still, and the
        Binance maintenance flag stays set until it expires. The journal file
        says that happened; this puts both right. Called at the start of the
        operations below, so the next backup (the scheduled one at the latest)
        repairs it. Returns True if there was something to repair.
        """
        journal = self.backup_dir / SWITCH_JOURNAL_NAME
        if not journal.is_file():
            return False
        try:
            # A switch that is still running holds this lock: leave it alone.
            with self._lock(_LOCK_SWAP, "A database switch-over"):
                try:
                    entry = json.loads(journal.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    entry = {}
                logger.warning(
                    "A database switch-over (%s %s) was interrupted; restarting the job scheduler",
                    entry.get("action"), entry.get("restore_id"),
                )
                self._background_workers(self._connection()["database"], "restart")
                self._set_maintenance(None)
                if entry.get("set_binance_flag"):
                    self._clear_binance_maintenance()
                journal.unlink(missing_ok=True)
                return True
        except BackupBusy:
            return False

    def _end_sessions_in(self, database: str, reason: str) -> int:
        """End every open session recorded in a database that is about to go live.

        A refresh token is checked against its row alone, so an older copy of
        user_sessions would accept tokens again that were revoked since: signed
        out, stolen and noticed, or ended by a password change.
        """
        with self._connect(database) as connection:
            # A dump from before the table (or before revocation) has no session to end.
            if not connection.execute(text(
                "SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' "
                "AND table_name = 'user_sessions' AND column_name = 'revoked_reason'"
            )).first():
                return 0
            return connection.execute(
                text(
                    "UPDATE public.user_sessions SET revoked_at = timezone('UTC', now()), revoked_reason = :reason "
                    "WHERE revoked_at IS NULL"
                ),
                {"reason": reason},
            ).rowcount

    def _after_switch(self, user_ids: List[int]) -> Dict[str, Any]:
        """What has to follow a switch of the live database, in this and every other process."""
        outcome: Dict[str, Any] = {}

        # This process: drop the pooled connections now. Other workers and the
        # pipeline services hold connections the server has already closed;
        # pool_pre_ping replaces each of them on its next checkout.
        try:
            from database.connection import engine, health_engine
            engine.dispose()
            if health_engine is not engine:
                health_engine.dispose()
            outcome["pools_disposed"] = True
        except Exception as e:
            logger.warning("Connection pools could not be disposed: %s", type(e).__name__)
            outcome["pools_disposed"] = False

        outcome["caches_flushed"] = self._flush_caches()

        # Access tokens name a user id, and the ids of the two databases need
        # not mean the same people (an id registered after the backup can be
        # handed out again). Every session from before the switch is ended.
        revoked = 0
        try:
            from core.redis_client import redis_client
            for user_id in user_ids:
                if redis_client.invalidate_tokens_before_now(user_id):
                    revoked += 1
        except Exception as e:
            logger.warning("Sessions could not be revoked: %s", type(e).__name__)
        outcome["sessions_revoked"] = revoked == len(user_ids)
        outcome["users_signed_out"] = revoked
        return outcome

    @staticmethod
    def _flush_caches() -> bool:
        """Drop every cached result: they were computed from the other database."""
        try:
            from core.cache import clear_all_caches  # type: ignore[attr-defined]
        except ImportError:
            clear_all_caches = None
        if clear_all_caches is not None:
            try:
                # None means Redis could not complete the sweep.
                if clear_all_caches() is not None:
                    return True
            except Exception as e:
                logger.warning("clear_all_caches failed (%s); deleting the keys directly", type(e).__name__)
        try:
            from core.redis_client import redis_client

            def _delete(r):
                batch: List[str] = []
                for key in r.scan_iter(match=_CACHE_PREFIX + "*", count=500):
                    batch.append(key)
                    if len(batch) >= 500:
                        r.delete(*batch)
                        batch = []
                if batch:
                    r.delete(*batch)

            redis_client._run(_delete)
            return True
        except Exception as e:
            logger.warning("Cached results could not be flushed: %s", type(e).__name__)
            return False

    def _switch(
        self,
        restore_id: str,
        confirm: str,
        direction: str,
        allow_revision_mismatch: bool,
    ) -> Dict[str, Any]:
        restore_id = self.validate_restore_id(restore_id)
        live = self._connection()["database"]
        if confirm != live:
            raise BackupRefused(
                "confirm must be the name of the live database that will be replaced.", "CONFIRMATION_REQUIRED"
            )
        restored_name = f"{live}{RESTORED_INFIX}{restore_id}"
        parked_name = f"{live}{PARKED_INFIX}{restore_id}"
        if direction == "promote":
            incoming, park_as = restored_name, parked_name
        else:
            incoming, park_as = parked_name, restored_name

        self._recover_interrupted_switch()
        with self._lock(_LOCK_RESTORE, "Another restore or switch-over"), \
                self._lock(_LOCK_SWAP, "A backup"):
            with self._maintenance() as connection:
                if not self._database_exists(connection, incoming):
                    raise FileNotFoundError("No such restored database")
                if self._database_exists(connection, park_as):
                    raise BackupRefused(
                        f"Database '{park_as}' already exists; drop it first.", "SWITCH_TARGET_EXISTS"
                    )
                incoming_marker = self._read_marker(connection, incoming) or {}
                current_marker = self._read_marker(connection, live) or {}

            if direction == "promote":
                if incoming_marker.get("state") != "restored" or incoming_marker.get("restore_id") != restore_id:
                    raise BackupRefused(
                        "That database was not restored and validated by this service.", "NOT_A_VALIDATED_RESTORE"
                    )
            else:
                if (
                    current_marker.get("state") != "promoted"
                    or current_marker.get("restore_id") != restore_id
                    or incoming_marker.get("state") != "parked"
                ):
                    raise BackupRefused(
                        "The live database is not the promoted restore with this id.", "NOT_PROMOTED"
                    )

            live_revision = self._alembic_revision_of(live)
            incoming_revision = self._alembic_revision_of(incoming)
            if live_revision != incoming_revision and not allow_revision_mismatch:
                raise BackupRefused(
                    f"'{incoming}' is at alembic revision {incoming_revision or 'none'} and the running "
                    f"application uses {live_revision or 'none'}. Migrate it first (DATABASE_URL pointing "
                    "at it, `alembic upgrade head`), or pass allow_revision_mismatch and restart the "
                    "stack right after the switch so the entrypoint migrates it.",
                    "ALEMBIC_REVISION_MISMATCH",
                )

            # Before anything moves, so a failure leaves everything as it was.
            # A rollback brings back the sessions of the database set aside.
            self._end_sessions_in(incoming, "database_restored")

            user_ids = sorted(set(self._user_ids_of(live)) | set(self._user_ids_of(incoming)))
            now = _utcnow().isoformat()
            if direction == "promote":
                live_marker = dict(incoming_marker, state="promoted", promoted_at=now)
                parked_marker = {
                    "restore_id": restore_id,
                    "state": "parked",
                    "parked_at": now,
                    "previous_marker": current_marker or None,
                }
            else:
                live_marker = incoming_marker.get("previous_marker") or None
                parked_marker = dict(current_marker, state="restored", rolled_back_at=now)

            set_binance_flag = self._set_maintenance(
                {"action": direction, "restore_id": restore_id, "started_at": now}
            )
            journal = self.backup_dir / SWITCH_JOURNAL_NAME
            journal.write_text(json.dumps({
                "action": direction,
                "restore_id": restore_id,
                "started_at": now,
                "set_binance_flag": bool(set_binance_flag),
            }), encoding="utf-8")
            switched = False
            try:
                self._swap_databases(live, incoming, park_as, live_marker, parked_marker)
                switched = True
            finally:
                # Whichever database carries the live name now needs its job
                # scheduler back: the one it had was terminated with every
                # other session.
                self._background_workers(live, "restart")
                self._set_maintenance(None)
                if set_binance_flag:
                    self._clear_binance_maintenance()
                journal.unlink(missing_ok=True)
                if not switched:
                    # The rename was rolled back, but connections were cut.
                    try:
                        from database.connection import engine
                        engine.dispose()
                    except Exception:
                        pass

            # The copy that is no longer live must not run retention or
            # compression jobs of its own.
            self._background_workers(park_as, "stop")
            outcome = self._after_switch(user_ids)
            # Once more: a request that was mid-flight may have cached a
            # result computed from the previous database after the first flush.
            self._flush_caches()

        result = {
            "success": True,
            "action": direction,
            "restore_id": restore_id,
            "live_database": live,
            "previous_database_kept_as": park_as,
            "alembic_revision": incoming_revision,
            "revision_matches_application": live_revision == incoming_revision,
        }
        result.update(outcome)
        if direction == "promote":
            result["next_steps"] = [
                f"'{live}' is now the restored database. The previous one is kept, unchanged, as '{park_as}'.",
                "Everyone was signed out; sign in again.",
                f"To undo: POST /api/backup/restore/{restore_id}/rollback with {{\"confirm\": \"{live}\"}}.",
                f"When satisfied, free the space: DELETE /api/backup/restore/{restore_id}?target=previous.",
            ]
        else:
            result["next_steps"] = [
                f"'{live}' is the database from before the promote again. The restored one is kept as '{park_as}'.",
                "Everyone was signed out; sign in again.",
            ]
        if live_revision != incoming_revision:
            result["next_steps"].insert(
                1, "The schema revision differs from what the application expects: restart the stack now."
            )
        return result

    def promote_restore(
        self, restore_id: str, confirm: str, allow_revision_mismatch: bool = False
    ) -> Dict[str, Any]:
        """Make `<db>_restored_<id>` the live database; keep the old one as `<db>_before_restore_<id>`.

        Data written to the live database after the backup was taken is not in
        the restored one. It is not lost either: it stays in the kept copy.
        """
        return self._switch(restore_id, confirm, "promote", allow_revision_mismatch)

    def rollback_restore(
        self, restore_id: str, confirm: str, allow_revision_mismatch: bool = False
    ) -> Dict[str, Any]:
        """Undo promote_restore(id): the kept database becomes live again."""
        return self._switch(restore_id, confirm, "rollback", allow_revision_mismatch)

    # ------------------------------------------------------------------
    # Listing, deleting, retention
    # ------------------------------------------------------------------

    def _backup_files(self) -> List[Path]:
        files = list(self.backup_dir.glob(f"*{BACKUP_SUFFIX}")) + list(self.backup_dir.glob(f"*{LEGACY_SUFFIX}"))
        return [f for f in files if f.is_file() and _BACKUP_FILE_RE.fullmatch(f.name)]

    @staticmethod
    def _created_at(backup_file: Path, manifest: Optional[Dict[str, Any]]) -> datetime:
        raw = (manifest or {}).get("created_at")
        if isinstance(raw, str):
            try:
                parsed = datetime.fromisoformat(raw)
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
            except ValueError:
                pass
        return datetime.fromtimestamp(backup_file.stat().st_mtime, tz=timezone.utc)

    @staticmethod
    def _kind(backup_file: Path, manifest: Optional[Dict[str, Any]]) -> str:
        kind = (manifest or {}).get("kind")
        if kind in ("manual", "scheduled"):
            return kind
        return "scheduled" if backup_file.name.startswith(_SCHEDULED_PREFIXES) else "manual"

    def list_backups(self) -> List[Dict]:
        """List all available backups with metadata, newest first"""
        backups = []
        for backup_file in self._backup_files():
            manifest = self._load_manifest(backup_file)
            created_at = self._created_at(backup_file, manifest)
            stat = backup_file.stat()
            metadata = manifest if manifest is not None else {
                "backup_file": backup_file.name,
                "backup_size_bytes": stat.st_size,
                "created_at": created_at.isoformat(),
            }
            backups.append({
                "filename": backup_file.name,
                "size_mb": round(stat.st_size / (1024 * 1024), 2),
                "created_at": created_at.isoformat(),
                "kind": self._kind(backup_file, manifest),
                "has_manifest": self._is_restorable_manifest(manifest),
                "alembic_revision": (manifest or {}).get("alembic_revision"),
                "timescaledb_version": (manifest or {}).get("timescaledb_version"),
                "metadata": metadata,
            })
        backups.sort(key=lambda b: (b["created_at"], b["filename"]), reverse=True)
        return backups

    def delete_backup(self, backup_file: str) -> Dict[str, Any]:
        """Delete a specific backup file"""
        backup_path = self.resolve_backup_file(backup_file)
        metadata_file = self._manifest_path(backup_path)

        backup_path.unlink()

        if metadata_file.is_file():
            metadata_file.unlink()

        return {
            "success": True,
            "deleted": backup_path.name
        }

    def _newest_valid(self, backups: List[Dict]) -> Optional[str]:
        """File name of the newest backup whose checksum still matches its manifest."""
        for backup in backups:  # newest first
            if backup["has_manifest"] and self._is_valid(self.backup_dir / backup["filename"]):
                return backup["filename"]
        return None

    def _delete_all(self, doomed: List[Dict], protected: Optional[str]) -> Tuple[List[str], List[str]]:
        deleted: List[str] = []
        kept: List[str] = []
        for backup in doomed:
            if backup["filename"] == protected:
                kept.append(backup["filename"])
                continue
            try:
                self.delete_backup(backup["filename"])
                deleted.append(backup["filename"])
            except Exception as e:
                logger.warning("Could not delete backup %s: %s", backup["filename"], type(e).__name__)
        return deleted, kept

    def _remove_stale_partials(self) -> None:
        cutoff = time.time() - 24 * 3600
        for leftover in self.backup_dir.glob(f"*{PARTIAL_SUFFIX}"):
            try:
                if leftover.stat().st_mtime < cutoff:
                    leftover.unlink()
            except OSError:
                pass

    def auto_cleanup(self, keep_last_n: int = 30) -> Dict[str, Any]:
        """
        Clean up old manual backups, keeping only the most recent N.

        Scheduled backups have their own retention (prune_scheduled) and are
        not counted or deleted here. The newest valid backup of all is never
        deleted, whatever N is.

        Args:
            keep_last_n: Number of recent backups to keep (default: 30, minimum 1)

        Returns:
            Dictionary with cleanup information
        """
        if not isinstance(keep_last_n, int) or isinstance(keep_last_n, bool) or keep_last_n < 1:
            raise ValueError("keep_last_n must be at least 1")

        self._remove_stale_partials()
        backups = self.list_backups()
        manual = [b for b in backups if b["kind"] != "scheduled"]

        if len(manual) <= keep_last_n:
            return {
                "success": True,
                "deleted_count": 0,
                "remaining_count": len(manual),
                "message": f"No cleanup needed. Current backups: {len(manual)}"
            }

        deleted, protected = self._delete_all(manual[keep_last_n:], self._newest_valid(backups))

        return {
            "success": True,
            "deleted_count": len(deleted),
            "remaining_count": len(manual) - len(deleted),
            "protected": protected,
            "message": f"Cleaned up {len(deleted)} old backups"
        }

    def prune_scheduled(self, keep_daily: Optional[int] = None, keep_weekly: Optional[int] = None) -> Dict[str, Any]:
        """Retention for scheduled backups: N daily and M weekly.

        Kept: the newest backup of each of the last `keep_daily` UTC days that
        have one, and the newest backup of each of the last `keep_weekly` ISO
        weeks that have one. The newest valid backup of all (manual ones
        included) is never deleted, even if the rules above would drop it.
        """
        keep_daily = KEEP_DAILY if keep_daily is None else keep_daily
        keep_weekly = KEEP_WEEKLY if keep_weekly is None else keep_weekly
        for name, value, minimum in (("keep_daily", keep_daily, 1), ("keep_weekly", keep_weekly, 0)):
            if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
                raise ValueError(f"{name} must be at least {minimum}")

        self._remove_stale_partials()
        backups = self.list_backups()  # newest first
        scheduled = [b for b in backups if b["kind"] == "scheduled"]

        keep: Dict[str, str] = {}
        days: List[str] = []
        weeks: List[str] = []
        for backup in scheduled:
            created = datetime.fromisoformat(backup["created_at"]).astimezone(timezone.utc)
            day = created.strftime("%Y-%m-%d")
            iso = created.isocalendar()
            week = f"{iso[0]}-W{iso[1]:02d}"
            if day not in days:
                days.append(day)
                if len(days) <= keep_daily:
                    keep[backup["filename"]] = "daily"
            if week not in weeks:
                weeks.append(week)
                if len(weeks) <= keep_weekly:
                    keep.setdefault(backup["filename"], "weekly")

        doomed = [b for b in scheduled if b["filename"] not in keep]
        deleted, protected = self._delete_all(doomed, self._newest_valid(backups))
        return {
            "success": True,
            "keep_daily": keep_daily,
            "keep_weekly": keep_weekly,
            "kept": sorted(list(keep) + protected),
            "deleted": deleted,
            "deleted_count": len(deleted),
        }

    def run_scheduled_backup(
        self,
        keep_daily: Optional[int] = None,
        keep_weekly: Optional[int] = None,
        min_interval_hours: Optional[float] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """The scheduler's entry point: one backup, then retention.

        Safe to call often and from several processes: it does nothing while the
        newest scheduled backup is younger than `min_interval_hours`
        (BACKUP_INTERVAL_HOURS, 24 by default) unless `force` is set, and only
        one run happens at a time (the others return `skipped`). Retention only
        runs after a backup succeeded and was verified against its manifest.

        Returns a dict with `skipped` (bool) and, when not skipped, `backup`
        (as create_backup) and `retention` (as prune_scheduled). Raises
        BackupError if the backup itself fails.
        """
        interval = SCHEDULED_INTERVAL_HOURS if min_interval_hours is None else min_interval_hours
        try:
            with self._lock(_LOCK_SCHEDULED, "A scheduled backup"):
                if not force and interval > 0:
                    newest = next((b for b in self.list_backups() if b["kind"] == "scheduled"), None)
                    if newest is not None:
                        age = _utcnow() - datetime.fromisoformat(newest["created_at"])
                        if age < timedelta(hours=interval):
                            return {
                                "success": True,
                                "skipped": True,
                                "reason": "the newest scheduled backup is recent enough",
                                "newest": newest["filename"],
                                "age_hours": round(age.total_seconds() / 3600, 2),
                            }

                backup = self.create_backup(SCHEDULED_NAME, kind="scheduled")
                check = self.verify_backup(backup["backup_file"])
                if not check["valid"]:
                    # Nothing is pruned on the strength of a backup that cannot be read back.
                    raise BackupError("The scheduled backup failed verification")
                retention = self.prune_scheduled(keep_daily, keep_weekly)
                return {"success": True, "skipped": False, "backup": backup, "retention": retention}
        except BackupBusy:
            return {"success": True, "skipped": True, "reason": "another scheduled backup is running"}

    def get_database_info(self) -> Dict[str, Any]:
        """Get information about the current database"""
        conn = self._connection()
        info: Dict[str, Any] = {
            "database_type": "postgresql",
            "database_url": f"{conn['host']}:{conn['port']}/{conn['database']}",
            "exists": True,
            "backup_directory": str(self.backup_dir),
            "retention": {
                "scheduled_keep_daily": KEEP_DAILY,
                "scheduled_keep_weekly": KEEP_WEEKLY,
                "scheduled_interval_hours": SCHEDULED_INTERVAL_HOURS,
            },
        }
        try:
            with self._connect() as connection:
                info["size_mb"] = round(int(connection.execute(
                    text("SELECT pg_database_size(current_database())")
                ).scalar()) / (1024 * 1024), 2)
                info["timescaledb_version"] = connection.execute(
                    text("SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
                ).scalar()
                if connection.execute(text("SELECT to_regclass('alembic_version') IS NOT NULL")).scalar():
                    info["alembic_revision"] = sorted(
                        connection.execute(text("SELECT version_num FROM alembic_version")).scalars()
                    )
            info.update(self.live_restore_state())
        except BackupError:
            raise
        except Exception as e:
            info["exists"] = False
            info["error"] = type(e).__name__
        return info


# Singleton instance
backup_service = BackupService()


def run_scheduled_backup(
    keep_daily: Optional[int] = None,
    keep_weekly: Optional[int] = None,
    min_interval_hours: Optional[float] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Module-level hook for a scheduler: see BackupService.run_scheduled_backup."""
    return backup_service.run_scheduled_backup(keep_daily, keep_weekly, min_interval_hours, force)


# ----------------------------------------------------------------------
# Command line: `PYTHONPATH=app python -m services.backup_service <command>`
# (inside the container: `docker compose exec -e PYTHONPATH=/app/app backend
# python -m services.backup_service scheduled`). For cron, and for the day the
# API is not there to ask.
# ----------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m services.backup_service",
        description="VaultX database backups, restores and switch-over",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    scheduled = commands.add_parser("scheduled", help="create a scheduled backup and apply retention")
    scheduled.add_argument("--keep-daily", type=int, default=None)
    scheduled.add_argument("--keep-weekly", type=int, default=None)
    scheduled.add_argument("--force", action="store_true", help="back up even if the last one is recent")

    create = commands.add_parser("create", help="create a manual backup")
    create.add_argument("name", nargs="?", default=None)

    commands.add_parser("list", help="list backups")

    verify = commands.add_parser("verify", help="check a backup against its manifest")
    verify.add_argument("backup_file")

    restore = commands.add_parser("restore", help="restore a backup into a new database and validate it")
    restore.add_argument("backup_file")
    restore.add_argument("--allow-unverified", action="store_true")
    restore.add_argument("--allow-version-mismatch", action="store_true")
    restore.add_argument("--allow-unknown-revision", action="store_true")
    restore.add_argument("--keep-failed", action="store_true")

    commands.add_parser("restores", help="list restored and kept databases")

    for name, description in (
        ("promote", "make a restored database the live one"),
        ("rollback", "switch back to the database from before a promote"),
    ):
        switch = commands.add_parser(name, help=description)
        switch.add_argument("restore_id")
        switch.add_argument("--confirm", required=True, help="name of the live database")
        switch.add_argument("--allow-revision-mismatch", action="store_true")

    drop = commands.add_parser("drop", help="drop a restored or kept database")
    drop.add_argument("restore_id")
    drop.add_argument("--target", choices=("restored", "previous"), default="restored")

    args = parser.parse_args(argv)
    try:
        if args.command == "scheduled":
            result: Any = backup_service.run_scheduled_backup(args.keep_daily, args.keep_weekly, force=args.force)
        elif args.command == "create":
            result = backup_service.create_backup(args.name)
        elif args.command == "list":
            result = backup_service.list_backups()
        elif args.command == "verify":
            result = backup_service.verify_backup(args.backup_file)
        elif args.command == "restore":
            result = backup_service.restore_backup(
                args.backup_file,
                allow_unverified=args.allow_unverified,
                allow_version_mismatch=args.allow_version_mismatch,
                allow_unknown_revision=args.allow_unknown_revision,
                keep_failed=args.keep_failed,
            )
        elif args.command == "restores":
            result = backup_service.list_restores()
        elif args.command == "promote":
            result = backup_service.promote_restore(args.restore_id, args.confirm, args.allow_revision_mismatch)
        elif args.command == "rollback":
            result = backup_service.rollback_restore(args.restore_id, args.confirm, args.allow_revision_mismatch)
        else:
            result = backup_service.drop_restore(args.restore_id, args.target)
    except (BackupError, InvalidBackupName, FileNotFoundError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2, default=str))
    if isinstance(result, dict) and result.get("valid") is False:
        return 1
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    sys.exit(main())
