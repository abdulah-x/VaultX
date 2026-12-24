"""baseline

Revision ID: 8eaa5ed99d23
Revises: 
Create Date: 2026-07-10 16:21:48.818180

Two starting points reach this revision:

  - An empty database. The whole schema is created here, in the shape the
    later revisions expect to start from (price_history is still the
    daily-snapshot table, trades has no is_maker, and so on).
  - A database whose tables pre-date Alembic. Only the leftovers of removed
    features are dropped and the two composite indexes are added.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = '8eaa5ed99d23'
down_revision = None
branch_labels = None
depends_on = None

# Tables of features that were removed before Alembic was introduced.
# user_achievements references achievements, so it has to go first.
LEGACY_TABLES = (
    'sync_history',
    'portfolio_snapshots',
    'transactions',
    'system_settings',
    'user_achievements',
    'achievements',
    'user_streaks',
)


def _create_schema() -> None:
    op.create_table(
        'users',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('username', sa.String(length=50), nullable=False),
        sa.Column('email', sa.String(length=100), nullable=False),
        sa.Column('hashed_password', sa.String(length=255), nullable=False),
        sa.Column('first_name', sa.String(length=50), nullable=True),
        sa.Column('last_name', sa.String(length=50), nullable=True),
        sa.Column('timezone', sa.String(length=50), nullable=True),
        sa.Column('preferred_currency', sa.String(length=10), nullable=True),
        sa.Column('oauth_provider', sa.String(length=20), nullable=True),
        sa.Column('oauth_id', sa.String(length=255), nullable=True),
        sa.Column('is_active', sa.Boolean(), nullable=True),
        sa.Column('is_verified', sa.Boolean(), nullable=True),
        sa.Column('encrypted_api_key', sa.Text(), nullable=True),
        sa.Column('encrypted_api_secret', sa.Text(), nullable=True),
        sa.Column('binance_testnet', sa.Boolean(), nullable=True),
        sa.Column('auto_sync_enabled', sa.Boolean(), nullable=True),
        sa.Column('sync_interval_minutes', sa.Integer(), nullable=True),
        sa.Column('last_sync_at', sa.DateTime(), nullable=True),
        sa.Column('last_sync_status', sa.String(length=20), nullable=True),
        sa.Column('sync_error_message', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.Column('last_login', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_users_id', 'users', ['id'], unique=False)
    op.create_index('ix_users_username', 'users', ['username'], unique=True)
    op.create_index('ix_users_email', 'users', ['email'], unique=True)

    op.create_table(
        'assets',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('symbol', sa.String(length=20), nullable=False),
        sa.Column('name', sa.String(length=100), nullable=False),
        sa.Column('asset_type', sa.String(length=20), nullable=True),
        sa.Column('is_base_currency', sa.Boolean(), nullable=True),
        sa.Column('logo_url', sa.Text(), nullable=True),
        sa.Column('decimals', sa.Integer(), nullable=True),
        sa.Column('is_active', sa.Boolean(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_assets_id', 'assets', ['id'], unique=False)
    op.create_index('ix_assets_symbol', 'assets', ['symbol'], unique=True)

    op.create_table(
        'user_sessions',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('session_token', sa.String(length=255), nullable=False),
        sa.Column('device_info', sa.Text(), nullable=True),
        sa.Column('ip_address', sa.String(length=45), nullable=True),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_user_sessions_id', 'user_sessions', ['id'], unique=False)
    op.create_index('ix_user_sessions_session_token', 'user_sessions', ['session_token'], unique=True)

    op.create_table(
        'current_prices',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('asset_id', sa.Integer(), nullable=False),
        sa.Column('price_usd', sa.DECIMAL(precision=20, scale=8), nullable=False),
        sa.Column('price_btc', sa.DECIMAL(precision=20, scale=8), nullable=True),
        sa.Column('price_change_24h', sa.DECIMAL(precision=10, scale=4), nullable=True),
        sa.Column('price_change_percentage_24h', sa.DECIMAL(precision=10, scale=4), nullable=True),
        sa.Column('volume_24h', sa.Integer(), nullable=True),
        sa.Column('data_source', sa.String(length=50), nullable=True),
        sa.Column('last_updated', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['asset_id'], ['assets.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('asset_id'),
    )
    op.create_index('ix_current_prices_id', 'current_prices', ['id'], unique=False)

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

    op.create_table(
        'trades',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('binance_order_id', sa.String(length=100), nullable=False),
        sa.Column('binance_trade_id', sa.String(length=100), nullable=True),
        sa.Column('symbol', sa.String(length=20), nullable=False),
        sa.Column('base_asset_id', sa.Integer(), nullable=False),
        sa.Column('quote_asset_id', sa.Integer(), nullable=False),
        sa.Column('side', sa.String(length=10), nullable=False),
        sa.Column('order_type', sa.String(length=20), nullable=False),
        sa.Column('quantity', sa.DECIMAL(precision=20, scale=8), nullable=False),
        sa.Column('price', sa.DECIMAL(precision=20, scale=8), nullable=False),
        sa.Column('quote_quantity', sa.DECIMAL(precision=20, scale=8), nullable=False),
        sa.Column('commission', sa.DECIMAL(precision=20, scale=8), nullable=True),
        sa.Column('commission_asset', sa.String(length=10), nullable=True),
        sa.Column('status', sa.String(length=20), nullable=True),
        sa.Column('executed_at', sa.DateTime(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('realized_pnl_usd', sa.DECIMAL(precision=20, scale=8), nullable=True),
        sa.Column('realized_pnl_percentage', sa.DECIMAL(precision=10, scale=4), nullable=True),
        sa.Column('notes', sa.Text(), nullable=True),
        sa.Column('import_source', sa.String(length=50), nullable=True),
        sa.ForeignKeyConstraint(['base_asset_id'], ['assets.id']),
        sa.ForeignKeyConstraint(['quote_asset_id'], ['assets.id']),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_trades_id', 'trades', ['id'], unique=False)
    op.create_index('ix_trades_user_id', 'trades', ['user_id'], unique=False)
    op.create_index('ix_trades_binance_order_id', 'trades', ['binance_order_id'], unique=False)
    op.create_index('ix_trades_symbol', 'trades', ['symbol'], unique=False)
    op.create_index('ix_trades_executed_at', 'trades', ['executed_at'], unique=False)

    op.create_table(
        'holdings',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('asset_id', sa.Integer(), nullable=False),
        sa.Column('total_quantity', sa.DECIMAL(precision=20, scale=8), nullable=False),
        sa.Column('available_quantity', sa.DECIMAL(precision=20, scale=8), nullable=False),
        sa.Column('locked_quantity', sa.DECIMAL(precision=20, scale=8), nullable=False),
        sa.Column('average_cost_usd', sa.DECIMAL(precision=20, scale=8), nullable=False),
        sa.Column('total_cost_usd', sa.DECIMAL(precision=20, scale=8), nullable=False),
        sa.Column('current_price_usd', sa.DECIMAL(precision=20, scale=8), nullable=True),
        sa.Column('current_value_usd', sa.DECIMAL(precision=20, scale=8), nullable=True),
        sa.Column('unrealized_pnl_usd', sa.DECIMAL(precision=20, scale=8), nullable=True),
        sa.Column('unrealized_pnl_percentage', sa.DECIMAL(precision=10, scale=4), nullable=True),
        sa.Column('realized_pnl_usd', sa.DECIMAL(precision=20, scale=8), nullable=True),
        sa.Column('portfolio_percentage', sa.DECIMAL(precision=10, scale=4), nullable=True),
        sa.Column('first_acquired_at', sa.DateTime(), nullable=True),
        sa.Column('last_transaction_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['asset_id'], ['assets.id']),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_holdings_id', 'holdings', ['id'], unique=False)
    op.create_index('ix_holdings_user_id', 'holdings', ['user_id'], unique=False)
    op.create_index('ix_holdings_asset_id', 'holdings', ['asset_id'], unique=False)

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
    op.create_index('ix_performance_metrics_id', 'performance_metrics', ['id'], unique=False)
    op.create_index('ix_performance_metrics_user_id', 'performance_metrics', ['user_id'], unique=False)

    op.create_table(
        'audit_logs',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=True),
        sa.Column('action_type', sa.String(length=50), nullable=False),
        sa.Column('action_description', sa.Text(), nullable=True),
        sa.Column('entity_type', sa.String(length=50), nullable=True),
        sa.Column('entity_id', sa.Integer(), nullable=True),
        sa.Column('ip_address', sa.String(length=45), nullable=True),
        sa.Column('user_agent', sa.Text(), nullable=True),
        sa.Column('success', sa.Boolean(), nullable=True),
        sa.Column('error_message', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_audit_logs_id', 'audit_logs', ['id'], unique=False)


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table('users'):
        for table in LEGACY_TABLES:
            op.execute(f'DROP TABLE IF EXISTS {table}')
    else:
        _create_schema()

    op.execute('CREATE INDEX IF NOT EXISTS ix_holdings_user_asset ON holdings (user_id, asset_id)')
    op.execute('CREATE INDEX IF NOT EXISTS ix_trades_user_executed ON trades (user_id, executed_at)')


def downgrade() -> None:
    # Only the two indexes are reverted. This revision cannot tell whether it
    # created the tables or found them, and they hold user data either way, so
    # `alembic downgrade base` leaves them in place.
    op.execute('DROP INDEX IF EXISTS ix_trades_user_executed')
    op.execute('DROP INDEX IF EXISTS ix_holdings_user_asset')
