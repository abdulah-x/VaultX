"""historic daily closes

Revision ID: c6d7e8f9a0b1
Revises: b5c6d7e8f9a0
Create Date: 2026-12-26 18:00:00.000000

One new table, no change to an existing one.

`historic_daily_closes`: the USD closing price of an asset for one UTC day,
one row per (asset_id, day). It exists because a trade on a pair that is not
quoted in dollars (ETH/BTC, anything/BNB), a fee charged in a third coin and a
deposit recorded without a USD value all need the price of a coin on the day
it happened, however long ago that was, and nothing kept one:

- `price_history` has a 365-day retention policy (b2d3e4f5a6c7), and it only
  ever held the assets somebody was holding while the price feed ran;
- the `price_history_daily_close` continuous aggregate (c9d0e1f2a3b4) is
  refreshed over dropped chunks too, so it never holds more than the
  hypertable does.

Without a stored price the two places that value such a trade disagreed: the
recorded realized P&L left it unknown, the analytics used today's price. Both
now read the same rule (services/analytics/historic_prices.py): a stored tick
near the moment, else the daily close from this table, else unknown.

The table is filled from Binance's public daily candles by
services/binance/daily_closes.py, for the assets and the days a user's own
history needs. It is a plain table on purpose: small (one row per asset per
day), written rarely, and never to be dropped by a retention job. A deleted
asset takes its closes with it.

Idempotent: the table is created only when it is missing.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'c6d7e8f9a0b1'
down_revision = 'b5c6d7e8f9a0'
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    return op.get_bind().execute(
        sa.text("SELECT to_regclass(:name) IS NOT NULL"), {'name': f'public.{name}'}
    ).scalar()


def upgrade() -> None:
    if _has_table('historic_daily_closes'):
        return
    op.create_table(
        'historic_daily_closes',
        sa.Column('asset_id', sa.Integer(), sa.ForeignKey('assets.id', ondelete='CASCADE'), nullable=False),
        sa.Column('day', sa.Date(), nullable=False),
        sa.Column('close_usd', sa.DECIMAL(20, 8), nullable=False),
        sa.Column('source', sa.String(50), nullable=False),
        sa.Column('created_at', sa.DateTime()),
        sa.PrimaryKeyConstraint('asset_id', 'day'),
    )


def downgrade() -> None:
    # The closes can be fetched again; nothing else refers to the table.
    op.execute('DROP TABLE IF EXISTS historic_daily_closes')
