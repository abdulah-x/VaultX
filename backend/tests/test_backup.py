"""Database backups (services/backup_service.py, api/backup.py): create, list,
verify, delete, retention, the scheduler's hook, and restoring into a separate
database that is only swapped in by an explicit promote.

Safety. The suite runs on a PostgreSQL server that also holds databases which
are not its own, and promoting a restore renames databases. Therefore:

* The service derives every name it creates, renames or drops from the one
  database it is configured for (`<db>_restored_<id>`, `<db>_before_restore_<id>`),
  and here that is the test database. The `sandbox` fixture below checks it and,
  on top of that, refuses before it reaches the server any CREATE / ALTER /
  DROP / COMMENT ON DATABASE, any connection termination and any pg_dump or
  pg_restore that names a database other than the test database or one of
  those two kinds of sibling.
* Backup files go to a per-test temporary directory, never the mounted volume.
* Every test ends with no sibling database left (also when it fails) and with
  every other database on the server under the name and oid it had before.

The tests that run a full pg_restore are marked `slow`.
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.pool import NullPool

from database.connection import engine, health_engine
from database.models import AuditLog
from services import backup_service as backup_module
from services.backup_service import BackupBusy, BackupError, BackupService, InvalidBackupName, backup_service
from services.scheduler import config as scheduler_config
from services.scheduler.auto_sync import AutoSyncScheduler

from tests.conftest import TEST_DATABASE_NAME, TEST_DATABASE_URL
from tests.support import assert_error, bearer, days_ago, exchange_trade, holding, login, price_point, sign_in

LIVE = TEST_DATABASE_NAME
MAINTENANCE = "postgres"
# The only other databases a test may create, rename or drop.
SIBLING = re.compile(rf"{re.escape(LIVE)}_(?:restored|before_restore)_\d{{8}}_\d{{6}}")
_SERVER = make_url(TEST_DATABASE_URL)

A_RESTORE_ID = "20260101_000000"


# ── The guard ───────────────────────────────────────────────────────────────

class ForeignDatabase(AssertionError):
    """Something tried to act on a database that does not belong to this test run."""


_violations = []


def is_ours(name) -> bool:
    return isinstance(name, str) and (name == LIVE or SIBLING.fullmatch(name) is not None)


def must_be_ours(name) -> str:
    if not is_ours(name):
        _violations.append(f"database {name!r}")
        raise ForeignDatabase(
            f"refusing to touch database {name!r}: only {LIVE!r} and its _restored_/_before_restore_ siblings"
        )
    return name


_DATABASE_DDL = re.compile(r"\b(?:CREATE|ALTER|DROP)\s+DATABASE\b|\bCOMMENT\s+ON\s+DATABASE\b", re.IGNORECASE)
_DATABASE_DDL_FORMS = [
    re.compile(r'\s*CREATE DATABASE "([^"]+)" TEMPLATE template0 '),
    re.compile(r'\s*DROP DATABASE IF EXISTS "([^"]+)" WITH \(FORCE\)\s*\Z'),
    re.compile(r'\s*ALTER DATABASE "([^"]+)" RENAME TO "([^"]+)"\s*\Z'),
    re.compile(r'\s*COMMENT ON DATABASE "([^"]+)" IS '),
]


def _refuse_foreign_databases(conn, cursor, statement, parameters, context, executemany):
    """Runs before every statement of every engine while a backup test runs."""
    if _DATABASE_DDL.search(statement):
        names = next((form.match(statement).groups() for form in _DATABASE_DDL_FORMS if form.match(statement)), None)
        if names is None:
            _violations.append(f"statement {statement[:80]!r}")
            raise ForeignDatabase(f"a database statement of a form these tests do not know: {statement[:80]!r}")
        for name in names:
            must_be_ours(name)
    if "pg_terminate_backend" in statement:
        names = parameters.get("names") if isinstance(parameters, dict) else None
        for name in names or [None]:
            must_be_ours(name)


def server(sql: str, database: str = MAINTENANCE, **parameters) -> list:
    """Rows of one statement, run on a connection of its own (autocommit)."""
    if database != MAINTENANCE:
        must_be_ours(database)
    own = create_engine(_SERVER.set(database=database), poolclass=NullPool, isolation_level="AUTOCOMMIT")
    try:
        with own.connect() as connection:
            result = connection.execute(text(sql), parameters)
            return [tuple(row) for row in result] if result.returns_rows else []
    finally:
        own.dispose()


def databases() -> dict:
    """oid -> name of every database on the server."""
    return dict(server("SELECT oid, datname FROM pg_database"))


def siblings() -> list:
    """The restored and kept databases that belong to the test database."""
    return sorted(name for name in databases().values() if SIBLING.fullmatch(name))


def oid_of(name: str):
    return next((oid for oid, known in databases().items() if known == name), None)


def marker_of(name: str) -> dict:
    """What the service wrote on a database (its COMMENT), as a dict."""
    comment = server(
        "SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = :name", name=must_be_ours(name)
    )
    if not comment or not comment[0][0] or not comment[0][0].startswith("vaultx-restore:"):
        return {}
    return json.loads(comment[0][0][len("vaultx-restore:"):])


def put_back() -> tuple:
    """Make the original test database the live one again and drop every
    sibling. Returns the siblings that were there, and oid -> name of every
    database on the server afterwards."""
    known = databases()
    left = sorted(name for name in known.values() if SIBLING.fullmatch(name))
    if not left:
        return [], known
    promoted = marker_of(LIVE)
    if promoted.get("state") == "promoted" and f"{LIVE}_before_restore_{promoted.get('restore_id')}" in left:
        try:
            backup_service.rollback_restore(promoted["restore_id"], LIVE, allow_revision_mismatch=True)
        except Exception as e:  # the leftovers are dropped all the same
            logging.getLogger(__name__).error("could not switch the test database back: %r", e)
    for name in siblings():
        assert SIBLING.fullmatch(name) and name != LIVE
        server(f'DROP DATABASE IF EXISTS "{must_be_ours(name)}" WITH (FORCE)')
    if marker_of(LIVE):
        server(f'COMMENT ON DATABASE "{must_be_ours(LIVE)}" IS NULL')
    engine.dispose()
    health_engine.dispose()
    return left, databases()


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch, _isolation):
    """Everything a backup test may touch: a backup directory of its own, the
    test database and its siblings. Yields the backup directory."""
    assert backup_service._connection()["database"] == LIVE and "test" in LIVE
    assert backup_module.MAINTENANCE_DATABASE == MAINTENANCE != LIVE

    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    monkeypatch.setattr(backup_service, "backup_dir", backup_dir)
    monkeypatch.setattr(backup_service, "_validity_cache", {})
    # Nothing is done here about the service's advisory locks: they are keyed
    # by the configured database's name, so this run's are its own and cannot
    # collide with another run, or with a development stack taking a backup,
    # on the same server (test_the_locks_belong_to_the_configured_database...).

    run_pg_tool = backup_service._run_pg_tool

    def guarded_pg_tool(cmd, password, action):
        must_be_ours(cmd[cmd.index("-d") + 1])
        target = Path(cmd[cmd.index("-f") + 1] if cmd[0] == "pg_dump" else cmd[-1])
        if cmd[0] not in ("pg_dump", "pg_restore") or target.parent != backup_dir:
            _violations.append(f"{cmd[0]} on {target}")
            raise ForeignDatabase(f"{cmd[0]} outside the test's backup directory: {target}")
        return run_pg_tool(cmd, password, action)

    monkeypatch.setattr(backup_service, "_run_pg_tool", guarded_pg_tool)
    del _violations[:]
    event.listen(Engine, "before_cursor_execute", _refuse_foreign_databases)
    try:
        _, before = put_back()  # drops what an earlier run that was killed may have left
        yield backup_dir
        left, after = put_back()
    finally:
        event.remove(Engine, "before_cursor_execute", _refuse_foreign_databases)

    violations = list(_violations)
    del _violations[:]
    assert not violations, f"the test tried to act outside its own databases: {violations}"
    renamed = {name: after[oid] for oid, name in before.items() if oid in after and after[oid] != name}
    assert not renamed, f"databases were renamed and not put back: {renamed}"
    assert not left, f"the test left databases behind (dropped now): {left}"
    assert not any(SIBLING.fullmatch(name) for name in after.values())


def test_the_guard_refuses_a_database_that_is_not_this_runs_own():
    foreign = "some_other_database"
    for statement in (
        f'DROP DATABASE IF EXISTS "{foreign}" WITH (FORCE)',
        f'ALTER DATABASE "{foreign}" RENAME TO "{LIVE}_restored_{A_RESTORE_ID}"',
        f'ALTER DATABASE "{LIVE}" RENAME TO "{foreign}"',
        f'CREATE DATABASE "{foreign}" TEMPLATE template0 ENCODING \'UTF8\'',
        f'COMMENT ON DATABASE "{foreign}" IS NULL',
        f'DROP DATABASE "{LIVE}_restored_{A_RESTORE_ID}"',  # not one of the forms the service uses
        f'drop database {LIVE}',
    ):
        with pytest.raises(ForeignDatabase):
            server(statement)
    with pytest.raises(ForeignDatabase):
        server("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = ANY(:names)",
               names=[LIVE, foreign])
    with pytest.raises(ForeignDatabase):
        server("SELECT 1", database=foreign)
    with pytest.raises(ForeignDatabase):
        backup_service._run_pg_tool(["pg_dump", "-d", foreign, "-f", "/tmp/x.dump"], "", "Backup")
    with pytest.raises(ForeignDatabase):
        backup_service._run_pg_tool(["pg_dump", "-d", LIVE, "-f", "/app/backups/x.dump"], "", "Backup")
    # Sibling names of another run (the default `vaultx_test` is a prefix of many) are not ours either.
    for name in (f"{LIVE}_b", f"{LIVE}_scratch_0123456789", f"{LIVE}_restored_x", f"x{LIVE}", foreign, None, ""):
        assert not is_ours(name)
    assert is_ours(LIVE) and is_ours(f"{LIVE}_restored_{A_RESTORE_ID}") and is_ours(f"{LIVE}_before_restore_{A_RESTORE_ID}")

    assert len(_violations) == 11
    del _violations[:]  # they were the point of this test


def test_the_service_can_only_name_the_configured_database_and_its_siblings():
    # Every name the service acts on is built from the configured database ...
    assert backup_service._connection()["database"] == LIVE
    # ... the only databases it agrees to drop are that database's siblings ...
    for name in (LIVE, MAINTENANCE, "some_other_database", f"{LIVE}_b", f"{LIVE}x_restored_{A_RESTORE_ID}", ""):
        with pytest.raises(BackupError, match="Refusing to drop a database this service did not create"):
            backup_service._drop_database(name)
    # ... a restore id cannot smuggle in another name ...
    for restore_id in ("", "x", "20260101", "20260101_0000000", f"{A_RESTORE_ID}; --", f'{A_RESTORE_ID}"',
                       f"{A_RESTORE_ID}\n", f"../{A_RESTORE_ID}", None, 20260101000000):
        with pytest.raises(InvalidBackupName):
            backup_service.validate_restore_id(restore_id)
        with pytest.raises(InvalidBackupName):
            backup_service.drop_restore(restore_id)
        with pytest.raises(InvalidBackupName):
            backup_service.promote_restore(restore_id, LIVE)
    # ... and a switch has to be confirmed with the live database's own name.
    for confirm in ("", "yes", MAINTENANCE, LIVE.upper(), f"{LIVE} "):
        with pytest.raises(BackupError) as refused:
            backup_service.promote_restore(A_RESTORE_ID, confirm)
        assert refused.value.code == "CONFIRMATION_REQUIRED"
    assert siblings() == []


# ── Helpers ─────────────────────────────────────────────────────────────────

def locks_of(namespace: int) -> set:
    """(role, mode) of every advisory lock held under `namespace` in the
    maintenance database, as the server itself reports them."""
    return {tuple(row) for row in server(
        "SELECT objid::bigint, mode FROM pg_locks WHERE locktype = 'advisory' AND granted "
        "AND objsubid = 2 AND classid::bigint = :namespace "
        "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())",
        namespace=namespace,
    )}


def api(client, account, method, path, body=None, **kwargs):
    return client.request(method, f"/api/backup{path}", json=body, headers=account.headers, **kwargs)


def data_of(response) -> dict:
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    return body["data"]


def manifest_file(backup_file: Path) -> Path:
    return backup_file.with_name(f"{backup_file.stem}_metadata.json")


def at(day: int, hour: int = 2) -> datetime:
    """A moment in December 2026 (the 21st is a Monday)."""
    return datetime(2026, 12, day, hour, 0, 0, tzinfo=timezone.utc)


def lineage() -> dict:
    """What a manifest of this installation says about where a dump came from."""
    return {
        "alembic_revision": [row[0] for row in server("SELECT version_num FROM alembic_version", database=LIVE)],
        "timescaledb_version": server(
            "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'", database=LIVE)[0][0],
        "server_version": server("SHOW server_version")[0][0],
    }


def fake_backup(backup_dir: Path, name: str, created: datetime, kind: str = "manual",
                content: bytes = None, **manifest) -> Path:
    """A backup file with a manifest that matches it, without running pg_dump."""
    content = content if content is not None else f"not really a dump: {name}".encode()
    path = backup_dir / name
    path.write_bytes(content)
    values = {
        "manifest_version": 2, "kind": kind, "backup_file": name, "database": LIVE,
        "backup_size_bytes": len(content), "sha256": hashlib.sha256(content).hexdigest(),
        "created_at": created.isoformat(), "tables": {},
    }
    values.update(manifest)
    manifest_file(path).write_text(json.dumps(values), encoding="utf-8")
    return path


def names_in(backup_dir: Path) -> list:
    return sorted(path.name for path in backup_dir.iterdir())


def dumps_in(backup_dir: Path) -> list:
    return sorted(path.name for path in backup_dir.iterdir() if path.suffix in (".dump", ".sql"))


def audit(db, action: str) -> list:
    db.expire_all()
    rows = db.query(AuditLog).filter(AuditLog.action_type == action).order_by(AuditLog.id).all()
    return [(row.user_id, row.success, row.error_message) for row in rows]


def seed(db, make_user) -> tuple:
    """Two users with three trades, a holding and four stored prices."""
    alice, bob = make_user(username="alice"), make_user(username="bob")
    exchange_trade(db, alice, "BTCUSDT", "BTC", "USDT", "BUY", "0.5", "50000", days_ago(3))
    exchange_trade(db, alice, "BTCUSDT", "BTC", "USDT", "SELL", "0.2", "52000", days_ago(2))
    exchange_trade(db, bob, "ETHUSDT", "ETH", "USDT", "BUY", "2", "3000", days_ago(1))
    holding(db, alice, "BTC", "0.3", "50000")
    for day, price in ((3, "50000"), (2, "52000"), (1, "51000")):
        price_point(db, "BTC", price, days_ago(day))
    price_point(db, "ETH", "3000", days_ago(1))
    return alice, bob


def usernames(database: str) -> list:
    return [row[0] for row in server("SELECT username FROM users ORDER BY username", database=database)]


def count(database: str, table: str) -> int:
    return server(f"SELECT count(*) FROM {table}", database=database)[0][0]


def create(client, admin, name="nightly") -> dict:
    return data_of(api(client, admin, "POST", "/create", {"backup_name": name}))


def restore(client, admin, backup_file: str, **flags) -> dict:
    return data_of(api(client, admin, "POST", "/restore", {"backup_file": backup_file, **flags}))


# ── Who may use the routes ──────────────────────────────────────────────────

def backup_routes(backup_file: str) -> list:
    return [
        ("POST", "/create", {"backup_name": "mine"}),
        ("GET", "/list", None),
        ("POST", f"/verify/{backup_file}", None),
        ("POST", "/restore", {"backup_file": backup_file}),
        ("GET", "/restores", None),
        ("POST", f"/restore/{A_RESTORE_ID}/promote", {"confirm": LIVE}),
        ("POST", f"/restore/{A_RESTORE_ID}/rollback", {"confirm": LIVE}),
        ("DELETE", f"/restore/{A_RESTORE_ID}", None),
        ("DELETE", f"/delete/{backup_file}", None),
        ("POST", "/cleanup", {"keep_last_n": 1}),
        ("GET", "/info", None),
        ("POST", "/auto-backup", {"force": True}),
    ]


@pytest.mark.parametrize("caller", ["an ordinary account", "a guest", "nobody", "an administrator who is not on the list"])
def test_every_backup_route_is_closed_to_everyone_but_an_administrator(
    client, db, sandbox, user, admin, demo_user, guest_headers, app_settings, caller
):
    here = lineage()
    for day in (1, 2, 3):  # intact backups: a cleanup, a delete or a restore would have something to work on
        fake_backup(sandbox, f"nightly_202612{day:02d}_020000.dump", at(day), **here)
    present = names_in(sandbox)
    headers = {"an ordinary account": user.headers, "a guest": guest_headers, "nobody": {},
               "an administrator who is not on the list": admin.headers}[caller]
    if caller == "an administrator who is not on the list":
        app_settings(admin_emails="someone-else@example.com")

    for method, path, body in backup_routes("nightly_20261203_020000.dump"):
        response = client.request(method, f"/api/backup{path}", json=body, headers=headers)

        if caller == "nobody":
            assert_error(response, 401, "AUTH_ERROR")
        elif caller == "a guest" and method != "GET":
            assert_error(response, 403, "GUEST_RESTRICTED")  # the guest middleware, before the route
        else:
            error = assert_error(response, 403, "AUTHORIZATION_ERROR")
            assert error["message"] == "Administrator privileges required"

    assert names_in(sandbox) == present and siblings() == []
    assert db.query(AuditLog).filter(AuditLog.entity_type == "backup").count() == 0


def test_the_same_routes_answer_the_administrator(client, sandbox, admin):
    listed = data_of(api(client, admin, "GET", "/list"))
    info = data_of(api(client, admin, "GET", "/info"))
    restores = data_of(api(client, admin, "GET", "/restores"))

    assert listed == {"backups": [], "count": 0}
    assert restores == {
        "live": {"live_database": LIVE, "promoted_restore_id": None, "promoted_from_backup": None, "promoted_at": None},
        "restores": [], "count": 0,
    }
    assert info["database_type"] == "postgresql" and info["exists"] is True
    assert info["database_url"] == f"{_SERVER.host}:{_SERVER.port or 5432}/{LIVE}"  # no user, no password
    assert info["backup_directory"] == str(sandbox)
    assert info["live_database"] == LIVE and info["promoted_restore_id"] is None
    assert info["alembic_revision"] == lineage()["alembic_revision"]
    assert info["timescaledb_version"] == lineage()["timescaledb_version"]
    assert info["retention"] == {
        "scheduled_keep_daily": backup_module.KEEP_DAILY, "scheduled_keep_weekly": backup_module.KEEP_WEEKLY,
        "scheduled_interval_hours": backup_module.SCHEDULED_INTERVAL_HOURS,
    }


# ── Create, list, verify, delete ────────────────────────────────────────────

def test_create_list_verify_delete(client, db, sandbox, admin, make_user):
    seed(db, make_user)

    created = data_of(api(client, admin, "POST", "/create", {"backup_name": "before-upgrade"}))

    name = created["backup_file"]
    assert re.fullmatch(r"before-upgrade_\d{8}_\d{6}\.dump", name)
    dump = sandbox / name
    assert names_in(sandbox) == sorted([name, manifest_file(dump).name])  # nothing half-written is left
    assert dump.read_bytes()[:5] == b"PGDMP"  # pg_dump's custom format
    assert created["sha256"] == hashlib.sha256(dump.read_bytes()).hexdigest()
    manifest = json.loads(manifest_file(dump).read_text(encoding="utf-8"))
    assert created["metadata"] == manifest
    assert manifest["manifest_version"] == 2 and manifest["kind"] == "manual"
    assert manifest["backup_file"] == name and manifest["database"] == LIVE
    assert manifest["backup_size_bytes"] == dump.stat().st_size and manifest["sha256"] == created["sha256"]
    assert manifest["consistent_snapshot"] is True
    assert manifest["alembic_revision"] == lineage()["alembic_revision"]
    assert manifest["timescaledb_version"] == lineage()["timescaledb_version"]
    # The row count of every table, as it was in the dump's snapshot.
    assert manifest["tables"]["users"] == 3            # admin, alice, bob
    assert manifest["tables"]["trades"] == 3
    assert manifest["tables"]["holdings"] == 1
    assert manifest["tables"]["assets"] == 3           # BTC, ETH, USDT
    assert manifest["tables"]["price_history"] == 4
    assert manifest["tables"]["alembic_version"] == 1
    assert set(manifest["tables"]) == {row[0] for row in server(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public'", database=LIVE)}
    (hypertable,) = [h for h in manifest["hypertables"] if h["name"] == "price_history"]
    assert hypertable["compression_enabled"] is True and hypertable["num_chunks"] >= 1
    assert {"policy_compression", "policy_retention"} <= {job["proc_name"] for job in manifest["jobs"]}
    assert len(manifest["schema_fingerprint"]) == 64
    assert _SERVER.password not in json.dumps(created)

    listed = data_of(api(client, admin, "GET", "/list"))
    assert listed["count"] == 1
    (entry,) = listed["backups"]
    assert entry["filename"] == name and entry["kind"] == "manual" and entry["has_manifest"] is True
    assert entry["alembic_revision"] == manifest["alembic_revision"]
    assert entry["created_at"] == manifest["created_at"]

    verified = api(client, admin, "POST", f"/verify/{name}")
    assert verified.json()["message"] == "Backup is intact"
    assert data_of(verified) == {
        "backup_file": name, "size_bytes": dump.stat().st_size, "has_manifest": True, "valid": True,
        "sha256": created["sha256"],
    }

    deleted = data_of(api(client, admin, "DELETE", f"/delete/{name}"))
    assert deleted == {"success": True, "deleted": name}
    assert names_in(sandbox) == []  # the manifest goes with it
    assert data_of(api(client, admin, "GET", "/list"))["count"] == 0
    assert_error(api(client, admin, "POST", f"/verify/{name}"), 404, "NOT_FOUND")
    assert_error(api(client, admin, "DELETE", f"/delete/{name}"), 404, "NOT_FOUND")

    assert audit(db, "backup_create") == [(admin.id, True, None)]
    assert audit(db, "backup_verify") == [(admin.id, True, None), (admin.id, False, "file_not_found")]
    assert audit(db, "backup_delete") == [(admin.id, True, None), (admin.id, False, "file_not_found")]
    assert siblings() == []  # a backup creates no database


def test_a_backup_is_named_by_its_label_and_the_utc_second_it_was_taken(client, sandbox, admin, monkeypatch):
    monkeypatch.setattr(backup_module, "_utcnow", lambda: at(24, 13))
    # Two in the same second would share a name: the second one is refused, not overwritten.
    taken = fake_backup(sandbox, "nightly_20261224_130000.dump", at(24, 13))
    half_written = sandbox / "backup_20261224_130000.dump.partial"
    half_written.write_bytes(b"another run is writing this one")

    assert_error(api(client, admin, "POST", "/create", {"backup_name": "nightly"}), 409, "BACKUP_EXISTS")
    assert_error(api(client, admin, "POST", "/create", {}), 409, "BACKUP_EXISTS")  # the default label is "backup"

    assert taken.read_bytes() == b"not really a dump: nightly_20261224_130000.dump"
    assert half_written.read_bytes() == b"another run is writing this one"


def test_a_backup_label_is_letters_digits_dash_and_underscore(client, sandbox, admin):
    for label in ("", "has space", "../escape", "a/b", "a\\b", "dot.dot", "x" * 65, "naïve", "tab\t", 7, ["x"]):
        assert_error(api(client, admin, "POST", "/create", {"backup_name": label}), 422, "VALIDATION_ERROR")
        with pytest.raises(InvalidBackupName):
            backup_service.create_backup(label)  # the service does not rely on the route for this

    assert names_in(sandbox) == []


def test_a_dump_that_fails_leaves_no_file_and_tells_the_client_nothing(client, db, sandbox, admin, monkeypatch):
    seen = {}

    def failing_pg_dump(cmd, env=None, **kwargs):
        seen.update(cmd=cmd, env=env)
        Path(cmd[cmd.index("-f") + 1]).write_bytes(b"PGDMP half a dump")
        raise subprocess.CalledProcessError(
            1, cmd, stderr='pg_dump: error: connection failed: FATAL: password authentication failed for user "dump_role"'
        )

    monkeypatch.setattr(backup_module.subprocess, "run", failing_pg_dump)

    response = api(client, admin, "POST", "/create", {"backup_name": "nightly"})

    assert assert_error(response, 500, "DATABASE_ERROR")["message"] == "Backup failed"
    assert "dump_role" not in response.text and "pg_dump" not in response.text
    assert names_in(sandbox) == []  # neither the partial file nor a manifest
    assert audit(db, "backup_create") == [(admin.id, False, "BackupError: Backup failed")]
    # The password travels in the environment, not on the command line (visible in `ps`).
    assert seen["cmd"][0] == "pg_dump" and seen["cmd"][seen["cmd"].index("-d") + 1] == LIVE
    assert _SERVER.password not in " ".join(seen["cmd"]) and seen["env"]["PGPASSWORD"] == _SERVER.password
    assert any(argument.startswith("--snapshot=") for argument in seen["cmd"])


def test_a_dump_that_hangs_is_given_up(client, sandbox, admin, monkeypatch):
    given = []

    def hanging_pg_dump(cmd, timeout=None, **kwargs):
        given.append(timeout)
        Path(cmd[cmd.index("-f") + 1]).write_bytes(b"PGDMP")
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(backup_module.subprocess, "run", hanging_pg_dump)

    assert_error(api(client, admin, "POST", "/create", {}), 500, "DATABASE_ERROR")

    assert given == [backup_module.PG_TOOL_TIMEOUT_SECONDS] and given[0] >= 10  # BACKUP_TOOL_TIMEOUT_SECONDS, 900 as shipped
    assert names_in(sandbox) == []


def test_verify_tells_an_intact_backup_from_a_damaged_one(client, sandbox, admin):
    intact = fake_backup(sandbox, "nightly_20261201_020000.dump", at(1), content=b"0123456789")
    truncated = fake_backup(sandbox, "nightly_20261202_020000.dump", at(2), content=b"0123456789")
    truncated.write_bytes(b"01234")
    altered = fake_backup(sandbox, "nightly_20261203_020000.dump", at(3), content=b"0123456789")
    altered.write_bytes(b"0123456780")  # the same size
    (sandbox / "nightly_20261204_020000.dump").write_bytes(b"0123456789")  # no manifest at all
    unreadable = fake_backup(sandbox, "nightly_20261205_020000.dump", at(5), content=b"0123456789")
    manifest_file(unreadable).write_text("{ this is not json", encoding="utf-8")
    legacy = sandbox / "daily_20250101_020000.sql"  # what a version before the manifest wrote
    legacy.write_bytes(b"0123456789")

    def verdict(path):
        response = api(client, admin, "POST", f"/verify/{path.name}")
        result = data_of(response)
        return result["valid"], result.get("reason"), response.json()["message"]

    assert verdict(intact) == (True, None, "Backup is intact")
    assert verdict(truncated) == (False, "size differs from the manifest",
                                  "Backup is NOT valid: size differs from the manifest")
    assert verdict(altered) == (False, "checksum differs from the manifest",
                                "Backup is NOT valid: checksum differs from the manifest")
    without_manifest = "no manifest with a checksum (a backup made by an older version)"
    for path in (sandbox / "nightly_20261204_020000.dump", unreadable, legacy):
        assert verdict(path) == (False, without_manifest, f"Backup is NOT valid: {without_manifest}")

    listed = {b["filename"]: (b["kind"], b["has_manifest"]) for b in data_of(api(client, admin, "GET", "/list"))["backups"]}
    assert listed == {
        "nightly_20261201_020000.dump": ("manual", True), "nightly_20261202_020000.dump": ("manual", True),
        "nightly_20261203_020000.dump": ("manual", True), "nightly_20261204_020000.dump": ("manual", False),
        "nightly_20261205_020000.dump": ("manual", False), "daily_20250101_020000.sql": ("scheduled", False),
    }


# ── A backup id is a file name in the backup directory and nothing else ─────

TRAVERSALS = [
    "../outside_20261201_020000.dump",
    "..\\outside_20261201_020000.dump",
    "..%2Foutside_20261201_020000.dump",
    "%2e%2e%2foutside_20261201_020000.dump",
    "....//outside_20261201_020000.dump",
    "/etc/passwd",
    "C:\\Windows\\win.ini",
    "..",
    ".",
    ".dump",
    "nightly_20261201_020000.dump/..",
    "nightly_20261201_020000.dump\x00.txt",
    "nightly_20261201_020000_metadata.json",   # a manifest is not a backup
    "nightly_20261201_020000.dump.partial",
    "nightly 20261201.dump",
    "nightly_20261201_020000.DUMP",
    "nightly_20261201_020000.dump ",
    "x" * 97 + ".dump",
    "link_20261201_020000.dump",               # a symlink that leads out of the directory
]


def test_a_backup_file_name_cannot_lead_out_of_the_backup_directory(client, db, sandbox, admin):
    inside = fake_backup(sandbox, "nightly_20261201_020000.dump", at(1), **lineage())
    outside = fake_backup(sandbox.parent, "outside_20261201_020000.dump", at(1), **lineage())
    (sandbox / "link_20261201_020000.dump").symlink_to(outside)
    kept = {path: path.read_bytes() for path in (inside, manifest_file(inside), outside, manifest_file(outside))}

    for name in TRAVERSALS:
        # The service itself, whatever a route lets through.
        for operation in (backup_service.verify_backup, backup_service.delete_backup, backup_service.restore_backup,
                          backup_service.resolve_backup_file):
            with pytest.raises(InvalidBackupName):
                operation(name)
        # In a JSON body nothing is decoded or normalised on the way in.
        assert_error(api(client, admin, "POST", "/restore", {"backup_file": name}), 422, "VALIDATION_ERROR")
        # In the URL the name may not even reach the route; it never succeeds.
        if "\x00" not in name:
            for method, prefix in (("POST", "/verify/"), ("DELETE", "/delete/")):
                assert api(client, admin, method, prefix + name).status_code in (404, 405, 422), (method, name)

    assert {path: path.read_bytes() for path in kept} == kept
    assert siblings() == []


def test_restore_needs_a_backup_file_name(client, admin):
    for name in (None, 7, ["nightly_20261201_020000.dump"], "", "x" * 129):
        assert_error(api(client, admin, "POST", "/restore", {"backup_file": name}), 422, "VALIDATION_ERROR")
    assert_error(api(client, admin, "POST", "/restore", {}), 422, "VALIDATION_ERROR")
    assert siblings() == []


def test_an_unknown_backup_is_not_found(client, db, sandbox, admin):
    fake_backup(sandbox, "nightly_20261201_020000.dump", at(1), **lineage())
    unknown = "nightly_20261202_020000.dump"

    assert_error(api(client, admin, "POST", f"/verify/{unknown}"), 404, "NOT_FOUND")
    assert_error(api(client, admin, "DELETE", f"/delete/{unknown}"), 404, "NOT_FOUND")
    error = assert_error(api(client, admin, "POST", "/restore", {"backup_file": unknown}), 404, "NOT_FOUND")

    assert error["message"] == "Backup file or restored database not found"
    assert names_in(sandbox) == ["nightly_20261201_020000.dump", "nightly_20261201_020000_metadata.json"]
    assert audit(db, "backup_restore") == [(admin.id, False, "file_not_found")]
    assert siblings() == []


def test_an_unknown_restore_id_is_not_found_and_a_malformed_one_is_refused(client, db, admin):
    switch = {"confirm": LIVE}

    assert_error(api(client, admin, "POST", f"/restore/{A_RESTORE_ID}/promote", switch), 404, "NOT_FOUND")
    assert_error(api(client, admin, "POST", f"/restore/{A_RESTORE_ID}/rollback", switch), 404, "NOT_FOUND")
    assert_error(api(client, admin, "DELETE", f"/restore/{A_RESTORE_ID}"), 404, "NOT_FOUND")
    assert_error(api(client, admin, "DELETE", f"/restore/{A_RESTORE_ID}?target=previous"), 404, "NOT_FOUND")

    for bad in ("x", "20260101", "20260101-000000", "20260101_0000000", f"{A_RESTORE_ID}%22", "latest"):
        assert_error(api(client, admin, "POST", f"/restore/{bad}/promote", switch), 422, "VALIDATION_ERROR")
        assert_error(api(client, admin, "POST", f"/restore/{bad}/rollback", switch), 422, "VALIDATION_ERROR")
        assert_error(api(client, admin, "DELETE", f"/restore/{bad}"), 422, "VALIDATION_ERROR")
    for target in ("live", "", "restored,previous", LIVE):
        assert_error(api(client, admin, "DELETE", f"/restore/{A_RESTORE_ID}?target={target}"), 422, "VALIDATION_ERROR")

    assert oid_of(LIVE) is not None and siblings() == []


def test_a_switch_must_be_confirmed_with_the_live_databases_name(client, db, admin):
    for action in ("promote", "rollback"):
        path = f"/restore/{A_RESTORE_ID}/{action}"
        for confirm in ("yes", "true", MAINTENANCE, LIVE.upper(), LIVE + "_"):
            error = assert_error(api(client, admin, "POST", path, {"confirm": confirm}), 409, "CONFIRMATION_REQUIRED")
            assert error["message"] == "confirm must be the name of the live database that will be replaced."
        for body in ({}, {"confirm": ""}, {"confirm": True}, {"confirm": "x" * 64}, None):
            assert_error(api(client, admin, "POST", path, body), 422, "VALIDATION_ERROR")

    refusals = audit(db, "backup_promote")
    assert (admin.id, False, "CONFIRMATION_REQUIRED: confirm must be the name of the live database that will be "
            "replaced.") in refusals


# ── What is refused before a restore creates anything ───────────────────────

def refused_restore(client, admin, name, **flags):
    response = api(client, admin, "POST", "/restore", {"backup_file": name, **flags})
    assert response.status_code == 409, response.text
    assert siblings() == []  # nothing was created
    return response.json()["error"]["code"]


def test_a_truncated_or_altered_dump_is_not_restored(client, db, sandbox, admin):
    truncated = fake_backup(sandbox, "nightly_20261202_020000.dump", at(2), content=b"PGDMP" + b"x" * 500, **lineage())
    truncated.write_bytes(truncated.read_bytes()[:250])
    altered = fake_backup(sandbox, "nightly_20261203_020000.dump", at(3), content=b"PGDMP" + b"x" * 500, **lineage())
    altered.write_bytes(b"PGDMP" + b"x" * 499 + b"y")
    swapped = fake_backup(sandbox, "nightly_20261204_020000.dump", at(4), content=b"PGDMP" + b"x" * 500, **lineage())
    swapped.write_bytes(b"")

    for path in (truncated, altered, swapped):
        assert refused_restore(client, admin, path.name) == "BACKUP_CHECKSUM_MISMATCH"
        # No flag talks the service into it.
        assert refused_restore(client, admin, path.name, allow_unverified=True, allow_version_mismatch=True,
                               allow_unknown_revision=True, keep_failed=True) == "BACKUP_CHECKSUM_MISMATCH"

    assert len(audit(db, "backup_restore")) == 6 and not any(success for _, success, _ in audit(db, "backup_restore"))
    assert audit(db, "backup_restore")[0][2].startswith("BACKUP_CHECKSUM_MISMATCH: The backup file's size differs")
    assert audit(db, "backup_restore")[2][2].startswith("BACKUP_CHECKSUM_MISMATCH: The backup file's checksum differs")


def test_a_backup_without_a_usable_manifest_is_not_restored_unless_asked(client, sandbox, admin):
    (sandbox / "nightly_20261201_020000.dump").write_bytes(b"PGDMP no manifest")
    (sandbox / "daily_20250101_020000.sql").write_bytes(b"PGDMP from an older version")
    garbled = fake_backup(sandbox, "nightly_20261202_020000.dump", at(2), **lineage())
    manifest_file(garbled).write_text("[1, 2, 3]", encoding="utf-8")
    old_format = fake_backup(sandbox, "nightly_20261203_020000.dump", at(3), manifest_version=1, **lineage())
    no_checksum = fake_backup(sandbox, "nightly_20261204_020000.dump", at(4), sha256="", **lineage())
    no_counts = fake_backup(sandbox, "nightly_20261205_020000.dump", at(5), tables=None, **lineage())

    for name in ("nightly_20261201_020000.dump", "daily_20250101_020000.sql", garbled.name, old_format.name,
                 no_checksum.name, no_counts.name):
        assert refused_restore(client, admin, name) == "BACKUP_UNVERIFIED"


def test_a_backup_from_another_lineage_is_not_restored(client, sandbox, admin):
    here = lineage()
    newer_app = fake_backup(sandbox, "nightly_20261201_020000.dump", at(1),
                            **{**here, "alembic_revision": ["ffffffffffff"]})
    no_revision = fake_backup(sandbox, "nightly_20261202_020000.dump", at(2), **{**here, "alembic_revision": []})
    other_timescale = fake_backup(sandbox, "nightly_20261203_020000.dump", at(3),
                                  **{**here, "timescaledb_version": "9.99.0"})

    assert refused_restore(client, admin, newer_app.name) == "ALEMBIC_REVISION_UNKNOWN"
    assert refused_restore(client, admin, no_revision.name) == "ALEMBIC_REVISION_UNKNOWN"
    assert refused_restore(client, admin, other_timescale.name) == "TIMESCALEDB_VERSION_UNAVAILABLE"
    # A version that is not installed cannot be restored into, whatever is allowed.
    assert refused_restore(client, admin, other_timescale.name, allow_version_mismatch=True,
                           allow_unknown_revision=True) == "TIMESCALEDB_VERSION_UNAVAILABLE"
    message = api(client, admin, "POST", "/restore", {"backup_file": newer_app.name}).json()["error"]["message"]
    assert "alembic revision ffffffffffff, which this code base does not know" in message
    assert "allow_unknown_revision" in message


def test_only_one_restore_or_switch_runs_at_a_time(client, db, sandbox, admin):
    backup = fake_backup(sandbox, "nightly_20261201_020000.dump", at(1), **lineage())

    with backup_service._lock(backup_module._LOCK_RESTORE, "Another restore or switch-over"):  # one is running
        restore_refused = api(client, admin, "POST", "/restore", {"backup_file": backup.name})
        promote_refused = api(client, admin, "POST", f"/restore/{A_RESTORE_ID}/promote", {"confirm": LIVE})
        drop_refused = api(client, admin, "DELETE", f"/restore/{A_RESTORE_ID}")

        for response in (restore_refused, promote_refused, drop_refused):
            error = assert_error(response, 409, "BACKUP_BUSY")
            assert error["message"] == (
                "Another restore or switch-over is already in progress. Try again when it has finished."
            )
        assert siblings() == []
        # Backups are not held up by a restore.
        assert data_of(api(client, admin, "GET", "/list"))["count"] == 1

    # Released with the block: the next one gets as far as looking for the database.
    assert_error(api(client, admin, "DELETE", f"/restore/{A_RESTORE_ID}"), 404, "NOT_FOUND")
    assert audit(db, "backup_restore") == [(admin.id, False, "busy")]


def test_no_backup_is_started_while_the_database_is_being_switched(client, sandbox, admin):
    with backup_service._lock(backup_module._LOCK_SWAP, "A backup"):  # what promote and rollback hold
        error = assert_error(api(client, admin, "POST", "/create", {}), 409, "BACKUP_BUSY")

        assert error["message"] == "A database switch-over is already in progress. Try again when it has finished."
        assert names_in(sandbox) == []


def test_the_locks_belong_to_the_configured_database_not_to_the_whole_server(sandbox):
    roles = (backup_module._LOCK_RESTORE, backup_module._LOCK_SWAP, backup_module._LOCK_SCHEDULED)
    assert roles == (1, 2, 3)
    elsewhere = f"{LIVE}_elsewhere"  # only ever a name here: nothing creates or connects to it
    same = BackupService()                                    # another process of this installation
    other = BackupService(_SERVER.set(database=elsewhere))    # another installation on the same server
    twin = BackupService(_SERVER.set(database=elsewhere))     # and another process of that one
    assert same._connection()["database"] == LIVE
    assert other._connection()["database"] == twin._connection()["database"] == elsewhere
    ours, theirs = backup_module._lock_namespace(LIVE), backup_module._lock_namespace(elsewhere)
    assert ours != theirs

    for role in roles:
        with backup_service._lock(role, "It"):
            assert locks_of(ours) == {(role, "ExclusiveLock")} and locks_of(theirs) == set()
            # The same database name: excluded, from whichever process.
            with pytest.raises(BackupBusy, match="It is already in progress"):
                with same._lock(role, "It"):
                    pytest.fail("two holders of one database's lock")
            # Another database name: not held up, and it excludes its own kind in turn.
            with other._lock(role, "It"):
                assert locks_of(theirs) == {(role, "ExclusiveLock")}
                with pytest.raises(BackupBusy):
                    with twin._lock(role, "It"):
                        pytest.fail("two holders of one database's lock")
            assert locks_of(ours) == {(role, "ExclusiveLock")} and locks_of(theirs) == set()
        assert locks_of(ours) == set()  # released with the block

    # The shared form (a running pg_dump) follows the same rule.
    swap = backup_module._LOCK_SWAP
    with backup_service._lock(swap, "A dump", shared=True):
        assert locks_of(ours) == {(swap, "ShareLock")}
        with same._lock(swap, "A dump", shared=True):  # two dumps of one database may run together
            pass
        with pytest.raises(BackupBusy):  # a switch-over of that database may not
            with same._lock(swap, "A switch-over"):
                pytest.fail("a switch-over started during a dump")
        with other._lock(swap, "A switch-over"):  # a switch-over of another database may
            assert locks_of(theirs) == {(swap, "ExclusiveLock")}
    assert locks_of(ours) == set() and locks_of(theirs) == set()
    assert siblings() == [] and elsewhere not in databases().values()


def test_the_lock_key_is_a_stable_31_bit_number_made_from_the_database_name():
    namespace = backup_module._lock_namespace
    # Pinned: a process running other code must still compute the same key, or
    # the two would stop excluding each other.
    assert namespace("crypto_portfolio") == 1414086314  # its CRC-32 has the top bit set: masked off
    assert namespace("vaultx_test") == 1379525827
    names = [LIVE, f"{LIVE}_b", f"{LIVE}_restored_{A_RESTORE_ID}", f"{LIVE}_before_restore_{A_RESTORE_ID}",
             "crypto_portfolio", "postgres", "", "ünïcode", "x" * 63]
    keys = [namespace(name) for name in names]
    assert all(isinstance(key, int) and 0 <= key < 2 ** 31 for key in keys)  # fits a non-negative int4
    assert len(set(keys)) == len(names)
    assert keys == [namespace(name) for name in names]
    # The service's own instance takes its name from the configuration, not from the server.
    assert backup_service._database_url is None and backup_service._connection()["database"] == LIVE


@pytest.mark.slow
def test_a_dump_that_cannot_be_read_back_leaves_no_database_behind(client, db, sandbox, admin):
    # Its manifest matches the file, so the checksum cannot catch it: pg_restore does.
    broken = fake_backup(sandbox, "nightly_20261201_020000.dump", at(1),
                         content=b"PGDMP" + os.urandom(2048), **lineage())

    response = api(client, admin, "POST", "/restore", {"backup_file": broken.name})

    assert assert_error(response, 500, "DATABASE_ERROR")["message"] == "Restore failed"
    assert "pg_restore" not in response.text
    assert siblings() == []  # the database it had created for the restore is gone again
    assert audit(db, "backup_restore") == [(admin.id, False, "BackupError: Restore failed")]
    assert data_of(api(client, admin, "GET", "/restores"))["restores"] == []
    assert broken.exists()


# ── Retention ───────────────────────────────────────────────────────────────

def scheduled(backup_dir, day, hour=2, **manifest) -> str:
    name = f"scheduled_202612{day:02d}_{hour:02d}0000.dump"
    fake_backup(backup_dir, name, at(day, hour), kind="scheduled", **manifest)
    return name


def test_scheduled_backups_are_kept_daily_and_weekly(sandbox):
    # Weeks (Monday to Sunday): 49 ends on the 6th, 50 on the 13th, 51 on the 20th, 52 holds the 21st to the 27th.
    wed_noon, wed, tue, mon = scheduled(sandbox, 23, 14), scheduled(sandbox, 23), scheduled(sandbox, 22), scheduled(sandbox, 21)
    sun_51, mon_51, sun_50, sun_49 = scheduled(sandbox, 20), scheduled(sandbox, 14), scheduled(sandbox, 13), scheduled(sandbox, 6)
    manual = fake_backup(sandbox, "before-upgrade_20261101_020000.dump", at(1) - timedelta(days=30)).name

    result = backup_service.prune_scheduled(keep_daily=2, keep_weekly=3)

    # Daily: the newest of each of the last two days that have one. Weekly: the
    # newest of each of the last three weeks that have one (week 52's is the
    # same file as the newest daily).
    assert result["kept"] == sorted([wed_noon, tue, sun_51, sun_50])
    assert sorted(result["deleted"]) == sorted([wed, mon, mon_51, sun_49])
    assert result["deleted_count"] == 4 and result["keep_daily"] == 2 and result["keep_weekly"] == 3
    assert dumps_in(sandbox) == sorted([wed_noon, tue, sun_51, sun_50, manual])  # manual ones are not its business
    assert len(names_in(sandbox)) == 10  # each with its manifest, and no manifest without its dump

    again = backup_service.prune_scheduled(keep_daily=2, keep_weekly=3)
    assert again["deleted"] == [] and again["kept"] == result["kept"]


def test_retention_follows_the_settings(sandbox, monkeypatch):
    names = [scheduled(sandbox, day) for day in (23, 22, 21, 20, 13)]

    monkeypatch.setattr(backup_module, "KEEP_DAILY", 3)   # BACKUP_KEEP_DAILY
    monkeypatch.setattr(backup_module, "KEEP_WEEKLY", 0)  # BACKUP_KEEP_WEEKLY
    assert sorted(backup_service.prune_scheduled()["deleted"]) == sorted(names[3:])

    monkeypatch.setattr(backup_module, "KEEP_DAILY", 1)
    monkeypatch.setattr(backup_module, "KEEP_WEEKLY", 2)
    result = backup_service.prune_scheduled()
    assert result["kept"] == [names[0]] and sorted(result["deleted"]) == sorted(names[1:3])  # one week is all that is left

    for keep_daily, keep_weekly in ((0, 4), (-1, 4), (7, -1), ("7", 4), (True, 4), (7.0, 4)):
        with pytest.raises(ValueError):
            backup_service.prune_scheduled(keep_daily, keep_weekly)
    assert dumps_in(sandbox) == [names[0]]


def test_the_retention_settings_have_safe_floors(monkeypatch):
    for raw, expected in ((None, 7), ("", 7), ("14", 14), ("0", 1), ("-5", 1), ("a week", 7), (" 3 ", 3)):
        if raw is None:
            monkeypatch.delenv("BACKUP_KEEP_DAILY", raising=False)
        else:
            monkeypatch.setenv("BACKUP_KEEP_DAILY", raw)
        assert backup_module._env_int("BACKUP_KEEP_DAILY", 7, minimum=1) == expected, raw
    monkeypatch.setenv("BACKUP_KEEP_WEEKLY", "0")
    assert backup_module._env_int("BACKUP_KEEP_WEEKLY", 4, minimum=0) == 0  # weekly copies can be switched off
    monkeypatch.delenv("BACKUP_KEEP_WEEKLY")
    assert backup_module._env_int("BACKUP_KEEP_WEEKLY", 4, minimum=0) == 4
    assert backup_module.KEEP_DAILY >= 1 and backup_module.KEEP_WEEKLY >= 0


def test_retention_never_deletes_the_newest_backup_that_can_still_be_restored(sandbox):
    newest = scheduled(sandbox, 23)
    (sandbox / newest).write_bytes(b"bit rot")  # the newest no longer matches its checksum
    intact, older = scheduled(sandbox, 22), scheduled(sandbox, 21)

    result = backup_service.prune_scheduled(keep_daily=1, keep_weekly=0)

    # By the rule only the 23rd stays. The 22nd is the newest one that works, so it stays too.
    assert result["kept"] == [intact, newest] and result["deleted"] == [older]
    assert dumps_in(sandbox) == [intact, newest]


def test_cleanup_keeps_the_newest_manual_backups_and_leaves_scheduled_ones_alone(client, db, sandbox, admin):
    manual = [fake_backup(sandbox, f"manual_202612{day:02d}_020000.dump", at(day)).name for day in (1, 2, 3, 4)]
    nightly = [scheduled(sandbox, day) for day in (5, 6)]
    stale = sandbox / "backup_20261101_020000.dump.partial"
    stale.write_bytes(b"left by a run that was killed")
    os.utime(stale, (time.time() - 25 * 3600,) * 2)
    in_progress = sandbox / "backup_20261224_020000.dump.partial"
    in_progress.write_bytes(b"being written right now")

    response = api(client, admin, "POST", "/cleanup", {"keep_last_n": 2})

    result = data_of(response)
    assert (result["deleted_count"], result["remaining_count"], result["protected"]) == (2, 2, [])
    assert response.json()["message"] == "Cleaned up 2 old backups"
    assert dumps_in(sandbox) == sorted(manual[2:] + nightly)
    assert not stale.exists() and in_progress.exists()  # a day-old partial file is debris; a fresh one is not
    assert audit(db, "backup_cleanup") == [(admin.id, True, None)]

    again = data_of(api(client, admin, "POST", "/cleanup", {"keep_last_n": 2}))
    assert again["deleted_count"] == 0 and again["message"] == "No cleanup needed. Current backups: 2"
    for bad in (0, -1, 10001, "all", None, 1.5):
        assert_error(api(client, admin, "POST", "/cleanup", {"keep_last_n": bad}), 422, "VALIDATION_ERROR")
    assert dumps_in(sandbox) == sorted(manual[2:] + nightly)


def test_cleanup_never_deletes_the_newest_backup_that_can_still_be_restored(sandbox):
    old_but_good = fake_backup(sandbox, "manual_20261201_020000.dump", at(1)).name
    damaged = [fake_backup(sandbox, f"manual_202612{day:02d}_020000.dump", at(day)) for day in (2, 3)]
    for path in damaged:
        path.write_bytes(b"bit rot")

    result = backup_service.auto_cleanup(keep_last_n=2)

    assert result["deleted_count"] == 0 and result["protected"] == [old_but_good]
    assert dumps_in(sandbox) == sorted([old_but_good] + [path.name for path in damaged])


# ── The scheduled backup ────────────────────────────────────────────────────

def test_a_scheduled_backup_is_taken_verified_and_then_the_old_ones_are_pruned(client, db, sandbox, admin, monkeypatch):
    monkeypatch.setattr(backup_module, "KEEP_DAILY", 2)
    monkeypatch.setattr(backup_module, "KEEP_WEEKLY", 0)
    today = datetime.now(timezone.utc)
    old = []
    for days in (1, 2, 3):
        moment = today - timedelta(days=days, hours=1)
        old.append(f"scheduled_{moment:%Y%m%d_%H%M%S}.dump")
        fake_backup(sandbox, old[-1], moment, kind="scheduled")

    result = backup_service.run_scheduled_backup()

    assert result["success"] is True and result["skipped"] is False
    new = result["backup"]["backup_file"]
    assert re.fullmatch(r"scheduled_\d{8}_\d{6}\.dump", new) and (sandbox / new).read_bytes()[:5] == b"PGDMP"
    assert result["backup"]["metadata"]["kind"] == "scheduled"
    assert backup_service.verify_backup(new)["valid"] is True
    # Two days are kept: today's (the new one) and yesterday's.
    assert result["retention"]["kept"] == sorted([new, old[0]])
    assert sorted(result["retention"]["deleted"]) == sorted(old[1:])
    assert dumps_in(sandbox) == sorted([new, old[0]])

    # Called again on the next tick, it finds the one it just took.
    again = backup_service.run_scheduled_backup()
    assert again["skipped"] is True and again["newest"] == new
    assert again["reason"] == "the newest scheduled backup is recent enough" and again["age_hours"] < 0.1
    assert dumps_in(sandbox) == sorted([new, old[0]])

    # The route runs the same job; `force: false` gives the same answer as the scheduler gets.
    response = api(client, admin, "POST", "/auto-backup", {"force": False})
    assert data_of(response)["skipped"] is True
    assert response.json()["message"] == "No backup made: the newest scheduled backup is recent enough"
    assert audit(db, "backup_auto") == [(admin.id, True, None)]


def test_a_scheduled_backup_is_due_after_the_interval(sandbox, monkeypatch):
    monkeypatch.setattr(backup_module, "SCHEDULED_INTERVAL_HOURS", 24)  # BACKUP_INTERVAL_HOURS, as shipped
    now = datetime.now(timezone.utc)
    taken = []

    def record(label, kind="manual"):
        taken.append((label, kind))
        name = f"scheduled_run-{len(taken)}.dump"
        fake_backup(sandbox, name, now - timedelta(hours=30), kind="scheduled")
        return {"backup_file": name}

    monkeypatch.setattr(backup_service, "create_backup", record)
    fake_backup(sandbox, "scheduled_23-hours-ago.dump", now - timedelta(hours=23), kind="scheduled")
    fake_backup(sandbox, "manual_just-now.dump", now, kind="manual")  # a manual one does not count

    assert backup_service.run_scheduled_backup()["skipped"] is True
    assert backup_service.run_scheduled_backup(min_interval_hours=48)["skipped"] is True
    assert taken == []

    assert backup_service.run_scheduled_backup(min_interval_hours=22)["skipped"] is False  # 23 hours old by now
    assert backup_service.run_scheduled_backup(force=True)["skipped"] is False
    assert backup_service.run_scheduled_backup(min_interval_hours=0)["skipped"] is False
    assert taken == [("scheduled", "scheduled")] * 3


def test_only_one_scheduled_backup_runs_at_a_time(sandbox, monkeypatch):
    monkeypatch.setattr(backup_service, "create_backup", lambda *args, **kwargs: pytest.fail("a second run started"))

    with backup_service._lock(backup_module._LOCK_SCHEDULED, "A scheduled backup"):  # another process is at it
        result = backup_service.run_scheduled_backup(force=True)

    assert result == {"success": True, "skipped": True, "reason": "another scheduled backup is running"}


def test_nothing_is_pruned_when_the_scheduled_backup_fails_or_cannot_be_verified(sandbox, monkeypatch):
    monkeypatch.setattr(backup_module, "KEEP_DAILY", 1)
    monkeypatch.setattr(backup_module, "KEEP_WEEKLY", 0)
    old = [scheduled(sandbox, day) for day in (1, 2, 3)]

    def failing_pg_dump(cmd, **kwargs):
        raise subprocess.CalledProcessError(1, cmd, stderr="pg_dump: error: out of disk space")

    with monkeypatch.context() as broken:
        broken.setattr(backup_module.subprocess, "run", failing_pg_dump)
        with pytest.raises(BackupError, match="Backup failed"):
            backup_service.run_scheduled_backup(force=True)
    assert dumps_in(sandbox) == old

    def damaged_on_disk(label, kind="manual"):
        name = scheduled(sandbox, 24)
        (sandbox / name).write_bytes(b"the disk lied")
        return {"backup_file": name}

    monkeypatch.setattr(backup_service, "create_backup", damaged_on_disk)
    with pytest.raises(BackupError, match="The scheduled backup failed verification"):
        backup_service.run_scheduled_backup(force=True)
    assert dumps_in(sandbox) == sorted(old + ["scheduled_20261224_020000.dump"])  # every older one is still there


# ── The scheduler's hook (services/scheduler/auto_sync.py) ──────────────────

class Runs:
    """Stands in for services.backup_service.run_scheduled_backup."""

    def __init__(self, result=None, error=None, wait_for: threading.Event = None):
        self.result = result if result is not None else {"success": True, "skipped": True}
        self.error, self.wait_for = error, wait_for
        self.threads = []

    def __call__(self):
        self.threads.append(threading.current_thread())
        if self.wait_for is not None:
            assert self.wait_for.wait(10)
        if self.error is not None:
            raise self.error
        return self.result


def tick(scheduler, times: int = 1) -> None:
    """What run_forever does after each tick, and then wait for the backup thread."""
    async def scenario():
        for _ in range(times):
            scheduler._maybe_start_backup()
        if scheduler._backup_task is not None:
            await scheduler._backup_task

    asyncio.run(scenario())


@pytest.fixture
def schedule(monkeypatch):
    """Switch scheduled backups on (BACKUP_SCHEDULE_ENABLED=true) with `runs` as the job."""
    def _enable(runs: Runs) -> AutoSyncScheduler:
        monkeypatch.setattr(scheduler_config, "BACKUP_SCHEDULE_ENABLED", True)
        monkeypatch.setattr(backup_module, "run_scheduled_backup", runs)
        return AutoSyncScheduler()

    return _enable


def test_scheduled_backups_are_off_unless_switched_on(monkeypatch):
    monkeypatch.delenv("BACKUP_SCHEDULE_ENABLED", raising=False)
    assert scheduler_config._setting("BACKUP_SCHEDULE_ENABLED", False, scheduler_config._bool) is False  # as shipped
    assert scheduler_config.BACKUP_CHECK_SECONDS >= 60.0
    monkeypatch.setattr(scheduler_config, "BACKUP_SCHEDULE_ENABLED", False)
    runs = Runs()
    monkeypatch.setattr(backup_module, "run_scheduled_backup", runs)
    scheduler = AutoSyncScheduler()

    tick(scheduler, times=3)

    assert runs.threads == [] and scheduler._backup_task is None


def test_the_switch_reads_the_usual_spellings(monkeypatch):
    for raw, expected in (("true", True), ("1", True), ("YES", True), (" on ", True),
                          ("false", False), ("0", False), ("off", False), ("enabled", False)):
        monkeypatch.setenv("BACKUP_SCHEDULE_ENABLED", raw)

        assert scheduler_config._setting("BACKUP_SCHEDULE_ENABLED", False, scheduler_config._bool) is expected, raw


def test_the_scheduler_asks_for_a_backup_off_the_event_loop_and_not_on_every_tick(schedule):
    runs = Runs()
    scheduler = schedule(runs)

    tick(scheduler)
    assert len(runs.threads) == 1 and runs.threads[0] is not threading.main_thread()

    tick(scheduler, times=5)  # ticks come every minute; the backup service is asked every 15
    assert len(runs.threads) == 1

    scheduler._backup_checked_at -= scheduler_config.BACKUP_CHECK_SECONDS - 1
    tick(scheduler)
    assert len(runs.threads) == 1  # one second short

    scheduler._backup_checked_at -= 2
    tick(scheduler)
    assert len(runs.threads) == 2


def test_a_backup_still_running_is_not_started_again(schedule):
    release = threading.Event()
    runs = Runs(wait_for=release)
    scheduler = schedule(runs)

    async def scenario():
        scheduler._maybe_start_backup()
        while not runs.threads:
            await asyncio.sleep(0.01)
        scheduler._backup_checked_at -= 10 * scheduler_config.BACKUP_CHECK_SECONDS  # long overdue for a check
        scheduler._maybe_start_backup()
        scheduler._maybe_start_backup()
        await asyncio.sleep(0.05)
        started = len(runs.threads)
        release.set()
        await scheduler._backup_task
        return started

    assert asyncio.run(scenario()) == 1 and len(runs.threads) == 1


def test_a_failed_backup_is_logged_and_does_not_stop_the_scheduler(schedule, caplog):
    runs = Runs(error=BackupError("Backup failed"))
    scheduler = schedule(runs)

    with caplog.at_level(logging.ERROR, logger="services.scheduler.auto_sync"):
        tick(scheduler)  # does not raise

    logged = [record.getMessage() for record in caplog.records if record.name == "services.scheduler.auto_sync"]
    assert logged == ["Scheduled backup failed: BackupError"]
    scheduler._backup_checked_at -= scheduler_config.BACKUP_CHECK_SECONDS + 1
    tick(scheduler)
    assert len(runs.threads) == 2  # and it is tried again at the next check


def test_no_backup_is_started_once_the_scheduler_is_stopping(schedule):
    runs = Runs()
    scheduler = schedule(runs)
    scheduler.request_stop()

    tick(scheduler)

    assert runs.threads == []


def test_the_scheduler_takes_a_real_backup_through_the_hook(sandbox, monkeypatch, caplog):
    monkeypatch.setattr(scheduler_config, "BACKUP_SCHEDULE_ENABLED", True)
    scheduler = AutoSyncScheduler()

    with caplog.at_level(logging.INFO, logger="services.scheduler.auto_sync"):
        tick(scheduler)

    (name,) = dumps_in(sandbox)
    assert re.fullmatch(r"scheduled_\d{8}_\d{6}\.dump", name)
    assert backup_service.verify_backup(name)["valid"] is True
    assert backup_service.list_backups()[0]["kind"] == "scheduled"
    assert any(record.getMessage().startswith("Scheduled backup finished") for record in caplog.records)

    # Fifteen minutes later it asks again; the service answers that the newest one is recent enough.
    scheduler._backup_checked_at -= scheduler_config.BACKUP_CHECK_SECONDS + 1
    tick(scheduler)
    assert dumps_in(sandbox) == [name]


# ── Restore: into a separate database, checked against the manifest (slow) ──

@pytest.mark.slow
def test_a_restore_is_a_separate_database_that_matches_the_manifest_and_the_live_one_is_untouched(
    client, db, sandbox, admin, make_user
):
    alice, bob = seed(db, make_user)
    # Older price data sits in compressed chunks, as it does in a database that has run for a while.
    chunks = len(server("SELECT compress_chunk(chunk) FROM show_chunks('price_history') AS chunk", database=LIVE))
    backup = create(client, admin)
    manifest = backup["metadata"]
    (recorded,) = [h for h in manifest["hypertables"] if h["name"] == "price_history"]
    assert recorded["num_chunks"] == recorded["compressed_chunks"] == chunks >= 1
    # Life goes on after the backup: a new user, a new trade, a new price, and one trade is deleted.
    carol = make_user(username="carol")
    exchange_trade(db, carol, "ETHUSDT", "ETH", "USDT", "BUY", "1", "3100", days_ago(0, hour=1))
    price_point(db, "ETH", "3100", days_ago(0, hour=1))
    db.execute(text("DELETE FROM trades WHERE user_id = :bob"), {"bob": bob.id})
    db.commit()
    live_oid = oid_of(LIVE)
    live_users, live_trades, live_prices = usernames(LIVE), count(LIVE, "trades"), count(LIVE, "price_history")
    assert (live_users, live_trades, live_prices) == (["admin", "alice", "bob", "carol"], 3, 5)

    response = api(client, admin, "POST", "/restore", {"backup_file": backup["backup_file"]})

    restored = data_of(response)
    restore_id = restored["restore_id"]
    target = f"{LIVE}_restored_{restore_id}"
    assert re.fullmatch(r"\d{8}_\d{6}", restore_id)
    assert restored["restored_database"] == target and restored["restored_from"] == backup["backup_file"]
    assert restored["live_database"] == LIVE and restored["live_database_changed"] is False
    assert response.json()["message"] == (
        f"Backup restored into '{target}' and validated. The live database was not changed."
    )
    assert restored["warnings"] == []
    # A separate database ...
    assert siblings() == [target] and oid_of(target) not in (None, live_oid)
    # ... whose content is what the manifest recorded, table by table ...
    validation = restored["validation"]
    assert validation["passed"] is True and validation["level"] == "manifest" and validation["schema_matches"] is True
    assert validation["tables"] == manifest["tables"]
    assert validation["alembic_revision"] == manifest["alembic_revision"] == lineage()["alembic_revision"]
    assert {table: count(target, table) for table in ("users", "trades", "holdings", "assets", "price_history")} == {
        "users": 3, "trades": 3, "holdings": 1, "assets": 3, "price_history": 4,
    }
    for table, rows in manifest["tables"].items():
        assert count(target, f'"{table}"') == rows, table
    # ... row for row what was there when the backup was taken ...
    assert usernames(target) == ["admin", "alice", "bob"]
    assert server("SELECT email, hashed_password, is_verified FROM users ORDER BY id", database=target) == \
        server("SELECT email, hashed_password, is_verified FROM users WHERE username <> 'carol' ORDER BY id", database=LIVE)
    assert server("SELECT u.username, t.symbol, t.side, t.quantity, t.price FROM trades t JOIN users u ON u.id = t.user_id "
                  "ORDER BY t.executed_at", database=target) == [
        ("alice", "BTCUSDT", "BUY", Decimal("0.5"), Decimal("50000")),
        ("alice", "BTCUSDT", "SELL", Decimal("0.2"), Decimal("52000")),
        ("bob", "ETHUSDT", "BUY", Decimal("2"), Decimal("3000")),
    ]
    assert server("SELECT a.symbol, p.price_usd FROM price_history p JOIN assets a ON a.id = p.asset_id "
                  "ORDER BY p.timestamp, a.symbol", database=target) == [
        ("BTC", Decimal("50000")), ("BTC", Decimal("52000")), ("BTC", Decimal("51000")), ("ETH", Decimal("3000")),
    ]
    # ... with price_history a hypertable again: chunks, compression and policies included.
    hypertables = server("SELECT hypertable_name, num_chunks, compression_enabled "
                         "FROM timescaledb_information.hypertables", database=target)
    assert ("price_history", chunks, True) in hypertables
    assert server("SELECT count(*) FROM timescaledb_information.chunks WHERE hypertable_name = 'price_history' "
                  "AND is_compressed", database=target) == [(chunks,)]
    assert validation["hypertables"] == manifest["hypertables"]
    jobs = {row[0] for row in server(
        "SELECT proc_name FROM timescaledb_information.jobs WHERE hypertable_name = 'price_history' AND scheduled",
        database=target)}
    assert {"policy_compression", "policy_retention"} <= jobs  # running again after the validation
    assert server("SHOW timescaledb.restoring", database=target) == [("off",)]

    # The live database is the same database, with everything written since.
    assert oid_of(LIVE) == live_oid
    assert (usernames(LIVE), count(LIVE, "trades"), count(LIVE, "price_history")) == (live_users, live_trades, live_prices)
    assert client.get("/api/auth/profile", headers=carol.headers).status_code == 200

    # It is listed, marked as validated, until it is dropped.
    listing = data_of(api(client, admin, "GET", "/restores"))
    assert listing["live"]["promoted_restore_id"] is None and listing["count"] == 1
    (entry,) = listing["restores"]
    assert (entry["restore_id"], entry["database"], entry["role"], entry["state"]) == (restore_id, target, "restored", "restored")
    assert entry["backup_file"] == backup["backup_file"] and entry["validated"] == "manifest"
    assert marker_of(target)["sha256"] == backup["sha256"]
    assert audit(db, "backup_restore") == [(admin.id, True, None)]

    dropped = data_of(api(client, admin, "DELETE", f"/restore/{restore_id}"))
    assert dropped == {"success": True, "dropped_database": target}
    assert siblings() == [] and oid_of(LIVE) == live_oid
    assert_error(api(client, admin, "DELETE", f"/restore/{restore_id}"), 404, "NOT_FOUND")
    assert data_of(api(client, admin, "GET", "/restores"))["restores"] == []


@pytest.mark.slow
def test_a_restore_that_does_not_match_its_manifest_is_refused_and_dropped(client, db, sandbox, admin, make_user):
    seed(db, make_user)
    backup = create(client, admin)
    path = sandbox / backup["backup_file"]
    manifest = json.loads(manifest_file(path).read_text(encoding="utf-8"))
    # The dump is intact (its checksum matches); the manifest claims a user and a price the dump does not hold.
    manifest["tables"]["users"] += 1
    manifest["tables"]["price_history"] -= 1
    manifest_file(path).write_text(json.dumps(manifest), encoding="utf-8")
    assert backup_service.verify_backup(path.name)["valid"] is True

    response = api(client, admin, "POST", "/restore", {"backup_file": path.name})

    error = assert_error(response, 422, "RESTORE_VALIDATION_FAILED")
    assert error["message"] == (
        "The restored database failed validation: table price_history has 4 rows, the backup recorded 3; "
        "table users has 3 rows, the backup recorded 4"
    )
    assert siblings() == []  # dropped again
    assert audit(db, "backup_restore") == [
        (admin.id, False, "table price_history has 4 rows, the backup recorded 3; table users has 3 rows, the backup recorded 4"),
    ]

    # Kept for inspection on request: there, but not something that can be promoted.
    kept = api(client, admin, "POST", "/restore", {"backup_file": path.name, "keep_failed": True})
    assert_error(kept, 422, "RESTORE_VALIDATION_FAILED")
    (target,) = siblings()
    restore_id = target.rsplit("_restored_", 1)[1]
    assert usernames(target) == ["admin", "alice", "bob"] and marker_of(target) == {}
    (entry,) = data_of(api(client, admin, "GET", "/restores"))["restores"]
    assert (entry["database"], entry["role"], entry["state"], entry["validated"]) == (target, "restored", None, None)
    live_oid = oid_of(LIVE)
    assert_error(api(client, admin, "POST", f"/restore/{restore_id}/promote", {"confirm": LIVE}),
                 409, "NOT_A_VALIDATED_RESTORE")
    assert oid_of(LIVE) == live_oid and siblings() == [target]

    data_of(api(client, admin, "DELETE", f"/restore/{restore_id}"))
    assert siblings() == []


@pytest.mark.slow
def test_a_backup_from_before_the_manifest_can_be_restored_when_asked_but_only_checked_structurally(
    client, db, sandbox, admin, make_user
):
    seed(db, make_user)
    backup = create(client, admin)
    legacy = sandbox / "daily_20250101_020000.sql"  # the old name, and no manifest
    (sandbox / backup["backup_file"]).rename(legacy)
    manifest_file(sandbox / backup["backup_file"]).unlink()

    assert refused_restore(client, admin, legacy.name) == "BACKUP_UNVERIFIED"

    restored = restore(client, admin, legacy.name, allow_unverified=True)

    assert restored["validation"]["level"] == "structural" and restored["validation"]["schema_matches"] is False
    target = restored["restored_database"]
    assert usernames(target) == ["admin", "alice", "bob"] and count(target, "price_history") == 4
    assert marker_of(target)["validated"] == "structural" and marker_of(target)["sha256"] is None
    data_of(api(client, admin, "DELETE", f"/restore/{restored['restore_id']}"))
    assert siblings() == []


@pytest.mark.slow
def test_two_restores_at_once_one_runs_and_the_other_is_told_to_wait(client, db, sandbox, admin, make_user):
    seed(db, make_user)
    backup = create(client, admin)
    outcomes = []
    together = threading.Barrier(2)

    def attempt():
        together.wait(10)
        try:
            outcomes.append(backup_service.restore_backup(backup["backup_file"]))
        except Exception as e:
            outcomes.append(e)

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(300)

    done = [outcome for outcome in outcomes if isinstance(outcome, dict)]
    refused = [outcome for outcome in outcomes if isinstance(outcome, BackupBusy)]
    assert len(done) == 1 and len(refused) == 1, outcomes
    assert str(refused[0]) == "Another restore or switch-over is already in progress. Try again when it has finished."
    assert siblings() == [done[0]["restored_database"]]  # one database, not two and not a half
    assert usernames(done[0]["restored_database"]) == ["admin", "alice", "bob"]

    # Once it has finished the next one runs; each restore is its own database.
    # Restores are named by the second, and a fast machine is done within one.
    while backup_module._utcnow().strftime("%Y%m%d_%H%M%S") == done[0]["restore_id"]:
        time.sleep(0.05)
    second = restore(client, admin, backup["backup_file"])
    assert second["restore_id"] != done[0]["restore_id"]
    assert siblings() == sorted([done[0]["restored_database"], second["restored_database"]])
    for restore_id in (done[0]["restore_id"], second["restore_id"]):
        data_of(api(client, admin, "DELETE", f"/restore/{restore_id}"))
    assert siblings() == []


# ── Promote and rollback (slow) ─────────────────────────────────────────────

@pytest.mark.slow
def test_promote_swaps_the_restored_database_in_and_rollback_swaps_it_back(
    client, db, redis, sandbox, admin, make_user, monkeypatch
):
    alice, bob = seed(db, make_user)
    signed_in = sign_in(client, alice)
    backup = create(client, admin)
    carol = make_user(username="carol")  # joins after the backup
    db.close()
    restored = restore(client, admin, backup["backup_file"])
    restore_id = restored["restore_id"]
    incoming, kept = f"{LIVE}_restored_{restore_id}", f"{LIVE}_before_restore_{restore_id}"
    original_oid, restored_oid = oid_of(LIVE), oid_of(incoming)
    switch = f"/restore/{restore_id}"

    # Refused, and nothing moves: the wrong confirmation, a database at another schema revision.
    assert_error(api(client, admin, "POST", f"{switch}/promote", {"confirm": "yes"}), 409, "CONFIRMATION_REQUIRED")
    assert_error(api(client, admin, "POST", f"{switch}/rollback", {"confirm": LIVE}), 404, "NOT_FOUND")
    (revision,) = lineage()["alembic_revision"]
    server("UPDATE alembic_version SET version_num = 'older0000000'", database=incoming)
    mismatch = assert_error(api(client, admin, "POST", f"{switch}/promote", {"confirm": LIVE}),
                            409, "ALEMBIC_REVISION_MISMATCH")
    assert "older0000000" in mismatch["message"] and revision in mismatch["message"]
    server("UPDATE alembic_version SET version_num = :revision", database=incoming, revision=revision)
    assert (oid_of(LIVE), oid_of(incoming), oid_of(kept)) == (original_oid, restored_oid, None)

    # A switch that fails half-way is undone as a whole.
    statements = []
    swap_step = backup_service._swap_step

    def fail_on_the_second_rename(connection, statement):
        statements.append(statement)
        if len(statements) == 2:
            raise RuntimeError("the server went away")
        return swap_step(connection, statement)

    with monkeypatch.context() as broken:
        broken.setattr(backup_service, "_swap_step", fail_on_the_second_rename)
        failed = api(client, admin, "POST", f"{switch}/promote", {"confirm": LIVE})
    assert assert_error(failed, 500, "DATABASE_ERROR")["message"] == "Switch-over failed; the live database is unchanged"
    assert statements == [f'ALTER DATABASE "{LIVE}" RENAME TO "{kept}"', f'ALTER DATABASE "{incoming}" RENAME TO "{LIVE}"']
    assert (oid_of(LIVE), oid_of(incoming), oid_of(kept)) == (original_oid, restored_oid, None)
    assert marker_of(incoming)["state"] == "restored" and marker_of(LIVE) == {}
    assert usernames(LIVE) == ["admin", "alice", "bob", "carol"]
    assert client.get("/api/auth/profile", headers=bearer(signed_in.tokens["access_token"])).status_code == 200
    assert not (sandbox / ".switch_in_progress").exists()
    assert redis.exists("vaultx:maintenance:db_switch", "binance:maintenance_mode") == 0

    # Promote. While the names move, the locks are held under the key of the
    # configured name (LIVE), at every step: before the first rename, between
    # the two (when no database is called LIVE), and after the second (when
    # LIVE is a different database than the one the locks were taken for).
    stale_admin = admin.headers
    held = []

    def watching_the_locks(connection, statement):
        held.append(locks_of(backup_module._lock_namespace(LIVE)))
        result = swap_step(connection, statement)
        held.append(locks_of(backup_module._lock_namespace(LIVE)))
        return result

    monkeypatch.setattr(backup_service, "_swap_step", watching_the_locks)
    both_exclusive = {(backup_module._LOCK_RESTORE, "ExclusiveLock"), (backup_module._LOCK_SWAP, "ExclusiveLock")}
    response = api(client, admin, "POST", f"{switch}/promote", {"confirm": LIVE})
    assert held == [both_exclusive] * 8 and locks_of(backup_module._lock_namespace(LIVE)) == set()
    for name in (incoming, kept):  # no lock was ever keyed by a name that only exists during a switch
        assert backup_module._lock_namespace(name) != backup_module._lock_namespace(LIVE)

    promoted = data_of(response)
    assert response.json()["message"] == "The restored database is now live. Sign in again."
    assert (promoted["action"], promoted["restore_id"], promoted["live_database"]) == ("promote", restore_id, LIVE)
    assert promoted["previous_database_kept_as"] == kept and promoted["revision_matches_application"] is True
    assert promoted["pools_disposed"] is True and promoted["caches_flushed"] is True
    assert promoted["sessions_revoked"] is True and promoted["users_signed_out"] == 4  # everyone in either database
    # The names were swapped; both databases still exist and neither was copied or emptied.
    assert (oid_of(LIVE), oid_of(kept), oid_of(incoming)) == (restored_oid, original_oid, None)
    assert usernames(LIVE) == ["admin", "alice", "bob"]            # as of the backup
    assert usernames(kept) == ["admin", "alice", "bob", "carol"]   # nothing written since is lost
    assert marker_of(LIVE)["state"] == "promoted" and marker_of(kept)["state"] == "parked"
    # Everyone was signed out, and the application now runs on the restored data.
    assert client.get("/api/auth/profile", headers=bearer(signed_in.tokens["access_token"])).status_code == 401
    assert client.get("/api/backup/info", headers=stale_admin).status_code == 401
    # Her refresh token was valid in the backup, and is not accepted again.
    stale_refresh = client.post("/api/auth/refresh", json={"refresh_token": signed_in.tokens["refresh_token"]})
    assert stale_refresh.status_code == 401
    assert login(client, alice).status_code == 200
    assert_error(login(client, carol), 401, "AUTH_ERROR")  # she registered after the backup
    info = data_of(api(client, admin, "GET", "/info"))
    assert (info["live_database"], info["promoted_restore_id"], info["promoted_from_backup"]) == (
        LIVE, restore_id, backup["backup_file"])
    (entry,) = data_of(api(client, admin, "GET", "/restores"))["restores"]
    assert (entry["database"], entry["role"], entry["state"]) == (kept, "previous", "parked")
    assert not (sandbox / ".switch_in_progress").exists()
    assert redis.exists("vaultx:maintenance:db_switch", "binance:maintenance_mode") == 0
    # The audit trail: the start is in the database that was set aside, the outcome in the one now live.
    # (Four starts: the three attempts refused above were recorded as well.)
    assert server("SELECT user_id, success FROM audit_logs WHERE action_type = 'backup_promote' "
                  "AND action_description LIKE '%started by%'", database=kept) == [(admin.id, True)] * 4
    assert server("SELECT user_id, success FROM audit_logs WHERE action_type = 'backup_promote' "
                  "AND action_description LIKE '%before the switch)'", database=LIVE) == [(None, True)]

    # It cannot be promoted twice, and the kept copy is not a restore that could be promoted.
    assert_error(api(client, admin, "POST", f"{switch}/promote", {"confirm": LIVE}), 404, "NOT_FOUND")

    # Rollback. LIVE is the restored database now; its locks are the same ones.
    del held[:]
    with backup_service._lock(backup_module._LOCK_RESTORE, "Another restore or switch-over"):
        assert_error(api(client, admin, "POST", f"{switch}/rollback", {"confirm": LIVE}), 409, "BACKUP_BUSY")
    assert held == [] and oid_of(LIVE) == restored_oid
    response = api(client, admin, "POST", f"{switch}/rollback", {"confirm": LIVE})
    assert held == [both_exclusive] * 8

    rolled_back = data_of(response)
    assert response.json()["message"] == "The previous database is live again. Sign in again."
    assert (rolled_back["action"], rolled_back["previous_database_kept_as"]) == ("rollback", incoming)
    assert (oid_of(LIVE), oid_of(incoming), oid_of(kept)) == (original_oid, restored_oid, None)
    assert usernames(LIVE) == ["admin", "alice", "bob", "carol"] and usernames(incoming) == ["admin", "alice", "bob"]
    # The sessions of the database that was set aside do not come back with it.
    assert client.post("/api/auth/refresh", json={"refresh_token": signed_in.tokens["refresh_token"]}).status_code == 401
    assert server("SELECT count(*) FROM user_sessions WHERE revoked_at IS NULL", database=LIVE) == [(0,)]
    assert marker_of(LIVE) == {} and marker_of(incoming)["state"] == "restored"
    assert login(client, carol).status_code == 200
    info = data_of(api(client, admin, "GET", "/info"))
    assert info["promoted_restore_id"] is None and info["promoted_from_backup"] is None
    assert_error(api(client, admin, "POST", f"{switch}/rollback", {"confirm": LIVE}), 404, "NOT_FOUND")

    # The restored copy is still there, to promote again or to drop.
    data_of(api(client, admin, "DELETE", switch))
    assert siblings() == [] and oid_of(LIVE) == original_oid


@pytest.mark.slow
def test_after_a_promote_the_kept_database_can_be_dropped_and_then_there_is_no_way_back(
    client, db, sandbox, admin, make_user
):
    seed(db, make_user)
    backup = create(client, admin)
    db.close()
    restore_id = restore(client, admin, backup["backup_file"])["restore_id"]
    incoming, kept = f"{LIVE}_restored_{restore_id}", f"{LIVE}_before_restore_{restore_id}"
    original_oid, restored_oid = oid_of(LIVE), oid_of(incoming)
    data_of(api(client, admin, "POST", f"/restore/{restore_id}/promote", {"confirm": LIVE}))

    # The live database cannot be dropped through this route, whatever is asked for.
    assert_error(api(client, admin, "DELETE", f"/restore/{restore_id}"), 404, "NOT_FOUND")  # there is no _restored_ now
    assert oid_of(LIVE) == restored_oid

    dropped = data_of(api(client, admin, "DELETE", f"/restore/{restore_id}?target=previous"))

    assert dropped == {"success": True, "dropped_database": kept}
    assert siblings() == [] and oid_of(LIVE) == restored_oid and original_oid not in databases()
    assert_error(api(client, admin, "POST", f"/restore/{restore_id}/rollback", {"confirm": LIVE}), 404, "NOT_FOUND")
    assert usernames(LIVE) == ["admin", "alice", "bob"]
    # The suite carries on in the promoted copy: it is the test database now, same schema, same name.
    server(f'COMMENT ON DATABASE "{must_be_ours(LIVE)}" IS NULL')
