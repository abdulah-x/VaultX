"""daily-close continuous aggregate, login/session indexes, drop redundant indexes

Revision ID: c9d0e1f2a3b4
Revises: b8c9d0e1f2a3
Create Date: 2026-12-24 12:00:00.000000

Three changes, all measured on a populated database rather than guessed.

1. `price_history_daily_close`, a TimescaleDB continuous aggregate holding the
   last price of every asset for every UTC day. The analytics read daily
   closes (services/analytics/mpt.py); against the raw hypertable that means
   one index probe per (asset, day), or a scan of every tick in the window
   once the live feed writes about a row per second per symbol.

   - Buckets are `time_bucket('1 day', timestamp)` without a timezone
     argument, which are UTC days whatever the session time zone is.
   - `last(price_usd, timestamp)` is the row the previous query picked
     (ORDER BY timestamp DESC LIMIT 1); (asset_id, timestamp) is unique, so
     there are no ties.
   - Real-time aggregation is on (`materialized_only = false`): buckets past
     the materialization watermark are computed from the raw rows at query
     time, so a day that has not been materialized yet is still correct.
   - The refresh policy runs every 15 minutes with `end_offset = 15 minutes`,
     so only complete days are ever materialized (a day is picked up between
     00:15 and 00:30 UTC of the next day; a run with nothing new to do is a
     no-op), and `start_offset = NULL`, so a late write or a backfill into any
     older day is re-aggregated on the next run. Until that run the
     materialized value of that day is stale: a script that writes history
     should refresh its range itself (backfill_price_history.py does).
   - Never refresh past the start of the current UTC day by hand: that
     materializes the partial day and moves the watermark beyond it, and the
     day's later ticks then only count after the next policy run.
   - The view is created WITH NO DATA because a refresh cannot run inside the
     migration's transaction. Nothing has to be done by hand: the policy job
     is due immediately and materializes the whole history, and until it has
     run the real-time part answers from the raw rows.
   - Dropping raw chunks (the 365-day retention policy) marks their range as
     invalidated, so the next refresh removes those days from the aggregate
     too and it never holds more history than the hypertable.

2. Indexes the code needs and did not have: lower(email) and lower(username)
   for the case-insensitive login/registration lookups (deliberately not
   unique: rows that differ only by case may exist), user_sessions(user_id)
   for "log out everywhere" and the users ON DELETE CASCADE, and
   trades(user_id, base_asset_id, executed_at) for the per-asset trade
   history (valuation.load_trades, the /trades symbol filter).

3. Indexes that only cost writes: the `ix_<table>_id` copies of each primary
   key, `ix_price_history_asset_id` (a prefix of
   uq_price_history_asset_timestamp, and one more index to maintain on every
   tick), `ix_trades_user_id` and `ix_holdings_user_id` (prefixes of
   ix_trades_user_executed and uq_holdings_user_asset).

   `price_history_timestamp_idx` is kept: the aggregate's refresh selects raw
   rows by time range alone.
"""
from alembic import op

# revision identifiers, used by Alembic.
revision = 'c9d0e1f2a3b4'
down_revision = 'b8c9d0e1f2a3'
branch_labels = None
depends_on = None

DAILY_CLOSE_VIEW = 'price_history_daily_close'

# (name, table, expression list)
ADDED_INDEXES = (
    ('ix_users_email_lower', 'users', 'lower(email)'),
    ('ix_users_username_lower', 'users', 'lower(username)'),
    ('ix_user_sessions_user_id', 'user_sessions', 'user_id'),
    ('ix_trades_user_base_executed', 'trades', 'user_id, base_asset_id, executed_at'),
)

# (name, table, column list) -- what downgrade() puts back.
DROPPED_INDEXES = (
    ('ix_users_id', 'users', 'id'),
    ('ix_user_sessions_id', 'user_sessions', 'id'),
    ('ix_assets_id', 'assets', 'id'),
    ('ix_current_prices_id', 'current_prices', 'id'),
    ('ix_trades_id', 'trades', 'id'),
    ('ix_holdings_id', 'holdings', 'id'),
    ('ix_performance_metrics_id', 'performance_metrics', 'id'),
    ('ix_audit_logs_id', 'audit_logs', 'id'),
    ('ix_price_history_asset_id', 'price_history', 'asset_id'),
    ('ix_trades_user_id', 'trades', 'user_id'),
    ('ix_holdings_user_id', 'holdings', 'user_id'),
)


def upgrade() -> None:
    for name, table, expression in ADDED_INDEXES:
        op.execute(f'CREATE INDEX IF NOT EXISTS {name} ON {table} ({expression})')

    for name, _table, _columns in DROPPED_INDEXES:
        op.execute(f'DROP INDEX IF EXISTS {name}')

    op.execute(
        f"""
        CREATE MATERIALIZED VIEW IF NOT EXISTS {DAILY_CLOSE_VIEW}
        WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
        SELECT asset_id,
               time_bucket(INTERVAL '1 day', "timestamp") AS day,
               last(price_usd, "timestamp") AS close_usd
        FROM price_history
        GROUP BY asset_id, time_bucket(INTERVAL '1 day', "timestamp")
        WITH NO DATA
        """
    )
    op.execute(
        f"""
        SELECT add_continuous_aggregate_policy(
            '{DAILY_CLOSE_VIEW}',
            start_offset => NULL,
            end_offset => INTERVAL '15 minutes',
            schedule_interval => INTERVAL '15 minutes',
            if_not_exists => TRUE
        )
        """
    )


def downgrade() -> None:
    # Drops the materialization hypertable and the refresh policy with it.
    op.execute(f'DROP MATERIALIZED VIEW IF EXISTS {DAILY_CLOSE_VIEW}')

    for name, table, columns in DROPPED_INDEXES:
        op.execute(f'CREATE INDEX IF NOT EXISTS {name} ON {table} ({columns})')

    for name, _table, _expression in ADDED_INDEXES:
        op.execute(f'DROP INDEX IF EXISTS {name}')
