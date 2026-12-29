from sqlalchemy import Column, Integer, String, Float, DateTime, Boolean, Text, ForeignKey, DECIMAL, CheckConstraint, Date, Index, PrimaryKeyConstraint, UniqueConstraint
from sqlalchemy.orm import relationship
from sqlalchemy.sql import expression, func
from .connection import Base
import datetime

# Users and Authentication
class User(Base):
    __tablename__ = "users"
    
    id = Column(Integer, primary_key=True)
    username = Column(String(50), unique=True, nullable=False, index=True)
    email = Column(String(100), unique=True, nullable=False, index=True)
    hashed_password = Column(String(255), nullable=False)
    
    # Profile information
    first_name = Column(String(50))
    last_name = Column(String(50))
    timezone = Column(String(50), default='UTC')
    preferred_currency = Column(String(10), default='USD')
    
    # OAuth information
    oauth_provider = Column(String(20))  # 'google', 'apple', 'github', etc.
    oauth_id = Column(String(255))  # OAuth provider's user ID
    
    # Account settings
    is_active = Column(Boolean, default=True)
    is_verified = Column(Boolean, default=False)
    
    # Binance API credentials (encrypted)
    encrypted_api_key = Column(Text)
    encrypted_api_secret = Column(Text)
    binance_testnet = Column(Boolean, default=True)
    
    # Auto-sync settings. Off until the user switches it on (PUT /api/sync/auto):
    # connecting a Binance account does not start background syncing by itself.
    auto_sync_enabled = Column(Boolean, default=False, server_default=expression.false())
    sync_interval_minutes = Column(Integer, default=60)
    last_sync_at = Column(DateTime)
    last_sync_status = Column(String(20), default='pending')
    sync_error_message = Column(Text)
    
    # Timestamps
    created_at = Column(DateTime, default=func.now())
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now())
    last_login = Column(DateTime)
    
    # Relationships
    trades = relationship("Trade", back_populates="user", cascade="all, delete-orphan")
    holdings = relationship("Holding", back_populates="user", cascade="all, delete-orphan")

# Logins and sign-ups look accounts up by lower(email) / lower(username), and
# these make that case-insensitive uniqueness a database rule. Revision
# d1e2f3a4b5c6 creates them only where the data allows: a database that still
# holds rows differing only by case keeps the older non-unique
# ix_users_email_lower / ix_users_username_lower until those rows are merged
# (see AuthManager.find_user_by_identifier for how lookups cope meanwhile).
Index("uq_users_email_lower", func.lower(User.email), unique=True)
Index("uq_users_username_lower", func.lower(User.username), unique=True)

# One row per sign-in (core/auth.py). The row is the refresh-token family:
# the token is rotated in place, and revoking the row ends the session.
class UserSession(Base):
    __tablename__ = "user_sessions"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    # Random public half of the session: the lookup key inside a refresh token
    # and the `sid` claim of the access tokens issued for it. Not a credential.
    session_token = Column(String(255), nullable=False, unique=True, index=True)
    # SHA-256 of the secret half of the current refresh token, and of the one
    # it replaced (kept to tell a concurrent retry from a replayed token).
    refresh_token_hash = Column(String(64))
    previous_token_hash = Column(String(64))
    rotated_at = Column(DateTime)
    device_info = Column(Text)
    ip_address = Column(String(45))  # where the session was created (IPv6 fits)
    last_ip_address = Column(String(45))
    last_used_at = Column(DateTime)
    expires_at = Column(DateTime, nullable=False)
    revoked_at = Column(DateTime)
    revoked_reason = Column(String(40))
    created_at = Column(DateTime, default=func.now())

# Accounts whose address was accepted without proof of ownership, because the
# server could not send a verification email at the time (see
# services/email_service.py::email_verification_required). `users.is_verified`
# is true for them so the account is usable; this row is what still tells
# "nobody has shown they own this address" apart from a verified one. Deleted
# once ownership is proven (a code sent to the address, or Google sign-in).
class EmailVerificationWaiver(Base):
    __tablename__ = "email_verification_waivers"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    reason = Column(String(30), nullable=False)  # 'registration', 'login', 'email_change'
    created_at = Column(DateTime, default=func.now())

# Assets and Market Data
class Asset(Base):
    __tablename__ = "assets"
    
    id = Column(Integer, primary_key=True)
    symbol = Column(String(20), unique=True, nullable=False, index=True)
    name = Column(String(100), nullable=False)
    
    # Asset classification
    asset_type = Column(String(20), default='cryptocurrency')
    is_base_currency = Column(Boolean, default=False)

    # Status
    is_active = Column(Boolean, default=True)
    
    # Timestamps
    created_at = Column(DateTime, default=func.now())
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now())
    
    # Relationships
    current_price = relationship("CurrentPrice", back_populates="asset", uselist=False)
    price_history = relationship("PriceHistory", back_populates="asset")

class CurrentPrice(Base):
    __tablename__ = "current_prices"
    
    id = Column(Integer, primary_key=True)
    asset_id = Column(Integer, ForeignKey("assets.id", ondelete="CASCADE"), nullable=False, unique=True)
    
    # Price information
    price_usd = Column(DECIMAL(20, 8), nullable=False)
    price_btc = Column(DECIMAL(20, 8))
    
    # 24h statistics
    price_change_24h = Column(DECIMAL(10, 4))
    price_change_percentage_24h = Column(DECIMAL(10, 4))
    volume_24h = Column(Integer)
    
    # Source and timing
    data_source = Column(String(50), default='binance')
    last_updated = Column(DateTime, default=func.now())
    
    # Relationship
    asset = relationship("Asset", back_populates="current_price")

class PriceHistory(Base):
    __tablename__ = "price_history"
    # TimescaleDB requires the hypertable partitioning column (`timestamp`) to be
    # part of any primary key, hence the composite key instead of a plain `id` PK.
    # Nothing reads `id`. Its 32-bit sequence cycles (revision b5c6d7e8f9a0), so
    # it wraps to 1 after 2^31 ticks instead of failing every insert; that is
    # safe because the key is (id, timestamp) and rows are dropped after a year.
    # The column stays because TimescaleDB 2.17.2 loses rows on a multi-row
    # INSERT ... ON CONFLICT DO NOTHING into compressed chunks once the table is
    # left with a single unique index (measured; see that revision).
    #
    # UNIQUE, not just an index, on (asset_id, timestamp): a Redis Streams
    # redelivery (XAUTOCLAIM reclaiming a tick the writer already committed
    # before it could ack) previously re-inserted the same tick as a second row
    # with no error at all -- chart/backtest noise that grows quietly forever.
    # A unique constraint on a hypertable must include the partitioning column,
    # which timestamp already is here.
    #
    # Bulk writes go through data_pipeline/tick_store.py::insert_ticks, which
    # notices a batch that stored fewer rows than it carried.
    __table_args__ = (
        PrimaryKeyConstraint("id", "timestamp"),
        UniqueConstraint("asset_id", "timestamp", name="uq_price_history_asset_timestamp"),
    )

    id = Column(Integer, autoincrement=True, nullable=False)
    # No index of its own: uq_price_history_asset_timestamp leads with asset_id.
    asset_id = Column(Integer, ForeignKey("assets.id", ondelete="CASCADE"), nullable=False)

    # Price and volume
    price_usd = Column(DECIMAL(20, 8), nullable=False)
    volume_24h = Column(Integer)

    # Event time — the hypertable partitioning column
    timestamp = Column(DateTime(timezone=True), nullable=False)

    created_at = Column(DateTime, default=func.now())

    # Relationship
    asset = relationship("Asset", back_populates="price_history")

# One closing price per asset per UTC day, kept for good
# (services/analytics/historic_prices.py reads it, services/binance/
# daily_closes.py fills it from Binance's public daily candles). price_history
# cannot hold this: its retention policy drops everything older than a year,
# and the daily-close continuous aggregate follows it. A trade from three years
# ago still has to be valued at that day's price.
class HistoricDailyClose(Base):
    __tablename__ = "historic_daily_closes"

    asset_id = Column(Integer, ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True)
    # The UTC day the candle covers; `close_usd` is the price at its end
    # (00:00 UTC of the next day).
    day = Column(Date, primary_key=True)
    # 18 places, not the 8 of the other money columns: the close of a fiat
    # currency is stored as 1 / (its USDTxxx close), and for one worth 0.00006
    # USD (IDRT, BIDR) 8 places are 4 significant digits (revision d7e8f9a0b1c2).
    close_usd = Column(DECIMAL(38, 18), nullable=False)
    # Where the price came from, e.g. "binance:BNBUSDT"; "binance:1/USDTTRY"
    # for an inverted close, with "@8dp" appended while it is still the value
    # that was rounded to 8 places before the column was widened.
    source = Column(String(50), nullable=False)
    created_at = Column(DateTime, default=func.now())


# Trading and Transactions
class Trade(Base):
    __tablename__ = "trades"
    __table_args__ = (
        # Every index here leads with user_id, so the column has none of its own.
        Index("ix_trades_user_executed", "user_id", "executed_at"),
        # One asset's trades in execution order (valuation.load_trades, the
        # /trades symbol filter).
        Index("ix_trades_user_base_executed", "user_id", "base_asset_id", "executed_at"),
        # Backs trade_import.py's dedup check at the database level -- the
        # app-level check-then-insert alone couldn't stop two concurrent
        # imports from both seeing "no existing trade" and both inserting.
        # Per-symbol, not just binance_trade_id: IDs are only unique within
        # a symbol. NULL binance_trade_id (possible in old rows only) is
        # exempt -- Postgres treats every NULL as distinct in a UNIQUE index.
        UniqueConstraint(
            "user_id", "symbol", "binance_trade_id", name="uq_trades_user_symbol_binance_trade_id"
        ),
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)

    # Binance trade identification
    binance_order_id = Column(String(100), nullable=False, index=True)
    binance_trade_id = Column(String(100))
    
    # Trading pair information
    symbol = Column(String(20), nullable=False, index=True)
    base_asset_id = Column(Integer, ForeignKey("assets.id"), nullable=False, index=True)
    quote_asset_id = Column(Integer, ForeignKey("assets.id"), nullable=False, index=True)
    
    # Trade details
    side = Column(String(10), nullable=False)  # 'BUY', 'SELL'
    order_type = Column(String(20), nullable=False)  # 'MARKET', 'LIMIT'
    
    # Quantities and prices
    quantity = Column(DECIMAL(20, 8), nullable=False)
    price = Column(DECIMAL(20, 8), nullable=False)
    quote_quantity = Column(DECIMAL(20, 8), nullable=False)
    
    # Fees
    commission = Column(DECIMAL(20, 8), default=0)
    commission_asset = Column(String(10))
    is_maker = Column(Boolean, nullable=True)  # True=maker, False=taker, None=unknown (not every source says)

    # Status
    status = Column(String(20), default='FILLED')
    
    # Timing
    executed_at = Column(DateTime, nullable=False, index=True)
    created_at = Column(DateTime, default=func.now())
    
    # P&L tracking
    realized_pnl_usd = Column(DECIMAL(20, 8))
    realized_pnl_percentage = Column(DECIMAL(10, 4))
    
    # User notes
    notes = Column(Text)
    
    # Import tracking
    import_source = Column(String(50), default='binance_api')
    
    # Relationships
    user = relationship("User", back_populates="trades")
    base_asset = relationship("Asset", foreign_keys=[base_asset_id])
    quote_asset = relationship("Asset", foreign_keys=[quote_asset_id])

# Portfolio Holdings
class Holding(Base):
    __tablename__ = "holdings"
    # UNIQUE, not just an index: portfolio_sync upserts on the assumption of
    # exactly one Holding row per (user_id, asset_id); a race between two
    # concurrent syncs could otherwise insert a silent duplicate that
    # corrupts portfolio totals with no error at all.
    __table_args__ = (UniqueConstraint("user_id", "asset_id", name="uq_holdings_user_asset"),)

    id = Column(Integer, primary_key=True)
    # uq_holdings_user_asset leads with user_id, so it has no index of its own.
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    asset_id = Column(Integer, ForeignKey("assets.id"), nullable=False, index=True)
    
    # Quantity details
    total_quantity = Column(DECIMAL(20, 8), nullable=False, default=0)
    available_quantity = Column(DECIMAL(20, 8), nullable=False, default=0)
    locked_quantity = Column(DECIMAL(20, 8), nullable=False, default=0)
    
    # Cost basis calculations
    average_cost_usd = Column(DECIMAL(20, 8), nullable=False, default=0)
    total_cost_usd = Column(DECIMAL(20, 8), nullable=False, default=0)
    
    # Current market values
    current_price_usd = Column(DECIMAL(20, 8))
    current_value_usd = Column(DECIMAL(20, 8))
    
    # P&L calculations
    unrealized_pnl_usd = Column(DECIMAL(20, 8))
    unrealized_pnl_percentage = Column(DECIMAL(10, 4))
    realized_pnl_usd = Column(DECIMAL(20, 8), default=0)
    
    # Portfolio allocation
    portfolio_percentage = Column(DECIMAL(10, 4))
    
    # Tracking
    first_acquired_at = Column(DateTime)
    last_transaction_at = Column(DateTime)
    
    # Timestamps
    created_at = Column(DateTime, default=func.now())
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now())
    
    # Relationships
    user = relationship("User", back_populates="holdings")
    asset = relationship("Asset")

# Deposits and withdrawals (services/ledger/transfers.py)
class Transfer(Base):
    __tablename__ = "transfers"
    __table_args__ = (
        # One row per source record. Binance ids are only unique within a
        # direction (deposit ids and withdrawal ids are separate sequences), so
        # the direction is part of the key. Manual rows carry a generated id.
        UniqueConstraint(
            "user_id", "source", "direction", "external_id",
            name="uq_transfers_user_source_direction_external_id",
        ),
        Index("ix_transfers_user_occurred", "user_id", "occurred_at"),
        # Not IN (...): PostgreSQL spells that differently after a dump and
        # restore, and the restore check compares constraints as text.
        CheckConstraint("kind = 'transfer' OR kind = 'p2p' OR kind = 'opening'", name="ck_transfers_kind"),
        CheckConstraint("(fiat_currency IS NULL) = (fiat_amount IS NULL)", name="ck_transfers_fiat_pair"),
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    asset_id = Column(Integer, ForeignKey("assets.id"), nullable=False, index=True)

    direction = Column(String(10), nullable=False)  # 'deposit', 'withdrawal'
    # 'transfer' (another wallet), 'p2p' (bought from or sold to a person for
    # fiat) or 'opening' (a balance from before the recorded history).
    kind = Column(String(20), nullable=False, default='transfer', server_default='transfer')
    fiat_currency = Column(String(10))  # what a p2p order was paid in, e.g. PKR; with fiat_amount or not at all
    fiat_amount = Column(DECIMAL(24, 8))
    amount = Column(DECIMAL(20, 8), nullable=False)
    fee = Column(DECIMAL(20, 8), nullable=False, default=0)  # in the transferred asset
    network = Column(String(50))
    tx_id = Column(String(255))

    status = Column(String(20), nullable=False, default='completed')  # completed/pending/failed/cancelled/rejected
    source_status = Column(String(20))  # the status exactly as the source reported it

    occurred_at = Column(DateTime, nullable=False)  # naive UTC: when the transfer was created
    completed_at = Column(DateTime)

    source = Column(String(20), nullable=False)  # 'binance', 'manual'
    external_id = Column(String(150), nullable=False)

    # amount x the asset's USD price around occurred_at; NULL when no price was known
    usd_value = Column(DECIMAL(20, 8))

    notes = Column(Text)
    created_at = Column(DateTime, default=func.now())
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now())

    asset = relationship("Asset")

# One row per trade/transfer import run, so "when did I last import, and what
# happened" has an answer (GET /api/trades/import/status, GET /api/transfers).
class ImportRun(Base):
    __tablename__ = "import_runs"
    __table_args__ = (
        Index("ix_import_runs_user_kind_finished", "user_id", "kind", "finished_at"),
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)

    kind = Column(String(20), nullable=False)    # 'trades', 'transfers'
    source = Column(String(20), nullable=False)  # 'binance_api', 'csv', 'binance'
    status = Column(String(20), nullable=False)  # 'success', 'partial', 'failed'

    started_at = Column(DateTime, nullable=False)
    finished_at = Column(DateTime, nullable=False)

    imported_count = Column(Integer, nullable=False, default=0)
    updated_count = Column(Integer, nullable=False, default=0)
    skipped_count = Column(Integer, nullable=False, default=0)
    error_message = Column(Text)

# System and Audit
class AuditLog(Base):
    __tablename__ = "audit_logs"
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), index=True)

    # Action details
    action_type = Column(String(50), nullable=False)
    action_description = Column(Text)
    
    # Context
    entity_type = Column(String(50))
    entity_id = Column(Integer)
    
    # Request info
    ip_address = Column(String(45))
    user_agent = Column(Text)
    
    # Result
    success = Column(Boolean, default=True)
    error_message = Column(Text)
    
    created_at = Column(DateTime, default=func.now())
    
    # Relationships
    user = relationship("User")