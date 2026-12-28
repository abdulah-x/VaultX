"""
Advanced Portfolio Sync Service
Automatically sync Binance portfolio data with local database
"""
from fastapi import APIRouter, Depends
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from typing import Dict, Any, List, Optional
from decimal import Decimal
import logging
import uuid

from binance.exceptions import BinanceAPIException

from core.dependencies import get_db, get_current_active_user, require_not_guest
from core.errors import APIError, DatabaseError, ExternalAPIError
from core.audit import log_audit_event
from core.cache import bump_user_version
from core.decimal_utils import stringify_decimals
from database.models import User, Holding, Asset
from services.binance.client import get_user_connection, raw_redis, release_db, run_sync, utcnow_naive
from services.binance.account import get_balances
from services.analytics.valuation import load_positions, summarize_positions, unpriced_fields
from services.ledger.transfers import import_binance_transfers
from services.scheduler.locks import UserSyncBusyError, user_sync_guard

router = APIRouter()
logger = logging.getLogger(__name__)

MAJOR_COINS = {'BTC', 'ETH', 'BNB', 'ADA', 'DOT', 'SOL', 'MATIC', 'AVAX', 'LINK'}
STABLECOINS = {'USDT', 'USDC', 'BUSD', 'DAI', 'TUSD', 'USDP', 'FDUSD'}


def categorize_asset(symbol: str, total_amount: float = 0.0) -> str:
    """Bucket an asset symbol into major / stable / altcoin / other."""
    if symbol in MAJOR_COINS:
        return "major"
    if symbol in STABLECOINS:
        return "stable"
    if total_amount > 0:
        return "altcoin"
    return "other"


def get_or_create_asset(db: Session, symbol: str) -> Asset:
    """Fetch the Asset row for a ticker symbol, creating a minimal one if absent.

    Holdings reference assets by FK, so a balance sync must ensure the asset
    exists before it can upsert the holding. This is shared by orders.py,
    trade_import.py, and portfolio_sync.py -- any two of those racing on the
    very first sighting of a symbol (a genuinely new listing, or simply two
    users' first trade on the same pair landing in the same instant) both see
    no row and both try to insert one. assets.symbol is UNIQUE, so the loser
    used to raise an uncaught IntegrityError straight out of this helper,
    aborting whatever order fill / import / sync called it -- proven live via
    a concurrency test that had one thread's entire BUY fill silently vanish.
    Caught here with the same SAVEPOINT-and-retry pattern used at the Holding
    level, so every caller gets the fix for free.
    """
    asset = db.query(Asset).filter(Asset.symbol == symbol).first()
    if asset is not None:
        return asset
    try:
        with db.begin_nested():
            asset = Asset(
                symbol=symbol,
                name=symbol,
                asset_type='cryptocurrency',
                is_base_currency=symbol in STABLECOINS,
            )
            db.add(asset)
            db.flush()  # assign asset.id without ending the transaction
        return asset
    except IntegrityError:
        return db.query(Asset).filter(Asset.symbol == symbol).one()

USD_PRICE_QUOTES = ('USDT', 'USDC', 'FDUSD', 'BUSD', 'TUSD', 'DAI', 'USDP')
BRIDGE_ASSETS = ('BTC', 'ETH', 'BNB')

SYNC_LOCK_TTL_SECONDS = 300
_RELEASE_LOCK_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
)
# Used only when Redis is not in use at all; it cannot see other workers.
_local_sync_locks: Dict[int, str] = {}


class SyncInProgressError(APIError):
    def __init__(self):
        super().__init__(
            message="A portfolio sync is already in progress for this account.",
            status_code=409,
            error_code="SYNC_IN_PROGRESS",
        )


def usd_price(asset: str, tickers: Dict[str, Decimal]) -> Optional[Decimal]:
    """USD price of an asset from one ticker snapshot, or None if it has no USD path.

    Prefers a direct USD-stablecoin pair. Otherwise converts a BTC/ETH/BNB-quoted
    price through that bridge asset's own USDT price from the same snapshot, so
    a BTC-denominated price is never stored as dollars.
    """
    if asset in STABLECOINS:
        return Decimal('1')
    for quote in USD_PRICE_QUOTES:
        price = tickers.get(f"{asset}{quote}")
        if price is not None and price > 0:
            return price
    for bridge in BRIDGE_ASSETS:
        if asset == bridge:
            continue
        price = tickers.get(f"{asset}{bridge}")
        bridge_usd = tickers.get(f"{bridge}USDT")
        if price is not None and price > 0 and bridge_usd is not None and bridge_usd > 0:
            return price * bridge_usd
    return None


def apply_balance_to_holding(holding, total_qty: Decimal, free_qty: Decimal,
                             locked_qty: Decimal, price: Optional[Decimal]) -> None:
    """Set a holding to the balance Binance reports, keeping its cost basis coherent.

    A balance sync sees quantities, not the trades or transfers behind them, so
    the cost basis first follows this rule. It is the final basis only for an
    asset the account's history says nothing about: straight after the
    balances are applied, `services/ledger/holdings.apply_history_cost_basis`
    replaces it with the basis the recorded trades and transfers give (see
    that module's docstring), wherever they give one.

    - quantity fell: cost falls in proportion (average cost unchanged). Whatever
      left the account took its share of the cost with it.
    - quantity rose: the increase is added at the current USD price, i.e. treated
      as acquired now at market. With no price available it is added at the
      holding's existing average cost instead, which leaves the average unchanged.
    - quantity is zero: cost is zero.
    - a positive quantity carrying no cost at all (first seen without a price)
      is given the current price as its basis once one is known.

    Value and unrealized P&L are derived from the result; they are None when the
    price is unknown rather than computed against a missing number.
    """
    zero = Decimal('0')
    old_qty = holding.total_quantity or zero
    old_cost = holding.total_cost_usd or zero

    if total_qty <= 0:
        total_qty = zero
        new_cost = zero
    elif old_qty > 0 and old_cost <= 0 and price is not None:
        new_cost = total_qty * price
    elif total_qty < old_qty:
        new_cost = old_cost * total_qty / old_qty
    elif total_qty > old_qty:
        if price is not None:
            unit_cost = price
        else:
            unit_cost = (old_cost / old_qty) if old_qty > 0 else zero
        new_cost = old_cost + (total_qty - old_qty) * unit_cost
    else:
        new_cost = old_cost

    holding.total_quantity = total_qty
    holding.available_quantity = free_qty if total_qty > 0 else zero
    holding.locked_quantity = locked_qty if total_qty > 0 else zero
    holding.total_cost_usd = new_cost
    holding.average_cost_usd = (new_cost / total_qty) if total_qty > 0 else zero
    holding.current_price_usd = price

    if total_qty == 0:
        holding.current_value_usd = zero
        holding.unrealized_pnl_usd = zero
        holding.unrealized_pnl_percentage = None
    elif price is None:
        holding.current_value_usd = None
        holding.unrealized_pnl_usd = None
        holding.unrealized_pnl_percentage = None
    else:
        value = total_qty * price
        unrealized = value - new_cost
        holding.current_value_usd = value
        holding.unrealized_pnl_usd = unrealized
        percentage = (unrealized / new_cost * 100) if new_cost > 0 else None
        # DECIMAL(10,4) column: a percentage it cannot hold is stored as unknown.
        if percentage is not None and abs(percentage) >= Decimal('1000000'):
            percentage = None
        holding.unrealized_pnl_percentage = percentage


def set_sync_status(db: Session, user_id: int, **fields) -> None:
    """Write the user's sync status columns by id, without committing.

    An UPDATE by primary key rather than attribute writes on the request's
    `current_user`: that object may be detached, or belong to another session,
    by the time a sync finishes, and only these columns are meant to change.
    """
    db.query(User).filter(User.id == user_id).update(fields, synchronize_session=False)


def acquire_sync_lock(user_id: int) -> Optional[str]:
    """Take the per-user sync lock; returns the owner token, or None if held.
    Blocking (Redis): call via run_sync."""
    token = uuid.uuid4().hex
    conn = raw_redis()
    if conn is not None:
        try:
            return token if conn.set(f"sync_lock:{user_id}", token, nx=True, ex=SYNC_LOCK_TTL_SECONDS) else None
        except Exception as e:
            logger.warning("Sync lock unavailable in Redis, using a process-local lock: %s", e)
    if user_id in _local_sync_locks:
        return None
    _local_sync_locks[user_id] = token
    return token


def release_sync_lock(user_id: int, token: str) -> None:
    """Release the lock only if this token still owns it. Blocking: call via run_sync."""
    if _local_sync_locks.get(user_id) == token:
        _local_sync_locks.pop(user_id, None)
        return
    conn = raw_redis()
    if conn is None:
        return
    try:
        conn.eval(_RELEASE_LOCK_SCRIPT, 1, f"sync_lock:{user_id}", token)
    except Exception as e:
        logger.warning("Could not release sync lock for user %s (expires on its own): %s", user_id, e)


def sync_lock_held(user_id: int) -> bool:
    if user_id in _local_sync_locks:
        return True
    conn = raw_redis()
    if conn is None:
        return False
    try:
        return bool(conn.exists(f"sync_lock:{user_id}"))
    except Exception:
        return False


class AdvancedPortfolioSync:
    """Portfolio synchronization with the calling user's own Binance account"""

    async def sync_user_portfolio(self, user: User, db: Session) -> Dict[str, Any]:
        """Sync holdings to the account's balances.

        Returns the result on success. On any failure the user's
        last_sync_status / sync_error_message are recorded and an APIError is
        raised, so a failed sync is never a 2xx.
        """
        user_id = user.id
        # The Binance calls below must not pin a pooled connection: the session
        # is released here and only takes a connection again for the writes.
        release_db(db)
        token = await run_sync(acquire_sync_lock, user_id)
        if token is None:
            raise SyncInProgressError()

        try:
            sync_start_time = utcnow_naive()
            logger.info(f"🔄 Starting portfolio sync for user {user_id}")

            connection = await get_user_connection(user)
            client = connection.client

            # An empty list here is a real, empty account; errors raise.
            binance_balances = await run_sync(get_balances, client)
            all_tickers = await run_sync(client.get_all_tickers)
            tickers = {t['symbol']: Decimal(str(t['price'])) for t in all_tickers}
            prices = {b['asset']: usd_price(b['asset'], tickers) for b in binance_balances}

            processed_assets = self._process_assets(binance_balances, prices)

            def write_results():
                results = self._update_portfolio_database(user_id, processed_assets, db)
                finished_at = utcnow_naive()
                set_sync_status(
                    db, user_id, last_sync_at=finished_at, last_sync_status="success",
                    sync_error_message=None,
                )
                db.commit()
                return results, finished_at

            try:
                sync_results, sync_end_time = await run_in_threadpool(write_results)
            finally:
                # Holdings may have been committed even if the status update failed.
                await run_in_threadpool(bump_user_version, user_id)
            sync_duration = (sync_end_time - sync_start_time).total_seconds()

            logger.info(f"✅ Portfolio sync completed for user {user_id} in {sync_duration:.2f}s")

            # Deposits and withdrawals since the last import, stored for the
            # record (services/ledger/transfers.py). Best effort and after the
            # holdings are committed: whatever happens here, the sync succeeded.
            try:
                transfers = await import_binance_transfers(db, user_id, connection)
            except Exception as e:
                logger.warning("Transfer import after sync failed for user %s: %s", user_id, type(e).__name__)
                transfers = {"status": "failed", "unavailable": ["transfers"]}

            return {
                "success": True,
                "message": "Portfolio sync completed successfully",
                "sync_results": sync_results,
                "transfers": transfers,
                "duration_seconds": sync_duration,
                "synced_at": sync_end_time.isoformat() + "Z",
                "total_assets": len(processed_assets),
                "unpriced_assets": [a["asset"] for a in processed_assets if a["price_usd"] is None],
                "categories": {
                    "major_coins": len([a for a in processed_assets if a["category"] == "major"]),
                    "stablecoins": len([a for a in processed_assets if a["category"] == "stable"]),
                    "altcoins": len([a for a in processed_assets if a["category"] == "altcoin"]),
                    "others": len([a for a in processed_assets if a["category"] == "other"])
                }
            }

        except Exception as e:
            if isinstance(e, BinanceAPIException):
                error: APIError = ExternalAPIError(
                    f"Binance API error: {e.message}", {"binance_code": e.code}
                )
            elif isinstance(e, APIError):
                error = e
            else:
                error = APIError("Portfolio sync failed", error_code="SYNC_FAILED")
            logger.error(f"❌ Portfolio sync failed for user {user_id}: {type(e).__name__}: {e}")

            def record_failure():
                db.rollback()
                try:
                    set_sync_status(
                        db, user_id, last_sync_status="failed",
                        sync_error_message=error.message[:500],
                    )
                    db.commit()
                except Exception:
                    db.rollback()

            await run_in_threadpool(record_failure)
            raise error from e
        finally:
            await run_sync(release_sync_lock, user_id, token)

    def _process_assets(self, balances: List[Dict], prices: Dict[str, Optional[Decimal]]) -> List[Dict]:
        """Attach category, USD price (None when unknown) and value to each balance"""
        processed = []

        for balance in balances:
            asset = balance['asset']
            total_amount = Decimal(str(balance['total']))
            free_amount = Decimal(str(balance['free']))
            locked_amount = Decimal(str(balance['locked']))

            if asset in MAJOR_COINS:
                category = "major"
            elif asset in STABLECOINS:
                category = "stable"
            elif total_amount > 0:
                category = "altcoin"
            else:
                category = "other"

            price = prices.get(asset)
            usd_value = (total_amount * price) if price is not None else None

            processed.append({
                "asset": asset,
                "total_amount": total_amount,
                "free_amount": free_amount,
                "locked_amount": locked_amount,
                "category": category,
                "price_usd": price,
                "value_usd": usd_value,
                "percentage_locked": (locked_amount / total_amount * 100) if total_amount > 0 else Decimal('0'),
            })

        processed.sort(key=lambda x: x['value_usd'] or Decimal('0'), reverse=True)

        return processed

    def _update_portfolio_database(self, user_id: int, assets: List[Dict], db: Session) -> Dict[str, Any]:
        """Apply the synced balances to the user's holdings (see apply_balance_to_holding)."""
        try:
            updated_count = 0
            created_count = 0
            zeroed_count = 0

            symbols = [asset_data['asset'] for asset_data in assets]
            existing_assets = db.query(Asset).filter(Asset.symbol.in_(symbols)).all() if symbols else []
            asset_by_symbol = {a.symbol: a for a in existing_assets}
            for symbol in symbols:
                if symbol not in asset_by_symbol:
                    asset_by_symbol[symbol] = get_or_create_asset(db, symbol)

            # Every holding of the user, not only the synced assets: one that is
            # no longer in the account has to be zeroed. with_for_update() makes
            # a concurrent order fill (orders.py::_record_fill takes the same
            # lock) wait instead of both reading the same pre-update row.
            existing_holdings = db.query(Holding).filter(
                Holding.user_id == user_id
            ).with_for_update().all()
            holding_by_asset_id = {h.asset_id: h for h in existing_holdings}
            synced_asset_ids = set()

            for asset_data in assets:
                asset = asset_by_symbol[asset_data['asset']]
                synced_asset_ids.add(asset.id)
                balance = (
                    asset_data['total_amount'], asset_data['free_amount'],
                    asset_data['locked_amount'], asset_data['price_usd'],
                )

                existing = holding_by_asset_id.get(asset.id)
                if existing:
                    apply_balance_to_holding(existing, *balance)
                    updated_count += 1
                    continue

                # with_for_update() only locks rows that exist, so this sync and
                # a concurrent order fill can both try to insert the first
                # holding for an asset. UNIQUE(user_id, asset_id) turns the
                # loser into an IntegrityError; the SAVEPOINT confines it to
                # this insert and the winner's row is updated instead.
                new_holding = Holding(
                    user_id=user_id,
                    asset_id=asset.id,
                    total_quantity=Decimal('0'),
                    available_quantity=Decimal('0'),
                    locked_quantity=Decimal('0'),
                    average_cost_usd=Decimal('0'),
                    total_cost_usd=Decimal('0'),
                )
                apply_balance_to_holding(new_holding, *balance)
                try:
                    with db.begin_nested():
                        db.add(new_holding)
                        db.flush()
                except IntegrityError:
                    winner = (
                        db.query(Holding)
                        .filter(Holding.user_id == user_id, Holding.asset_id == asset.id)
                        .with_for_update()
                        .first()
                    )
                    apply_balance_to_holding(winner, *balance)
                created_count += 1

            for holding in existing_holdings:
                if holding.asset_id in synced_asset_ids:
                    continue
                if (holding.total_quantity or Decimal('0')) != 0:
                    apply_balance_to_holding(holding, Decimal('0'), Decimal('0'), Decimal('0'), None)
                    zeroed_count += 1

            cost_basis = self._apply_history_cost_basis(user_id, db)
            db.commit()

            return {
                "updated_assets": updated_count,
                "created_assets": created_count,
                "zeroed_assets": zeroed_count,
                "cost_basis": cost_basis,
                "total_processed": len(assets),
                "total_value_usd": str(sum((a['value_usd'] for a in assets if a['value_usd'] is not None), Decimal('0')))
            }

        except Exception as e:
            db.rollback()
            raise e

    @staticmethod
    def _apply_history_cost_basis(user_id: int, db: Session) -> Dict[str, Any]:
        """Cost basis from the recorded trades and transfers, for the balances
        just applied (`services/ledger/holdings.apply_history_cost_basis`).

        Inside a SAVEPOINT: the balances are what the sync is for, so if this
        step fails they are still committed, with the basis
        `apply_balance_to_holding` gave them, and the result says so.
        """
        from services.ledger.holdings import apply_history_cost_basis, replay_positions

        try:
            with db.begin_nested():
                db.flush()
                return {"applied": True, **apply_history_cost_basis(db, user_id, replay_positions(db, user_id))}
        except Exception as e:
            logger.warning(
                "Cost basis from history not applied for user %s: %s", user_id, type(e).__name__
            )
            return {"applied": False, "from_history": [], "estimated": []}


# Global sync service instance (stateless: the client is resolved per call)
portfolio_sync_service = AdvancedPortfolioSync()

@router.post("/portfolio/sync", response_model=Dict[str, Any])
async def sync_portfolio(
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db)
):
    """
    Sync holdings with the caller's own Binance account
    """
    username = current_user.username
    user_id = current_user.id
    try:
        # Same lock the auto-sync scheduler takes, so the two never overlap.
        async with user_sync_guard(user_id):
            result = await portfolio_sync_service.sync_user_portfolio(current_user, db)
    except UserSyncBusyError:
        raise  # nothing ran, so there is no failed sync to record
    except APIError as e:
        await run_in_threadpool(
            log_audit_event, db, user_id, "portfolio_sync", f"Portfolio sync failed for '{username}'",
            entity_type="user", entity_id=user_id, success=False, error_message=e.message,
        )
        raise

    await run_in_threadpool(
        log_audit_event, db, user_id, "portfolio_sync",
        f"Portfolio sync for '{username}': {result.get('message', '')}",
        entity_type="user", entity_id=user_id, success=True,
    )
    return result

@router.get("/portfolio/sync/status", response_model=Dict[str, Any])
def get_sync_status(
    current_user: User = Depends(get_current_active_user)
):
    """
    Get current sync status for user
    """
    is_syncing = sync_lock_held(current_user.id)

    return {
        "success": True,
        "user_id": current_user.id,
        "sync_in_progress": is_syncing,
        "last_sync_at": current_user.last_sync_at.isoformat() if current_user.last_sync_at else None,
        "last_sync_status": current_user.last_sync_status,
        "sync_error_message": current_user.sync_error_message
    }

@router.get("/portfolio/enhanced", response_model=Dict[str, Any])
def get_enhanced_portfolio(
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Get enhanced portfolio with categorization and analytics
    """
    try:
        # Same holdings and price rules as /api/portfolio (live price, then the
        # sync snapshot, then 1 for stablecoins). A holding with no usable price
        # has null price and value and is left out of every total.
        positions = load_positions(db, current_user.id, include_zero=True)

        if not positions:
            return {
                "success": True,
                "message": "No portfolio data found. Run sync first.",
                "portfolios": [],
                "analytics": {}
            }

        totals = summarize_positions(positions)
        groups: Dict[str, List[Dict[str, Any]]] = {"major": [], "stable": [], "altcoin": [], "other": []}

        for p in positions:
            category = categorize_asset(p.symbol, float(p.quantity))
            updated_at = p.holding.updated_at
            groups[category if category in groups else "other"].append({
                "symbol": p.symbol,
                "quantity": p.quantity,
                "current_price": p.price,
                "price_available": p.price_available,
                "price_source": p.price_source,
                "cost_basis_estimated": p.basis_estimated,
                "current_value": p.value,
                "category": category,
                "last_updated": updated_at.isoformat() if updated_at else None
            })

        def group_value(items: List[Dict[str, Any]]) -> Decimal:
            return sum((i["current_value"] for i in items if i["current_value"] is not None), Decimal('0'))

        analytics = {
            "total_value_usd": totals.total_value,
            **unpriced_fields(totals),
            "asset_counts": {
                "major_coins": len(groups["major"]),
                "stablecoins": len(groups["stable"]),
                "altcoins": len(groups["altcoin"]),
                "others": len(groups["other"]),
                "total": len(positions)
            },
            "allocation": {
                "major_coins_value": group_value(groups["major"]),
                "stablecoins_value": group_value(groups["stable"]),
                "altcoins_value": group_value(groups["altcoin"]),
                "others_value": group_value(groups["other"])
            }
        }

        return stringify_decimals({
            "success": True,
            "portfolios": {
                "major_coins": groups["major"],
                "stablecoins": groups["stable"],
                "altcoins": groups["altcoin"],
                "others": groups["other"]
            },
            "analytics": analytics,
            "last_sync": current_user.last_sync_at.isoformat() if current_user.last_sync_at else None
        })

    except Exception as e:
        logger.error(f"Failed to get enhanced portfolio: {str(e)}")
        raise DatabaseError(f"Failed to get enhanced portfolio: {str(e)}")