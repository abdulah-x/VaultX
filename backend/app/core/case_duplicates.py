"""
Operator tool for accounts that differ only by letter case.

    python -m core.case_duplicates                    # report only (the default)
    python -m core.case_duplicates --apply            # rename, then create the indexes
    python -m core.case_duplicates --show-values ...  # also print the names and addresses

(Run it where the application runs, e.g. `docker compose exec backend python -m
core.case_duplicates`; the import root is `backend/app`.)

Sign-up and login treat usernames and email addresses as case-insensitive, and
revision d1e2f3a4b5c6 makes that a database rule with the unique indexes
`uq_users_email_lower` / `uq_users_username_lower`. A database that already
held rows such as "Bob" and "bob" when that revision ran could not get them:
the migration logged a warning, kept the older non-unique index and left
uniqueness to the application. This tool finishes the job on such a database.

What `--apply` does, in one transaction, with writers to `users` held off:

1. For every group of accounts whose username (or email) is the same apart
   from case, one account keeps the value and every other one is renamed.
   The one that keeps it is the first by:
     a. has portfolio data (a trade, holding, transfer or stored exchange
        credentials): whoever uses the account is disturbed least;
     b. is active;  c. has a verified email;
     d. (emails only) is stored in lower case already: that is the row every
        lookup by email resolves to today, so nothing changes for it;
     e. the oldest account (lowest id), which is also how login breaks a tie.
2. A renamed username becomes `<name>_dup<id>`, a renamed email
   `<local>+dup<id>@<domain>`. Both are derived from the account's own id, so
   a rerun gives the same answer, and the "+" form still reaches the same
   mailbox at providers that support sub-addressing. Nothing else about the
   account changes: no account is deleted, deactivated, merged or signed out,
   and its password, sessions and data stay as they are. The owner signs in
   with the new username (or with an email/username that was not renamed).
3. Each rename is recorded in `audit_logs` (action `case_duplicate_renamed`,
   old and new value), which is what makes it reversible: to give a value back
   later, rename the account that holds it now and update the row by hand.
4. The unique indexes are created and the non-unique ones dropped, exactly as
   the migration would have done.

A group it cannot rename safely (a stored "email" with no "@", or one too long
for the suffix to fit the column) is reported and left alone; the index for
that column is then not created and the exit status is 1. Without `--apply`
nothing is written at all: the same plan is printed and the transaction is
rolled back.

Exit status: 0 when no duplicates are left and both indexes exist, 1 when
something is still to do (always the case for a report that found work),
2 for a usage error.
"""
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from core.audit import build_audit_entry
from core.validators import MAX_EMAIL_LENGTH, MAX_USERNAME_LENGTH
from database.models import User

AUDIT_ACTION = "case_duplicate_renamed"
# How long --apply waits for the users table before giving up.
LOCK_TIMEOUT = "30s"

# (column, unique index, the non-unique index it replaces, column width).
# The same names as revision d1e2f3a4b5c6 and database/models.py.
LOWER_INDEXES = (
    ("username", "uq_users_username_lower", "ix_users_username_lower", MAX_USERNAME_LENGTH),
    ("email", "uq_users_email_lower", "ix_users_email_lower", MAX_EMAIL_LENGTH),
)


@dataclass
class Member:
    id: int
    value: str
    has_data: bool
    is_active: bool
    is_verified: bool
    new_value: Optional[str] = None  # set on the accounts that are renamed

    @property
    def keeps_value(self) -> bool:
        return self.new_value is None


@dataclass
class Group:
    column: str
    members: List[Member]            # ranked: the first one keeps its value
    problem: Optional[str] = None    # why this group was left alone

    @property
    def keeper(self) -> Member:
        return self.members[0]


@dataclass
class Report:
    applied: bool
    groups: List[Group] = field(default_factory=list)
    renamed: int = 0
    # index name -> "present" | "created" | "missing" (duplicates remain, or a dry run)
    indexes: Dict[str, str] = field(default_factory=dict)

    @property
    def unresolved(self) -> List[Group]:
        return [group for group in self.groups if group.problem]

    @property
    def clean(self) -> bool:
        """Nothing left to do: no duplicates and both unique indexes in place."""
        done = all(state in ("present", "created") for state in self.indexes.values())
        return done and (not self.groups or (self.applied and not self.unresolved))


def _index_exists(db: Session, name: str) -> bool:
    return bool(db.execute(text("SELECT to_regclass(:name) IS NOT NULL"), {"name": name}).scalar())


def _duplicate_rows(db: Session, column: str) -> Dict[str, List[User]]:
    """lower(value) -> the accounts sharing it, for values held more than once.

    The grouping is PostgreSQL's lower(), the one the index uses, not Python's:
    the two disagree on a few non-ASCII letters."""
    key_of = {user_id: key for user_id, key in db.execute(text(
        f"""
        SELECT id, lower({column}) FROM users
        WHERE lower({column}) IN (
            SELECT lower({column}) FROM users GROUP BY lower({column}) HAVING count(*) > 1
        )
        """
    ))}
    if not key_of:
        return {}
    groups: Dict[str, List[User]] = {}
    for user in db.query(User).filter(User.id.in_(list(key_of))).order_by(User.id):
        groups.setdefault(key_of[user.id], []).append(user)
    return groups


def _users_with_data(db: Session, user_ids: List[int]) -> set:
    if not user_ids:
        return set()
    rows = db.execute(text(
        """
        SELECT u.id FROM users u
        WHERE u.id = ANY(:ids) AND (
            u.encrypted_api_key IS NOT NULL
            OR EXISTS (SELECT 1 FROM trades t WHERE t.user_id = u.id)
            OR EXISTS (SELECT 1 FROM holdings h WHERE h.user_id = u.id)
            OR EXISTS (SELECT 1 FROM transfers x WHERE x.user_id = u.id)
        )
        """
    ), {"ids": list(user_ids)})
    return {row[0] for row in rows}


def _taken(db: Session, column: str, candidate: str, assigned: set) -> bool:
    lowered = candidate.lower()
    if lowered in assigned:
        return True
    return db.execute(
        text(f"SELECT 1 FROM users WHERE lower({column}) = lower(:value) LIMIT 1"), {"value": candidate}
    ).first() is not None


def _new_username(db: Session, member: Member, assigned: set) -> str:
    attempt = 0
    while True:
        suffix = f"_dup{member.id}" + (f"_{attempt}" if attempt else "")
        candidate = member.value[:MAX_USERNAME_LENGTH - len(suffix)] + suffix
        if not _taken(db, "username", candidate, assigned):
            return candidate
        attempt += 1


def _new_email(db: Session, member: Member, assigned: set) -> Optional[str]:
    """`local+dup<id>@domain`, lower case as every email is written now; None
    when the stored value is not an address or the result would not fit."""
    local, at, domain = member.value.strip().lower().rpartition("@")
    if not at or not local or not domain:
        return None
    attempt = 0
    while True:
        candidate = f"{local}+dup{member.id}" + (f"-{attempt}" if attempt else "") + f"@{domain}"
        if len(candidate) > MAX_EMAIL_LENGTH:
            return None
        if not _taken(db, "email", candidate, assigned):
            return candidate
        attempt += 1


def _rank(column: str, member: Member):
    stored_lower = column == "email" and member.value == member.value.lower()
    return (not member.has_data, not member.is_active, not member.is_verified, not stored_lower, member.id)


def plan(db: Session) -> List[Group]:
    """Every group of case-duplicates with what would be done about it. Reads only."""
    groups: List[Group] = []
    for column, _unique, _plain, _width in LOWER_INDEXES:
        rows_by_value = _duplicate_rows(db, column)
        with_data = _users_with_data(db, [user.id for rows in rows_by_value.values() for user in rows])
        assigned: set = set()
        for key in sorted(rows_by_value):
            members = [
                Member(
                    id=user.id, value=getattr(user, column), has_data=user.id in with_data,
                    is_active=bool(user.is_active), is_verified=bool(user.is_verified),
                )
                for user in rows_by_value[key]
            ]
            members.sort(key=lambda member: _rank(column, member))
            group = Group(column=column, members=members)
            for member in members[1:]:
                if column == "username":
                    member.new_value = _new_username(db, member, assigned)
                else:
                    member.new_value = _new_email(db, member, assigned)
                    if member.new_value is None:
                        group.problem = (
                            f"the address of account {member.id} is not of the form local@domain, or "
                            f"is too long for a suffix to fit {MAX_EMAIL_LENGTH} characters; rename it by hand"
                        )
                        break
                assigned.add(member.new_value.lower())
            if group.problem:
                for member in members:
                    member.new_value = None
            groups.append(group)
    return groups


def run(db: Session, apply: bool = False) -> Report:
    """Report the case-duplicates and, with `apply`, rename them and create
    the unique indexes. One transaction; without `apply` it is rolled back."""
    report = Report(applied=apply)
    try:
        if apply:
            # Nobody may sign up or rename between the check and the index
            # build. Released by the commit (or rollback) below.
            # Replacing an index needs the table to itself for a moment; give
            # up rather than queue every other query behind a long transaction.
            db.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
            db.execute(text("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE"))
        report.groups = plan(db)
        unresolved_columns = {group.column for group in report.unresolved}

        if apply:
            for group in report.groups:
                if group.problem:
                    continue
                for member in group.members[1:]:
                    user = db.query(User).filter(User.id == member.id).one()
                    setattr(user, group.column, member.new_value)
                    db.add(build_audit_entry(
                        member.id, AUDIT_ACTION,
                        f"{group.column} renamed from '{member.value}' to '{member.new_value}': it differed "
                        f"only by letter case from that of account {group.keeper.id}",
                        entity_type="user", entity_id=member.id,
                    ))
                    report.renamed += 1
            db.flush()

        for column, unique_name, plain_name, _width in LOWER_INDEXES:
            if _index_exists(db, unique_name):
                report.indexes[unique_name] = "present"
                if apply:
                    db.execute(text(f"DROP INDEX IF EXISTS {plain_name}"))
                continue
            if not apply or column in unresolved_columns:
                report.indexes[unique_name] = "missing"
                continue
            db.execute(text(f"CREATE UNIQUE INDEX {unique_name} ON users (lower({column}))"))
            db.execute(text(f"DROP INDEX IF EXISTS {plain_name}"))
            report.indexes[unique_name] = "created"

        if apply:
            db.commit()
        else:
            db.rollback()
    except Exception:
        db.rollback()
        raise
    return report


# ── Printing ────────────────────────────────────────────────────────────────

def _masked(value: str) -> str:
    """Enough to recognise a value next to its account id, no more: 'b***'."""
    return (value[:1] + "***") if value else "***"


def format_report(report: Report, show_values: bool = False) -> List[str]:
    """The report as lines of text. Names and addresses are masked unless
    `show_values`; account ids are always shown (they identify nobody outside
    this database)."""
    shown = (lambda value: value) if show_values else _masked
    lines: List[str] = []
    if not report.groups:
        lines.append("No usernames or email addresses differ only by letter case.")
    for group in report.groups:
        lines.append(
            f"{group.column}: accounts {[member.id for member in group.members]} "
            f"hold the same value apart from letter case ({shown(group.keeper.value)})"
        )
        if group.problem:
            lines.append(f"  NOT resolved: {group.problem}")
            continue
        for member in group.members:
            facts = ", ".join([
                "has portfolio data" if member.has_data else "no portfolio data",
                "active" if member.is_active else "inactive",
                "verified" if member.is_verified else "unverified",
            ])
            if member.keeps_value:
                lines.append(f"  account {member.id} keeps it ({facts})")
            else:
                verb = "renamed to" if report.applied else "would be renamed to"
                lines.append(f"  account {member.id} {verb} {shown(member.new_value)} ({facts})")
    for name, state in report.indexes.items():
        lines.append(f"index {name}: {state}")
    if report.applied:
        lines.append(f"{report.renamed} account value(s) renamed; each is recorded in audit_logs ({AUDIT_ACTION}).")
        if report.renamed:
            lines.append(
                "Tell the owners of the renamed accounts: their password and data are unchanged, "
                "only the name they sign in with."
            )
    elif not report.clean:
        lines.append("Nothing was changed. Run again with --apply to do the above.")
    return lines


def _main(argv: List[str]) -> int:
    known = {"--apply", "--show-values"}
    if any(argument not in known for argument in argv) or len(set(argv)) != len(argv):
        print("usage: python -m core.case_duplicates [--apply] [--show-values]")
        return 2
    from database.connection import SessionLocal

    db = SessionLocal()
    try:
        report = run(db, apply="--apply" in argv)
    except OperationalError as e:
        if "lock timeout" not in str(e):
            raise
        print(
            f"Could not get the users table to itself within {LOCK_TIMEOUT}: another session is holding "
            "a transaction open on it. Nothing was changed; try again."
        )
        return 1
    finally:
        db.close()
    for line in format_report(report, show_values="--show-values" in argv):
        print(line)
    return 0 if report.clean else 1


if __name__ == "__main__":
    import sys

    raise SystemExit(_main(sys.argv[1:]))
