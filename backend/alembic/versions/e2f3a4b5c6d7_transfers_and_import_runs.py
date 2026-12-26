"""transfers (deposits/withdrawals) and import runs

Revision ID: e2f3a4b5c6d7
Revises: d1e2f3a4b5c6
Create Date: 2026-12-26 12:00:00.000000

Two new tables, no change to an existing one.

1. `transfers`: deposits and withdrawals. Until now they were fetched live
   from Binance inside /export/tax and never stored, so nothing else could use
   them. One row per source record, unique on
   (user_id, source, direction, external_id): Binance deposit ids and
   withdrawal ids are separate sequences, hence the direction in the key.
   `usd_value` is the amount at the asset's stored USD price around
   `occurred_at`, NULL when no price was known. Times are naive UTC, like
   trades.executed_at.

2. `import_runs`: one row per trade or transfer import (Binance or CSV), so
   GET /api/trades/import/status can report the last import and its result
   (`last_import` was a hard-coded null).

Manual and CSV trades need no schema: they use the existing
trades.import_source ('manual' / 'csv') and trades.notes columns, and the
existing (user_id, symbol, binance_trade_id) unique constraint for de-duplication.

Idempotent: each table and index is created only when it is missing.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'e2f3a4b5c6d7'
down_revision = 'd1e2f3a4b5c6'
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    return op.get_bind().execute(
        sa.text("SELECT to_regclass(:name) IS NOT NULL"), {'name': f'public.{name}'}
    ).scalar()


def upgrade() -> None:
    if not _has_table('transfers'):
        op.create_table(
            'transfers',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column('asset_id', sa.Integer(), sa.ForeignKey('assets.id'), nullable=False),
            sa.Column('direction', sa.String(10), nullable=False),
            sa.Column('amount', sa.DECIMAL(20, 8), nullable=False),
            sa.Column('fee', sa.DECIMAL(20, 8), nullable=False),
            sa.Column('network', sa.String(50)),
            sa.Column('tx_id', sa.String(255)),
            sa.Column('status', sa.String(20), nullable=False),
            sa.Column('source_status', sa.String(20)),
            sa.Column('occurred_at', sa.DateTime(), nullable=False),
            sa.Column('completed_at', sa.DateTime()),
            sa.Column('source', sa.String(20), nullable=False),
            sa.Column('external_id', sa.String(150), nullable=False),
            sa.Column('usd_value', sa.DECIMAL(20, 8)),
            sa.Column('notes', sa.Text()),
            sa.Column('created_at', sa.DateTime()),
            sa.Column('updated_at', sa.DateTime()),
            sa.UniqueConstraint(
                'user_id', 'source', 'direction', 'external_id',
                name='uq_transfers_user_source_direction_external_id',
            ),
        )
    op.execute('CREATE INDEX IF NOT EXISTS ix_transfers_user_occurred ON transfers (user_id, occurred_at)')
    op.execute('CREATE INDEX IF NOT EXISTS ix_transfers_asset_id ON transfers (asset_id)')

    if not _has_table('import_runs'):
        op.create_table(
            'import_runs',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column('kind', sa.String(20), nullable=False),
            sa.Column('source', sa.String(20), nullable=False),
            sa.Column('status', sa.String(20), nullable=False),
            sa.Column('started_at', sa.DateTime(), nullable=False),
            sa.Column('finished_at', sa.DateTime(), nullable=False),
            sa.Column('imported_count', sa.Integer(), nullable=False),
            sa.Column('updated_count', sa.Integer(), nullable=False),
            sa.Column('skipped_count', sa.Integer(), nullable=False),
            sa.Column('error_message', sa.Text()),
        )
    op.execute(
        'CREATE INDEX IF NOT EXISTS ix_import_runs_user_kind_finished '
        'ON import_runs (user_id, kind, finished_at)'
    )


def downgrade() -> None:
    # The indexes and the unique constraint go with their tables.
    op.execute('DROP TABLE IF EXISTS import_runs')
    op.execute('DROP TABLE IF EXISTS transfers')
