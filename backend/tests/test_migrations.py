"""The Alembic migrations.

The suite's own database is built by `alembic upgrade head` from empty (see
conftest.py), so the fast tests here inspect that result. The slow ones walk
the whole history down and up again in scratch databases of their own; run
them with `-m slow`.
"""
import uuid

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

from database.connection import Base, engine

from tests.conftest import BACKEND_DIR, TEST_DATABASE_NAME, TEST_DATABASE_URL, run_alembic


def script_directory() -> ScriptDirectory:
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return ScriptDirectory.from_config(config)


def revisions_oldest_first() -> list:
    return [revision.revision for revision in reversed(list(script_directory().walk_revisions()))]


def succeeded(result) -> None:
    assert result.returncode == 0, f"alembic failed:\n{result.stdout}\n{result.stderr}"


def version_in(connection):
    return connection.execute(text("SELECT version_num FROM alembic_version")).scalar()


@pytest.fixture
def scratch_database():
    """An empty database beside the suite's own, dropped afterwards."""
    name = f"{TEST_DATABASE_NAME}_scratch_{uuid.uuid4().hex[:10]}"
    admin = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    admin.execute(text(f'CREATE DATABASE "{name}"'))
    url = TEST_DATABASE_URL.rsplit("/", 1)[0] + "/" + name
    scratch = create_engine(url)
    try:
        yield SimpleScratch(name, url, scratch)
    finally:
        scratch.dispose()
        admin.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.close()


class SimpleScratch:
    def __init__(self, name, url, engine_):
        self.name, self.url, self.engine = name, url, engine_

    def alembic(self, *args):
        return run_alembic(*args, database_url=self.url)

    def tables(self) -> set:
        with self.engine.connect() as connection:
            return set(inspect(connection).get_table_names())

    def version(self):
        with self.engine.connect() as connection:
            return version_in(connection)


# ── Fast: the schema the suite itself runs on ───────────────────────────────

def test_the_history_is_one_line_with_one_head():
    scripts = script_directory()

    assert len(scripts.get_heads()) == 1, f"several heads: {scripts.get_heads()}"
    assert len(scripts.get_bases()) == 1
    revisions = revisions_oldest_first()
    assert len(revisions) == len(set(revisions)) >= 13
    for revision in scripts.walk_revisions():
        # Every step can be undone: the slow test below relies on it.
        assert callable(getattr(revision.module, "downgrade", None)), revision.revision


def test_upgrading_an_empty_database_reaches_the_head(db):
    (head,) = script_directory().get_heads()

    assert version_in(db) == head


def test_the_migrated_schema_matches_the_models(db):
    result = run_alembic("check")

    succeeded(result)
    assert "No new upgrade operations detected" in result.stdout + result.stderr


def test_every_model_has_its_table_and_nothing_else_is_left_over(db):
    tables = set(inspect(db.connection()).get_table_names())

    assert set(Base.metadata.tables) <= tables
    assert tables - set(Base.metadata.tables) == {"alembic_version"}


def test_price_history_is_a_hypertable_with_its_policies(db):
    hypertables = db.execute(text(
        "SELECT hypertable_name, compression_enabled FROM timescaledb_information.hypertables"
    )).all()
    jobs = {row[0] for row in db.execute(text(
        "SELECT proc_name FROM timescaledb_information.jobs WHERE hypertable_name = 'price_history'"
    ))}

    assert ("price_history", True) in [tuple(row) for row in hypertables]
    assert {"policy_compression", "policy_retention"} <= jobs


def test_price_history_id_wraps_around_instead_of_running_out(db):
    """`id` is a 32-bit serial that nothing reads; at 2^31 a sequence that does
    not cycle fails every price insert. The column itself stays: with its
    primary key the table has two unique indexes, and TimescaleDB 2.17.2 loses
    rows on inserts into compressed chunks when there is only one."""
    inspector = inspect(db.connection())

    assert inspector.get_pk_constraint("price_history")["constrained_columns"] == ["id", "timestamp"]
    assert [
        (unique["name"], unique["column_names"]) for unique in inspector.get_unique_constraints("price_history")
    ] == [("uq_price_history_asset_timestamp", ["asset_id", "timestamp"])]
    assert price_history_id_sequence(db.connection()) == ("public.price_history_id_seq", True, 2147483647, 1)


def test_upgrading_again_changes_nothing(db):
    before = version_in(db)

    succeeded(run_alembic("upgrade", "head"))

    db.rollback()
    assert version_in(db) == before
    assert db.execute(text("SELECT count(*) FROM alembic_version")).scalar() == 1


# ── Slow: the whole history, down and up again ──────────────────────────────

@pytest.mark.slow
def test_downgrade_to_base_and_upgrade_again(scratch_database):
    (head,) = script_directory().get_heads()

    succeeded(scratch_database.alembic("upgrade", "head"))
    assert scratch_database.version() == head
    succeeded(scratch_database.alembic("check"))
    at_head = scratch_database.tables()

    succeeded(scratch_database.alembic("downgrade", "base"))
    # The baseline deliberately keeps the tables it may have found already
    # there (they hold user data); everything later revisions added is gone.
    left = scratch_database.tables()
    assert {"users", "trades", "holdings"} <= left
    later = {"transfers", "import_runs", "email_verification_waivers"}
    assert later <= at_head and not left & later
    assert scratch_database.version() is None

    succeeded(scratch_database.alembic("upgrade", "head"))
    assert scratch_database.version() == head
    assert set(Base.metadata.tables) <= scratch_database.tables()
    drift = scratch_database.alembic("check")
    succeeded(drift)
    assert "No new upgrade operations detected" in drift.stdout + drift.stderr


@pytest.mark.slow
def test_every_migration_applies_and_reverts_on_its_own(scratch_database):
    revisions = revisions_oldest_first()

    for revision in revisions:  # one step at a time, as a deployment that is one release behind would
        succeeded(scratch_database.alembic("upgrade", "+1"))
        assert scratch_database.version() == revision

    for revision in reversed(revisions[:-1]):
        succeeded(scratch_database.alembic("downgrade", "-1"))
        assert scratch_database.version() == revision
    succeeded(scratch_database.alembic("downgrade", "-1"))
    assert scratch_database.version() is None


@pytest.mark.slow
def test_upgrade_keeps_existing_rows(scratch_database):
    """Data written at the first revision is still there, and usable, at the head."""
    first = revisions_oldest_first()[0]
    succeeded(scratch_database.alembic("upgrade", first))
    with scratch_database.engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO users (username, email, hashed_password, is_active, is_verified) "
            "VALUES ('early_user', 'early_user@example.com', 'x', true, false)"
        ))

    succeeded(scratch_database.alembic("upgrade", "head"))

    with scratch_database.engine.connect() as connection:
        row = connection.execute(text(
            "SELECT username, email, is_active FROM users WHERE username = 'early_user'"
        )).one()
    assert tuple(row) == ("early_user", "early_user@example.com", True)
    succeeded(scratch_database.alembic("check"))


# b5c6d7e8f9a0 makes the sequence behind price_history.id cycle; this is the
# revision before it.
BEFORE_ID_CYCLES = "a4b5c6d7e8f9"
ID_CYCLES = "b5c6d7e8f9a0"


def price_history_id_sequence(connection):
    """(name, cycles, maximum, minimum) of the sequence that feeds price_history.id."""
    row = connection.execute(text(
        "SELECT pg_get_serial_sequence('price_history', 'id'), seqcycle, seqmax, seqmin "
        "FROM pg_sequence WHERE seqrelid = pg_get_serial_sequence('price_history', 'id')::regclass"
    )).one()
    return tuple(row)


def stored_ticks(connection) -> list:
    return [tuple(row) for row in connection.execute(text(
        'SELECT asset_id, price_usd, "timestamp" FROM price_history ORDER BY asset_id, "timestamp"'
    ))]


def compressed_chunks(connection) -> int:
    return connection.execute(text(
        "SELECT count(*) FROM timescaledb_information.chunks "
        "WHERE hypertable_name = 'price_history' AND is_compressed"
    )).scalar()


@pytest.mark.slow
def test_the_id_sequence_cycles_at_the_head_however_the_database_got_there(scratch_database):
    """Up, down one step, up again, and down to base and up again, on a
    hypertable that holds ticks in compressed chunks."""
    succeeded(scratch_database.alembic("upgrade", BEFORE_ID_CYCLES))
    with scratch_database.engine.begin() as connection:
        assert price_history_id_sequence(connection)[1] is False
        connection.execute(text("INSERT INTO assets (symbol, name) VALUES ('BTC', 'Bitcoin'), ('ETH', 'Ethereum')"))
        # A tick every 6 hours for 30 days: five or six weekly chunks.
        connection.execute(text(
            'INSERT INTO price_history (asset_id, price_usd, "timestamp") '
            "SELECT a.id, 1000 * a.id + n, date_trunc('hour', now()) - n * interval '6 hours' "
            "FROM assets a, generate_series(0, 120) n"
        ))
    with scratch_database.engine.begin() as connection:
        # if_not_compressed: the compression policy's own job may get there first.
        connection.execute(text(
            "SELECT compress_chunk(c, if_not_compressed => true) "
            "FROM show_chunks('price_history', older_than => interval '7 days') c"
        ))
    with scratch_database.engine.connect() as connection:
        ticks = stored_ticks(connection)
        compressed = compressed_chunks(connection)
    assert len(ticks) == 242 and compressed >= 2

    succeeded(scratch_database.alembic("upgrade", ID_CYCLES))

    with scratch_database.engine.begin() as connection:
        assert price_history_id_sequence(connection) == ("public.price_history_id_seq", True, 2147483647, 1)
        # Nothing was rewritten or decompressed.
        assert stored_ticks(connection) == ticks and compressed_chunks(connection) == compressed
        # The last two ids before the wrap and the first two after it. Ids 1
        # and 2 already belong to older rows (at other timestamps), and the
        # second pair goes into a compressed chunk.
        connection.execute(text("ALTER SEQUENCE price_history_id_seq RESTART WITH 2147483646"))
        wrapped = connection.execute(text(
            'INSERT INTO price_history (asset_id, price_usd, "timestamp") VALUES '
            "(1, 5, now()), (2, 5, now()), "
            "(1, 6, now() - interval '20 days 1 second'), (2, 6, now() - interval '20 days 1 second') "
            'ON CONFLICT (asset_id, "timestamp") DO NOTHING RETURNING id'
        )).scalars().all()
    assert wrapped == [2147483646, 2147483647, 1, 2]

    succeeded(scratch_database.alembic("downgrade", BEFORE_ID_CYCLES))

    with scratch_database.engine.connect() as connection:
        assert price_history_id_sequence(connection)[1] is False
        assert len(stored_ticks(connection)) == 246

    succeeded(scratch_database.alembic("upgrade", "head"))
    with scratch_database.engine.connect() as connection:
        assert price_history_id_sequence(connection)[1] is True

    # The downgrade of a1c2b3d4e5f6 drops the hypertable with its sequence and
    # archives the ticks; coming back up restores them and must end with a
    # sequence that cycles again.
    succeeded(scratch_database.alembic("downgrade", "base"))
    succeeded(scratch_database.alembic("upgrade", "head"))

    with scratch_database.engine.begin() as connection:
        assert price_history_id_sequence(connection) == ("public.price_history_id_seq", True, 2147483647, 1)
        restored = stored_ticks(connection)
        assert len(restored) == 246 and set(ticks) <= set(restored)
        # The restored rows kept their ids, 2147483647 among them, and
        # f3a4b5c6d7e8 moved the new sequence up to it: the next tick wraps.
        assert connection.execute(text("SELECT max(id) FROM price_history")).scalar() == 2147483647
        next_id = connection.execute(text(
            'INSERT INTO price_history (asset_id, price_usd, "timestamp") '
            "VALUES (1, 7, now() + interval '1 minute') RETURNING id"
        )).scalar()
    assert next_id == 1
    drift = scratch_database.alembic("check")
    succeeded(drift)
    assert "No new upgrade operations detected" in drift.stdout + drift.stderr
