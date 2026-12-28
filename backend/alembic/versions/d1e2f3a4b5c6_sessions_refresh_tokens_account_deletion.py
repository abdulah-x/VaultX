"""refresh-token sessions, unverified-address marker, deletable users, unique lower(email/username)

Revision ID: d1e2f3a4b5c6
Revises: c9d0e1f2a3b4
Create Date: 2026-12-26 00:00:00.000000

Four changes for the auth work. Every statement is a no-op where its object
already exists, so the revision can be re-run.

1. `user_sessions` becomes the record of a refresh-token session
   (core/auth.py): the hash of the current refresh token and of the one it
   replaced, when it was last rotated and used and from where, and when and
   why it was revoked. Rows written before this revision have no token hash;
   they were never read by anything and expire within the hour.

2. `email_verification_waivers`: one row per account that was activated
   without proving it owns its address, because the server could not send a
   verification email (services/email_service.py). A table of its own rather
   than a column on `users`, so the row every request loads is untouched.

3. `audit_logs.user_id` gets ON DELETE SET NULL. It had no delete rule, which
   made any user with an audit row (every user: registration writes one)
   impossible to delete. The audit rows stay, de-linked.

4. UNIQUE indexes on lower(email) and lower(username), replacing the plain
   ix_users_email_lower / ix_users_username_lower. The application has
   treated both as case-insensitively unique for a while, but only in code,
   so two concurrent sign-ups could still slip through. If the table already
   holds rows that differ only by case the unique index cannot be built: that
   column is then SKIPPED with a warning (and keeps its non-unique index)
   instead of failing the upgrade. The warning lists the accounts and the two
   statements to run by hand once they have been merged or renamed.
"""
import logging

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'd1e2f3a4b5c6'
down_revision = 'c9d0e1f2a3b4'
branch_labels = None
depends_on = None

logger = logging.getLogger('alembic.runtime.migration')

# (name, type)
SESSION_COLUMNS = (
    ('refresh_token_hash', 'VARCHAR(64)'),
    ('previous_token_hash', 'VARCHAR(64)'),
    ('rotated_at', 'TIMESTAMP'),
    ('last_ip_address', 'VARCHAR(45)'),
    ('last_used_at', 'TIMESTAMP'),
    ('revoked_at', 'TIMESTAMP'),
    ('revoked_reason', 'VARCHAR(40)'),
)

WAIVER_TABLE = 'email_verification_waivers'
AUDIT_FK = 'audit_logs_user_id_fkey'

# (column, unique index, the non-unique index it replaces)
LOWER_INDEXES = (
    ('email', 'uq_users_email_lower', 'ix_users_email_lower'),
    ('username', 'uq_users_username_lower', 'ix_users_username_lower'),
)


def _audit_user_fks():
    """(constraint name, delete action) of every FK from audit_logs.user_id to users."""
    return op.get_bind().execute(sa.text(
        """
        SELECT c.conname, c.confdeltype
        FROM pg_constraint c
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
        WHERE c.contype = 'f'
          AND c.conrelid = to_regclass('audit_logs')
          AND c.confrelid = to_regclass('users')
          AND a.attname = 'user_id'
        """
    )).fetchall()


def _replace_audit_fk(on_delete: str, wanted_action: str) -> None:
    existing = _audit_user_fks()
    if len(existing) == 1 and existing[0][1] == wanted_action:
        return
    for name, _action in existing:
        op.execute(f'ALTER TABLE audit_logs DROP CONSTRAINT "{name}"')
    op.execute(
        f'ALTER TABLE audit_logs ADD CONSTRAINT {AUDIT_FK} '
        f'FOREIGN KEY (user_id) REFERENCES users (id){on_delete}'
    )


def _index_exists(name: str) -> bool:
    return op.get_bind().execute(
        sa.text("SELECT to_regclass(:name) IS NOT NULL"), {'name': name}
    ).scalar()


def _case_duplicates(column: str):
    return op.get_bind().execute(sa.text(
        f"""
        SELECT lower({column}) AS value, count(*) AS n, array_agg(id ORDER BY id) AS ids
        FROM users
        GROUP BY lower({column})
        HAVING count(*) > 1
        ORDER BY 1
        """
    )).fetchall()


def upgrade() -> None:
    for name, column_type in SESSION_COLUMNS:
        op.execute(f'ALTER TABLE user_sessions ADD COLUMN IF NOT EXISTS {name} {column_type}')

    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {WAIVER_TABLE} (
            user_id INTEGER PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
            reason VARCHAR(30) NOT NULL,
            created_at TIMESTAMP DEFAULT now()
        )
        """
    )

    _replace_audit_fk(' ON DELETE SET NULL', 'n')

    for column, unique_name, plain_name in LOWER_INDEXES:
        if _index_exists(unique_name):
            op.execute(f'DROP INDEX IF EXISTS {plain_name}')
            continue
        # Writers are held off between the check and the index build, so the
        # answer cannot go stale in between. Released when the migration commits.
        op.execute('LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE')
        duplicates = _case_duplicates(column)
        if duplicates:
            listing = '; '.join(f'ids {list(ids)} ({n} rows)' for _value, n, ids in duplicates[:20])
            message = (
                f'NOT creating the unique index {unique_name}: users.{column} has '
                f'{len(duplicates)} value(s) that differ only by letter case: {listing}. '
                f'The non-unique {plain_name} stays in place and case-insensitive uniqueness '
                f'of users.{column} is still enforced by the application only. '
                f'`python -m core.case_duplicates` reports those accounts and, with --apply, '
                f'renames all but one of each group and creates the index. Or merge or rename '
                f'them by hand, then run: '
                f'CREATE UNIQUE INDEX {unique_name} ON users (lower({column})); '
                f'DROP INDEX {plain_name};'
            )
            if logger.isEnabledFor(logging.WARNING):
                logger.warning(message)
            else:
                print(f'WARNING: {message}')
            op.execute(f'CREATE INDEX IF NOT EXISTS {plain_name} ON users (lower({column}))')
            continue
        op.execute(f'CREATE UNIQUE INDEX IF NOT EXISTS {unique_name} ON users (lower({column}))')
        op.execute(f'DROP INDEX IF EXISTS {plain_name}')


def downgrade() -> None:
    for column, unique_name, plain_name in LOWER_INDEXES:
        op.execute(f'CREATE INDEX IF NOT EXISTS {plain_name} ON users (lower({column}))')
        op.execute(f'DROP INDEX IF EXISTS {unique_name}')

    # Back to a foreign key without a delete rule, as c9d0e1f2a3b4 expects.
    _replace_audit_fk('', 'a')

    op.execute(f'DROP TABLE IF EXISTS {WAIVER_TABLE}')

    for name, _column_type in reversed(SESSION_COLUMNS):
        op.execute(f'ALTER TABLE user_sessions DROP COLUMN IF EXISTS {name}')
