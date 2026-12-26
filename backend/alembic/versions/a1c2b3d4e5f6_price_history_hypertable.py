"""price_history hypertable

Revision ID: a1c2b3d4e5f6
Revises: 8eaa5ed99d23
Create Date: 2026-07-10 00:00:00.000000

`price_history` has been empty and unused since it was introduced in the
baseline migration (nothing in the codebase ever wrote to it). This revision
reshapes it from a daily-snapshot table (`snapshot_date`/`snapshot_type`)
into a real tick-level time-series table (`timestamp`) and converts it into
a TimescaleDB hypertable, which is the storage Phase 6's price-ingestion
pipeline writes into.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'a1c2b3d4e5f6'
down_revision = '8eaa5ed99d23'
branch_labels = None
depends_on = None


def _has_column(name: str) -> bool:
    columns = sa.inspect(op.get_bind()).get_columns('price_history')
    return any(column['name'] == name for column in columns)


def _has_constraint(name: str) -> bool:
    return op.get_bind().execute(
        sa.text(
            "SELECT 1 FROM pg_constraint "
            "WHERE conname = :name AND conrelid = to_regclass('price_history')"
        ),
        {'name': name},
    ).first() is not None


def upgrade() -> None:
    # Every step checks the current shape first: a database built from the
    # models (rather than by the previous revision) already has it.
    op.execute("CREATE EXTENSION IF NOT EXISTS timescaledb")

    # Drop the old daily-snapshot columns (table has zero rows, safe to reshape).
    op.execute("DROP INDEX IF EXISTS ix_price_history_snapshot_date")
    op.execute("ALTER TABLE price_history DROP COLUMN IF EXISTS snapshot_date")
    op.execute("ALTER TABLE price_history DROP COLUMN IF EXISTS snapshot_type")

    # Add the real event-time column that the ingestion pipeline will write.
    if not _has_column('timestamp'):
        op.add_column(
            'price_history',
            sa.Column('timestamp', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.alter_column('price_history', 'timestamp', server_default=None)

    # TimescaleDB requires the partitioning column to be part of every
    # unique/primary-key constraint, so replace the id-only PK with a
    # composite (id, timestamp) PK.
    primary_key = sa.inspect(op.get_bind()).get_pk_constraint('price_history')
    if primary_key['constrained_columns'] != ['id', 'timestamp']:
        if primary_key['name']:
            op.execute(f'ALTER TABLE price_history DROP CONSTRAINT "{primary_key["name"]}"')
        op.execute("ALTER TABLE price_history ADD PRIMARY KEY (id, timestamp)")

    # The unique constraint a later revision replaces this index with covers
    # the same columns, so the index is not wanted next to it.
    if not _has_constraint('uq_price_history_asset_timestamp'):
        op.execute(
            'CREATE INDEX IF NOT EXISTS ix_price_history_asset_timestamp '
            'ON price_history (asset_id, "timestamp")'
        )

    # Convert to a hypertable — not a native Alembic op, needs raw SQL.
    op.execute(
        "SELECT create_hypertable('price_history', 'timestamp', if_not_exists => TRUE, migrate_data => TRUE)"
    )


TICK_ARCHIVE_TABLE = 'price_history_ticks_archive'


def _has_table(name: str) -> bool:
    return op.get_bind().execute(
        sa.text("SELECT to_regclass(:name) IS NOT NULL"), {'name': name}
    ).scalar()


def downgrade() -> None:
    """Back to the baseline's daily-snapshot table.

    TimescaleDB has no operation that turns a hypertable back into a plain
    table, and the partitioning column cannot be dropped from one, so the
    hypertable is dropped and the baseline table is created again in its place.

    What happens to the rows: every tick is first copied, unchanged, into the
    plain table `price_history_ticks_archive`. The recreated `price_history` is
    left EMPTY on purpose. The baseline shape has only a date per row, and this
    revision's upgrade() gives every existing row the same `timestamp`
    (now()), so rows put back here would stop a later re-upgrade at the unique
    (asset_id, timestamp) constraint.

    Upgrading again moves the archived ticks back into the hypertable and drops
    the archive (revision f3a4b5c6d7e8). Until then the archive is the only
    copy of the price history: do not drop it by hand.

    What a downgrade through this revision loses for good: nothing in the
    rows. Gone are the chunk layout and the `price_history_id_seq` position
    (reset from the restored rows on re-upgrade). Nothing reads the archive, so
    the application has no price history while the database is at the baseline.
    """
    if not _has_table('price_history'):
        return

    has_timestamp = _has_column('timestamp')
    if has_timestamp:
        if not _has_table(TICK_ARCHIVE_TABLE):
            op.execute(
                f"""
                CREATE TABLE {TICK_ARCHIVE_TABLE} (
                    id INTEGER NOT NULL,
                    asset_id INTEGER NOT NULL,
                    price_usd NUMERIC(20, 8) NOT NULL,
                    volume_24h INTEGER,
                    "timestamp" TIMESTAMP WITH TIME ZONE NOT NULL,
                    created_at TIMESTAMP WITHOUT TIME ZONE
                )
                """
            )
        # Decompresses on the fly if an earlier downgrade step was skipped.
        op.execute(
            f"""
            INSERT INTO {TICK_ARCHIVE_TABLE} (id, asset_id, price_usd, volume_24h, "timestamp", created_at)
            SELECT id, asset_id, price_usd, volume_24h, "timestamp", created_at
            FROM price_history
            """
        )
        # An archive made for a table that turned out to be empty is noise.
        if op.get_bind().execute(sa.text(f"SELECT NOT EXISTS (SELECT 1 FROM {TICK_ARCHIVE_TABLE})")).scalar():
            op.execute(f"DROP TABLE {TICK_ARCHIVE_TABLE}")
    elif _has_column('snapshot_date'):
        # Already in the baseline shape.
        return

    # Drops the hypertable with its chunks, indexes and id sequence. A
    # continuous aggregate still defined on it (revision c9d0e1f2a3b4 was not
    # downgraded first) makes this fail instead of being dropped silently.
    op.execute("DROP TABLE price_history")

    op.create_table(
        'price_history',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('asset_id', sa.Integer(), nullable=False),
        sa.Column('price_usd', sa.DECIMAL(precision=20, scale=8), nullable=False),
        sa.Column('volume_24h', sa.Integer(), nullable=True),
        sa.Column('snapshot_date', sa.Date(), nullable=False),
        sa.Column('snapshot_type', sa.String(length=20), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_price_history_asset_id', 'price_history', ['asset_id'], unique=False)
    op.create_index('ix_price_history_snapshot_date', 'price_history', ['snapshot_date'], unique=False)
