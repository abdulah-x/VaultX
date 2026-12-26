"""drop schema nothing uses; put archived ticks back after a downgrade

Revision ID: f3a4b5c6d7e8
Revises: e2f3a4b5c6d7
Create Date: 2026-12-26 00:00:00.000000

1. `performance_metrics` has existed since the baseline and no code has ever
   written or read a row of it (the "performance_metrics" key in the P&L
   responses is computed per request and is unrelated). The table and its model
   are removed. It is dropped whatever it holds; nothing in the application
   could have put a row there.

2. `assets.logo_url` and `assets.decimals` are never read or written either:
   `decimals` only ever received the ORM default (8) and `logo_url` is NULL in
   every row. Both are nullable columns that are cheap to add back the day a
   feature needs them.

   Deliberately kept: `current_prices.price_btc`, `price_change_24h`,
   `price_change_percentage_24h` and `volume_24h`. They are unused today, but
   they are what a 24h-statistics feed would fill, and dropping and re-adding
   columns on a table the stream writer upserts every second is not worth it.

3. Housekeeping for a downgrade: reverting a1c2b3d4e5f6 moves every tick out of
   the hypertable into the plain table `price_history_ticks_archive` (see that
   revision's downgrade). When the database is upgraded again, this revision
   moves them back and drops the archive, so `upgrade -> downgrade base ->
   upgrade` keeps the price history. On a database that was never downgraded
   the archive does not exist and this step does nothing.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'f3a4b5c6d7e8'
down_revision = 'e2f3a4b5c6d7'
branch_labels = None
depends_on = None

TICK_ARCHIVE_TABLE = 'price_history_ticks_archive'

DROPPED_ASSET_COLUMNS = (
    ('logo_url', 'TEXT'),
    ('decimals', 'INTEGER'),
)


def _has_table(name: str) -> bool:
    return op.get_bind().execute(
        sa.text("SELECT to_regclass(:name) IS NOT NULL"), {'name': name}
    ).scalar()


def _restore_archived_ticks() -> None:
    if not _has_table(TICK_ARCHIVE_TABLE):
        return
    # ON CONFLICT DO NOTHING against uq_price_history_asset_timestamp: a tick
    # that was written again since the downgrade wins over its archived copy,
    # and running this twice cannot duplicate anything. Rows whose asset was
    # deleted in the meantime have nowhere to go (the hypertable's foreign key
    # would refuse them) and are left out.
    op.execute(
        f"""
        INSERT INTO price_history (id, asset_id, price_usd, volume_24h, "timestamp", created_at)
        SELECT a.id, a.asset_id, a.price_usd, a.volume_24h, a."timestamp", a.created_at
        FROM {TICK_ARCHIVE_TABLE} a
        WHERE EXISTS (SELECT 1 FROM assets s WHERE s.id = a.asset_id)
        ORDER BY a."timestamp"
        ON CONFLICT DO NOTHING
        """
    )
    # The rows came back with their original ids; new ticks must not reuse them.
    op.execute(
        """
        SELECT setval(
            pg_get_serial_sequence('price_history', 'id'),
            GREATEST((SELECT max(id) FROM price_history), 1)
        )
        WHERE pg_get_serial_sequence('price_history', 'id') IS NOT NULL
        """
    )
    op.execute(f"DROP TABLE {TICK_ARCHIVE_TABLE}")


def upgrade() -> None:
    op.execute("DROP TABLE IF EXISTS performance_metrics")

    for name, _column_type in DROPPED_ASSET_COLUMNS:
        op.execute(f"ALTER TABLE assets DROP COLUMN IF EXISTS {name}")

    _restore_archived_ticks()


def downgrade() -> None:
    # The ticks stay in the hypertable: the archive is only ever produced by
    # the downgrade of a1c2b3d4e5f6.
    for name, column_type in DROPPED_ASSET_COLUMNS:
        op.execute(f"ALTER TABLE assets ADD COLUMN IF NOT EXISTS {name} {column_type}")
    # The only value the column ever held (the old ORM default).
    op.execute("UPDATE assets SET decimals = 8 WHERE decimals IS NULL")

    # As the previous revision leaves it: without ix_performance_metrics_id,
    # which c9d0e1f2a3b4 dropped and its own downgrade puts back. The rows are
    # not recoverable, and there never were any.
    if not _has_table('performance_metrics'):
        op.create_table(
            'performance_metrics',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('user_id', sa.Integer(), nullable=False),
            sa.Column('period_start', sa.Date(), nullable=False),
            sa.Column('period_end', sa.Date(), nullable=False),
            sa.Column('period_type', sa.String(length=20), nullable=False),
            sa.Column('starting_value_usd', sa.DECIMAL(precision=20, scale=8), nullable=False),
            sa.Column('ending_value_usd', sa.DECIMAL(precision=20, scale=8), nullable=False),
            sa.Column('absolute_return_usd', sa.DECIMAL(precision=20, scale=8), nullable=True),
            sa.Column('percentage_return', sa.DECIMAL(precision=10, scale=4), nullable=True),
            sa.Column('total_trades', sa.Integer(), nullable=True),
            sa.Column('total_volume_usd', sa.DECIMAL(precision=20, scale=8), nullable=True),
            sa.Column('best_performing_asset', sa.String(length=20), nullable=True),
            sa.Column('best_performer_return', sa.DECIMAL(precision=10, scale=4), nullable=True),
            sa.Column('worst_performing_asset', sa.String(length=20), nullable=True),
            sa.Column('worst_performer_return', sa.DECIMAL(precision=10, scale=4), nullable=True),
            sa.Column('created_at', sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )
    op.execute(
        'CREATE INDEX IF NOT EXISTS ix_performance_metrics_user_id ON performance_metrics (user_id)'
    )
