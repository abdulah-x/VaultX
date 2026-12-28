"""The operator tool for accounts that differ only by letter case
(`python -m core.case_duplicates`).

The test database has the unique lower() indexes, like every database migrated
from empty. The `legacy_database` fixture puts it into the state revision
d1e2f3a4b5c6 leaves behind when it finds such accounts (non-unique indexes
only), and puts the unique indexes back afterwards whatever the test did.
"""
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from core import case_duplicates
from database.connection import engine
from database.models import AuditLog, User

from tests import support
from tests.conftest import TEST_DATABASE_NAME

UNIQUE = ["uq_users_username_lower", "uq_users_email_lower"]
PLAIN = ["ix_users_username_lower", "ix_users_email_lower"]


def index_definitions() -> dict:
    with engine.connect() as connection:
        rows = connection.execute(text(
            "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'users' AND indexname LIKE '%\\_lower'"
        )).fetchall()
    return {name: definition for name, definition in rows}


def _set_indexes(unique: bool) -> None:
    with engine.begin() as connection:
        assert connection.execute(text("SELECT current_database()")).scalar() == TEST_DATABASE_NAME
        connection.execute(text("SET LOCAL lock_timeout = '15s'"))
        for column, unique_name, plain_name, _width in case_duplicates.LOWER_INDEXES:
            if unique:
                connection.execute(text(f"CREATE UNIQUE INDEX IF NOT EXISTS {unique_name} ON users (lower({column}))"))
                connection.execute(text(f"DROP INDEX IF EXISTS {plain_name}"))
            else:
                connection.execute(text(f"DROP INDEX IF EXISTS {unique_name}"))
                connection.execute(text(f"CREATE INDEX IF NOT EXISTS {plain_name} ON users (lower({column}))"))


@pytest.fixture
def legacy_database(db):
    """No unique lower() indexes, so accounts differing only by case can exist."""
    _set_indexes(unique=False)
    yield
    db.rollback()
    with engine.begin() as connection:
        connection.execute(text("SET LOCAL lock_timeout = '15s'"))
        connection.execute(text("TRUNCATE TABLE users RESTART IDENTITY CASCADE"))  # the duplicates must go first
    _set_indexes(unique=True)
    assert sorted(index_definitions()) == sorted(UNIQUE)


@pytest.fixture
def make_user(make_user, db):
    """conftest's `make_user`, leaving no transaction open on `users`: the
    tool's index swap needs the table to itself for a moment."""
    def _make(**overrides):
        account = make_user(**overrides)
        db.rollback()
        return account

    return _make


def users(db) -> dict:
    """id -> (username, email)."""
    db.expire_all()
    found = {row.id: (row.username, row.email) for row in db.query(User).order_by(User.id)}
    db.rollback()  # an open transaction here would hold up the tool's index swap
    return found


def audit(db) -> list:
    db.expire_all()
    rows = db.query(AuditLog).filter(AuditLog.action_type == case_duplicates.AUDIT_ACTION).order_by(AuditLog.id)
    found = [(row.user_id, row.entity_id, row.action_description) for row in rows]
    db.rollback()
    return found


def cli(capsys, *arguments):
    status = case_duplicates._main(list(arguments))
    return status, capsys.readouterr().out


# ── A database that needs nothing ───────────────────────────────────────────

def test_a_clean_database_needs_nothing(db, make_user, capsys):
    make_user(username="alice", email="alice@example.com")
    make_user(username="bob", email="bob@example.com")
    before = users(db)

    status, output = cli(capsys, "--apply")

    assert status == 0
    assert output.splitlines() == [
        "No usernames or email addresses differ only by letter case.",
        "index uq_users_username_lower: present",
        "index uq_users_email_lower: present",
        "0 account value(s) renamed; each is recorded in audit_logs (case_duplicate_renamed).",
    ]
    assert users(db) == before and audit(db) == []


def test_missing_indexes_on_a_clean_database_are_reported_then_created(db, legacy_database, make_user, capsys):
    make_user(username="alice", email="alice@example.com")

    status, output = cli(capsys)
    assert status == 1  # something is still to do
    assert output.splitlines() == [
        "No usernames or email addresses differ only by letter case.",
        "index uq_users_username_lower: missing",
        "index uq_users_email_lower: missing",
        "Nothing was changed. Run again with --apply to do the above.",
    ]
    assert sorted(index_definitions()) == sorted(PLAIN)

    status, output = cli(capsys, "--apply")
    assert status == 0
    assert "index uq_users_username_lower: created" in output and "index uq_users_email_lower: created" in output
    assert sorted(index_definitions()) == sorted(UNIQUE)


def test_anything_but_the_two_flags_is_a_usage_error(db, capsys):
    for arguments in (["--force"], ["--apply", "--apply"], ["resolve"]):
        status, output = cli(capsys, *arguments)
        assert status == 2 and output.startswith("usage: python -m core.case_duplicates")


# ── The report (the default) ────────────────────────────────────────────────

def test_the_default_is_a_report_that_changes_nothing(db, legacy_database, make_user, capsys):
    bob = make_user(username="Bob", email="bob.one@example.com")
    bob2 = make_user(username="bob", email="bob.two@example.com")
    carol = make_user(username="carol", email="Carol@Example.com")
    carol2 = make_user(username="carol2", email="carol@example.com")
    make_user(username="dave", email="dave@example.com")
    before = users(db)

    status, output = cli(capsys)

    assert status == 1
    assert output.splitlines() == [
        f"username: accounts [{bob.id}, {bob2.id}] hold the same value apart from letter case (B***)",
        f"  account {bob.id} keeps it (no portfolio data, active, verified)",
        f"  account {bob2.id} would be renamed to b*** (no portfolio data, active, verified)",
        f"email: accounts [{carol2.id}, {carol.id}] hold the same value apart from letter case (c***)",
        f"  account {carol2.id} keeps it (no portfolio data, active, verified)",
        f"  account {carol.id} would be renamed to c*** (no portfolio data, active, verified)",
        "index uq_users_username_lower: missing",
        "index uq_users_email_lower: missing",
        "Nothing was changed. Run again with --apply to do the above.",
    ]
    # No name or address is printed unless asked for.
    for value in ("Bob", "bob.one", "example.com", "Carol", "carol", "dave"):
        assert value not in output
    assert users(db) == before and audit(db) == []
    assert sorted(index_definitions()) == sorted(PLAIN)

    status, output = cli(capsys, "--show-values")

    assert status == 1
    assert f"  account {bob2.id} would be renamed to bob_dup{bob2.id} (no portfolio data, active, verified)" in output
    assert f"  account {carol.id} would be renamed to carol+dup{carol.id}@example.com (no portfolio data, active, verified)" in output
    assert "dave" not in output  # an account that is not part of any group is never mentioned
    assert users(db) == before and audit(db) == []


# ── Resolving ───────────────────────────────────────────────────────────────

def test_apply_renames_the_other_accounts_and_creates_the_indexes(client, db, legacy_database, make_user, capsys):
    bob = make_user(username="Bob", email="bob.one@example.com")
    bob2 = make_user(username="bob", email="bob.two@example.com")
    carol = make_user(username="carol", email="Carol@Example.com")
    carol2 = make_user(username="carol2", email="carol@example.com")
    dave = make_user(username="dave", email="dave@example.com")
    hashes = {row.id: row.hashed_password for row in db.query(User)}
    db.rollback()

    status, output = cli(capsys, "--apply", "--show-values")

    assert status == 0
    assert output.splitlines() == [
        f"username: accounts [{bob.id}, {bob2.id}] hold the same value apart from letter case (Bob)",
        f"  account {bob.id} keeps it (no portfolio data, active, verified)",
        f"  account {bob2.id} renamed to bob_dup{bob2.id} (no portfolio data, active, verified)",
        f"email: accounts [{carol2.id}, {carol.id}] hold the same value apart from letter case (carol@example.com)",
        f"  account {carol2.id} keeps it (no portfolio data, active, verified)",
        f"  account {carol.id} renamed to carol+dup{carol.id}@example.com (no portfolio data, active, verified)",
        "index uq_users_username_lower: created",
        "index uq_users_email_lower: created",
        "2 account value(s) renamed; each is recorded in audit_logs (case_duplicate_renamed).",
        "Tell the owners of the renamed accounts: their password and data are unchanged, only the name they sign in with.",
    ]
    assert users(db) == {
        bob.id: ("Bob", "bob.one@example.com"),                    # the oldest keeps the username
        bob2.id: (f"bob_dup{bob2.id}", "bob.two@example.com"),
        carol.id: ("carol", f"carol+dup{carol.id}@example.com"),   # the address stored in lower case keeps it
        carol2.id: ("carol2", "carol@example.com"),
        dave.id: ("dave", "dave@example.com"),
    }
    assert audit(db) == [
        (bob2.id, bob2.id, f"username renamed from 'bob' to 'bob_dup{bob2.id}': it differed only by letter case "
                           f"from that of account {bob.id}"),
        (carol.id, carol.id, f"email renamed from 'Carol@Example.com' to 'carol+dup{carol.id}@example.com': it "
                             f"differed only by letter case from that of account {carol2.id}"),
    ]
    # Nothing else about any account changed: nobody deleted, deactivated or given a new password.
    db.expire_all()
    rows = db.query(User).order_by(User.id).all()
    assert len(rows) == 5 and all(row.is_active and row.is_verified for row in rows)
    assert {row.id: row.hashed_password for row in rows} == hashes

    definitions = index_definitions()
    assert sorted(definitions) == sorted(UNIQUE)
    assert definitions["uq_users_username_lower"].startswith("CREATE UNIQUE INDEX uq_users_username_lower ON")
    assert "lower((username)::text)" in definitions["uq_users_username_lower"]
    assert "lower((email)::text)" in definitions["uq_users_email_lower"]

    # The renamed owner signs in with the new name and the old password; the other with the old name.
    renamed = support.Account(bob2.id, f"bob_dup{bob2.id}", bob2.email)
    assert support.login(client, renamed).json()["user"]["id"] == bob2.id
    assert support.login(client, bob).json()["user"]["id"] == bob.id
    assert support.login(client, bob, identifier="bob").json()["user"]["id"] == bob.id  # any case: one account now
    assert support.login(client, carol, identifier="carol@example.com").json()["user"]["id"] == carol2.id
    assert support.login(client, carol, identifier=f"carol+dup{carol.id}@example.com").json()["user"]["id"] == carol.id


def test_the_database_then_refuses_a_new_case_duplicate(db, legacy_database, make_user):
    make_user(username="Bob", email="bob.one@example.com")
    make_user(username="bob", email="bob.two@example.com")

    assert case_duplicates.run(db, apply=True).clean

    with pytest.raises(IntegrityError, match="uq_users_username_lower"):
        make_user(username="BOB", email="bob.three@example.com")
    db.rollback()
    with pytest.raises(IntegrityError, match="uq_users_email_lower"):
        make_user(username="bobby", email="Bob.One@example.com")
    db.rollback()


def test_applying_twice_changes_nothing_the_second_time(db, legacy_database, make_user, capsys):
    make_user(username="Bob", email="bob.one@example.com")
    make_user(username="bob", email="BOB.ONE@example.com")

    first, _ = cli(capsys, "--apply")
    after_first, audit_after_first = users(db), audit(db)
    second, output = cli(capsys, "--apply")
    third, report = cli(capsys)  # and a report afterwards has nothing to say

    assert (first, second, third) == (0, 0, 0)
    assert len(audit_after_first) == 2
    assert users(db) == after_first and audit(db) == audit_after_first
    assert output.splitlines() == [
        "No usernames or email addresses differ only by letter case.",
        "index uq_users_username_lower: present",
        "index uq_users_email_lower: present",
        "0 account value(s) renamed; each is recorded in audit_logs (case_duplicate_renamed).",
    ]
    assert report.splitlines() == output.splitlines()[:3]
    assert sorted(index_definitions()) == sorted(UNIQUE)


def test_a_dry_run_and_the_run_after_it_agree(db, legacy_database, make_user):
    make_user(username="Bob", email="x1@example.com")
    make_user(username="BOB", email="x2@example.com")
    make_user(username="bob", email="x3@example.com")

    planned = {
        member.id: member.new_value
        for group in case_duplicates.run(db, apply=False).groups for member in group.members
    }
    done = {
        member.id: member.new_value
        for group in case_duplicates.run(db, apply=True).groups for member in group.members
    }

    assert planned == done == {1: None, 2: "BOB_dup2", 3: "bob_dup3"}  # derived from the id: the same every time
    assert [name for name, _email in users(db).values()] == ["Bob", "BOB_dup2", "bob_dup3"]


# ── Who keeps the value ─────────────────────────────────────────────────────

def test_the_account_with_portfolio_data_keeps_the_name(db, legacy_database, make_user):
    empty = make_user(username="Erin", email="erin.one@example.com")
    used = make_user(username="erin", email="erin.two@example.com")
    support.holding(db, used, "BTC", "1", "50000")
    older = make_user(username="Frank", email="frank.one@example.com")
    connected = make_user(username="frank", email="frank.two@example.com", encrypted_api_key="ciphertext",
                          encrypted_api_secret="ciphertext")
    trader = make_user(username="GRACE", email="grace.one@example.com")
    trader2 = make_user(username="grace", email="grace.two@example.com")
    support.exchange_trade(db, trader, "BTCUSDT", "BTC", "USDT", "BUY", "1", "50000", support.days_ago(3))
    support.exchange_transfer(db, trader2, "BTC", "deposit", "1", support.days_ago(2))

    report = case_duplicates.run(db, apply=True)

    assert report.clean and report.renamed == 3
    names = {user_id: name for user_id, (name, _email) in users(db).items()}
    assert names == {
        empty.id: f"Erin_dup{empty.id}", used.id: "erin",              # the newer one has holdings
        older.id: f"Frank_dup{older.id}", connected.id: "frank",       # ... or a connected exchange account
        trader.id: "GRACE", trader2.id: f"grace_dup{trader2.id}",      # both have data: the oldest
    }
    assert db.query(User).count() == 6


def test_active_and_verified_accounts_come_before_the_oldest(db, legacy_database, make_user):
    disabled = make_user(username="Heidi", email="heidi.one@example.com", is_active=False)
    active = make_user(username="heidi", email="heidi.two@example.com")
    unverified = make_user(username="Ivan", email="ivan.one@example.com", is_verified=False)
    verified = make_user(username="ivan", email="ivan.two@example.com")
    # Data outranks both: a disabled account that holds a portfolio keeps its name.
    disabled_with_data = make_user(username="Judy", email="judy.one@example.com", is_active=False)
    support.holding(db, disabled_with_data, "ETH", "2", "3000")
    newcomer = make_user(username="judy", email="judy.two@example.com")

    assert case_duplicates.run(db, apply=True).clean

    names = {user_id: name for user_id, (name, _email) in users(db).items()}
    assert names == {
        disabled.id: f"Heidi_dup{disabled.id}", active.id: "heidi",
        unverified.id: f"Ivan_dup{unverified.id}", verified.id: "ivan",
        disabled_with_data.id: "Judy", newcomer.id: f"judy_dup{newcomer.id}",
    }
    db.expire_all()
    # ... and nobody's state was touched.
    assert db.get(User, disabled.id).is_active is False and db.get(User, unverified.id).is_verified is False


def test_without_a_lower_case_address_the_oldest_keeps_the_email(db, legacy_database, make_user):
    first = make_user(username="kim1", email="Kim@Example.com")
    second = make_user(username="kim2", email="KIM@EXAMPLE.COM")

    assert case_duplicates.run(db, apply=True).clean

    assert users(db) == {
        first.id: ("kim1", "Kim@Example.com"),
        second.id: ("kim2", f"kim+dup{second.id}@example.com"),  # written in lower case, as every email is now
    }


# ── Awkward values ──────────────────────────────────────────────────────────

def test_a_new_name_that_is_taken_or_too_long_is_adjusted(db, legacy_database, make_user):
    long_name = "a" * 50
    make_user(username="Bob", email="b1@example.com")
    make_user(username="bob", email="b2@example.com")
    make_user(username="BOB_DUP2", email="b3@example.com")      # somebody already has the name it would get
    make_user(username=long_name, email="l1@example.com")       # 50 characters: the column's width
    make_user(username=long_name.upper(), email="l2@example.com")

    assert case_duplicates.run(db, apply=True).clean

    names = [name for name, _email in users(db).values()]
    assert names == ["Bob", "bob_dup2_1", "BOB_DUP2", long_name, "A" * 45 + "_dup5"]
    assert all(len(name) <= 50 for name in names)


def test_an_email_that_cannot_take_the_suffix_is_left_alone_and_reported(db, legacy_database, make_user, capsys):
    long_email = "l" * 88 + "@example.com"  # 100 characters: the column's width
    assert len(long_email) == 100
    first = make_user(username="long1", email=long_email)
    second = make_user(username="long2", email=long_email.upper())
    make_user(username="Bob", email="b1@example.com")
    make_user(username="bob", email="b2@example.com")
    before = users(db)

    status, output = cli(capsys, "--apply")

    assert status == 1  # not finished
    lines = output.splitlines()
    assert f"email: accounts [{first.id}, {second.id}] hold the same value apart from letter case (l***)" in lines
    assert (
        f"  NOT resolved: the address of account {second.id} is not of the form local@domain, or is too long "
        "for a suffix to fit 100 characters; rename it by hand"
    ) in lines
    assert "index uq_users_username_lower: created" in lines and "index uq_users_email_lower: missing" in lines
    assert "1 account value(s) renamed; each is recorded in audit_logs (case_duplicate_renamed)." in lines
    after = users(db)
    assert after[first.id] == before[first.id] and after[second.id] == before[second.id]  # both untouched
    assert after[4] == ("bob_dup4", "b2@example.com")  # the other column's group was still resolved
    assert sorted(index_definitions()) == ["ix_users_email_lower", "uq_users_username_lower"]

    # Once the operator has renamed it by hand, the next run finishes the job.
    db.query(User).filter(User.id == second.id).update({"email": "long2@example.com"})
    db.commit()
    status, output = cli(capsys, "--apply")
    assert status == 0 and "index uq_users_email_lower: created" in output
    assert sorted(index_definitions()) == sorted(UNIQUE)


def test_one_account_can_be_renamed_in_both_columns(db, legacy_database, make_user):
    make_user(username="Bob", email="bob@example.com")
    make_user(username="bob", email="Bob@example.com")

    report = case_duplicates.run(db, apply=True)

    assert report.clean and report.renamed == 2
    assert users(db) == {1: ("Bob", "bob@example.com"), 2: ("bob_dup2", "bob+dup2@example.com")}
    assert [user_id for user_id, _entity, _text in audit(db)] == [2, 2]


def test_a_failure_part_way_leaves_everything_as_it_was(db, legacy_database, make_user, monkeypatch):
    make_user(username="Bob", email="b1@example.com")
    make_user(username="bob", email="b2@example.com")
    before = users(db)

    def broken(*args, **kwargs):
        raise RuntimeError("could not check the index")

    monkeypatch.setattr(case_duplicates, "_index_exists", broken)  # after the renames, before the indexes
    with pytest.raises(RuntimeError):
        case_duplicates.run(db, apply=True)

    assert users(db) == before and audit(db) == []
    assert sorted(index_definitions()) == sorted(PLAIN)


def test_apply_gives_up_when_the_table_is_busy(db, legacy_database, make_user, capsys, monkeypatch):
    make_user(username="Bob", email="b1@example.com")
    make_user(username="bob", email="b2@example.com")
    monkeypatch.setattr(case_duplicates, "LOCK_TIMEOUT", "300ms")
    assert db.query(User).count() == 2  # this session now has a transaction open on the table

    status, output = cli(capsys, "--apply")

    assert status == 1
    assert output.startswith("Could not get the users table to itself within 300ms")
    db.rollback()
    assert [name for name, _email in users(db).values()] == ["Bob", "bob"] and audit(db) == []
    assert sorted(index_definitions()) == sorted(PLAIN)


def test_the_tool_runs_as_a_module(db, make_user):
    """`python -m core.case_duplicates`, as an operator runs it (a report: it only reads)."""
    import os
    import subprocess
    import sys

    from tests.conftest import APP_DIR

    make_user(username="alice", email="alice@example.com")
    result = subprocess.run(
        [sys.executable, "-m", "core.case_duplicates"],
        cwd=str(APP_DIR), env=dict(os.environ, PYTHONPATH=str(APP_DIR)), capture_output=True, text=True, timeout=120,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-3:] == [
        "No usernames or email addresses differ only by letter case.",
        "index uq_users_username_lower: present",
        "index uq_users_email_lower: present",
    ]
