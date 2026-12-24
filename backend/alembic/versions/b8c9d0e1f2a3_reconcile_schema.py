"""reconcile the schema with the models

Revision ID: b8c9d0e1f2a3
Revises: a1b2c3d4e5f6
Create Date: 2026-12-24 00:00:00.000000

Databases reach a1b2c3d4e5f6 by more than one route: through the revisions
above, from tables that pre-date Alembic, or from `Base.metadata.create_all`
followed by `alembic stamp`. The last two can lack columns, indexes or
constraints the application relies on, and a stamped database still has
price_history as a plain table, because create_all knows nothing about
TimescaleDB. Every statement here is a no-op where its object already exists.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'b8c9d0e1f2a3'
down_revision = 'a1b2c3d4e5f6'
branch_labels = None
depends_on = None

USER_COLUMNS = (
    ('oauth_provider', 'VARCHAR(20)'),
    ('oauth_id', 'VARCHAR(255)'),
    ('encrypted_api_key', 'TEXT'),
    ('encrypted_api_secret', 'TEXT'),
    ('binance_testnet', 'BOOLEAN'),
    ('auto_sync_enabled', 'BOOLEAN'),
    ('sync_interval_minutes', 'INTEGER'),
    ('last_sync_at', 'TIMESTAMP'),
    ('last_sync_status', 'VARCHAR(20)'),
    ('sync_error_message', 'TEXT'),
)

# (name, table, columns, unique)
INDEXES = (
    ('ix_users_id', 'users', 'id', False),
    ('ix_users_username', 'users', 'username', True),
    ('ix_users_email', 'users', 'email', True),
    ('ix_user_sessions_id', 'user_sessions', 'id', False),
    ('ix_user_sessions_session_token', 'user_sessions', 'session_token', True),
    ('ix_assets_id', 'assets', 'id', False),
    ('ix_assets_symbol', 'assets', 'symbol', True),
    ('ix_current_prices_id', 'current_prices', 'id', False),
    ('ix_price_history_asset_id', 'price_history', 'asset_id', False),
    ('ix_trades_id', 'trades', 'id', False),
    ('ix_trades_user_id', 'trades', 'user_id', False),
    ('ix_trades_binance_order_id', 'trades', 'binance_order_id', False),
    ('ix_trades_symbol', 'trades', 'symbol', False),
    ('ix_trades_base_asset_id', 'trades', 'base_asset_id', False),
    ('ix_trades_quote_asset_id', 'trades', 'quote_asset_id', False),
    ('ix_trades_executed_at', 'trades', 'executed_at', False),
    ('ix_trades_user_executed', 'trades', 'user_id, executed_at', False),
    ('ix_holdings_id', 'holdings', 'id', False),
    ('ix_holdings_user_id', 'holdings', 'user_id', False),
    ('ix_holdings_asset_id', 'holdings', 'asset_id', False),
    ('ix_performance_metrics_id', 'performance_metrics', 'id', False),
    ('ix_performance_metrics_user_id', 'performance_metrics', 'user_id', False),
    ('ix_audit_logs_id', 'audit_logs', 'id', False),
    ('ix_audit_logs_user_id', 'audit_logs', 'user_id', False),
)

# (name, table, columns). price_history's constraint is handled in upgrade():
# it cannot be added to a hypertable while compression is enabled on it.
UNIQUE_CONSTRAINTS = (
    ('uq_holdings_user_asset', 'holdings', ['user_id', 'asset_id']),
    ('uq_trades_user_symbol_binance_trade_id', 'trades', ['user_id', 'symbol', 'binance_trade_id']),
)


def _has_constraint(table: str, name: str) -> bool:
    return op.get_bind().execute(
        sa.text(
            "SELECT 1 FROM pg_constraint "
            "WHERE conname = :name AND conrelid = to_regclass(:table)"
        ),
        {'name': name, 'table': table},
    ).first() is not None


def _has_unique_on(table: str, column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    uniques = [c['column_names'] for c in inspector.get_unique_constraints(table)]
    uniques += [i['column_names'] for i in inspector.get_indexes(table) if i.get('unique')]
    return [column] in uniques


def _price_history_setting(column: str) -> bool:
    return bool(
        op.get_bind().execute(
            sa.text(
                f"SELECT {column} FROM timescaledb_information.hypertables "
                "WHERE hypertable_schema = current_schema() AND hypertable_name = 'price_history'"
            )
        ).scalar()
    )


def upgrade() -> None:
    for name, column_type in USER_COLUMNS:
        op.execute(f'ALTER TABLE users ADD COLUMN IF NOT EXISTS {name} {column_type}')

    for name, table, columns, unique in INDEXES:
        op.execute(
            f'CREATE {"UNIQUE " if unique else ""}INDEX IF NOT EXISTS {name} ON {table} ({columns})'
        )

    for name, table, columns in UNIQUE_CONSTRAINTS:
        if not _has_constraint(table, name):
            op.create_unique_constraint(name, table, columns)

    if not _has_unique_on('current_prices', 'asset_id'):
        op.create_unique_constraint('current_prices_asset_id_key', 'current_prices', ['asset_id'])

    # price_history ends up as the earlier revisions leave it: unique
    # constraint, hypertable, compression, and the two policies.
    op.execute("CREATE EXTENSION IF NOT EXISTS timescaledb")
    if not _has_constraint('price_history', 'uq_price_history_asset_timestamp'):
        compressed = _price_history_setting('compression_enabled')
        if compressed:
            op.execute(
                "SELECT decompress_chunk(c, if_compressed => true) FROM show_chunks('price_history') c"
            )
            op.execute("ALTER TABLE price_history SET (timescaledb.compress = false)")
        op.execute('DROP INDEX IF EXISTS ix_price_history_asset_timestamp')
        op.create_unique_constraint(
            'uq_price_history_asset_timestamp', 'price_history', ['asset_id', 'timestamp']
        )

    op.execute(
        "SELECT create_hypertable('price_history', 'timestamp', if_not_exists => TRUE, migrate_data => TRUE)"
    )
    op.execute(
        "ALTER TABLE price_history SET ("
        "  timescaledb.compress, "
        "  timescaledb.compress_segmentby = 'asset_id', "
        "  timescaledb.compress_orderby = 'timestamp DESC'"
        ")"
    )
    op.execute("SELECT add_compression_policy('price_history', INTERVAL '7 days', if_not_exists => TRUE)")
    op.execute("SELECT add_retention_policy('price_history', INTERVAL '365 days', if_not_exists => TRUE)")


def downgrade() -> None:
    # Nothing to undo. a1b2c3d4e5f6 already assumes everything this revision
    # ensures, and the revision cannot tell which objects it added and which it
    # found, so removing them here could delete columns that hold user data
    # (stored API credentials among them). A hypertable cannot be turned back
    # into a plain table either.
    pass
