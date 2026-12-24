"""
Advanced Portfolio Sync Service
Automatically sync Binance portfolio data with local database
"""
from fastapi import APIRouter, Depends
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
from core.decimal_utils import stringify_decimals
from database.models import User, Holding, Asset
from services.binance.client import get_user_connection, raw_redis, run_sync, utcnow_naive
from services.binance.account import get_balances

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
    the cost basis follows this rule:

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
            sync_results = self._update_portfolio_database(user_id, processed_assets, db)

            sync_end_time = utcnow_naive()
            sync_duration = (sync_end_time - sync_start_time).total_seconds()

            user.last_sync_at = sync_end_time
            user.last_sync_status = "success"
            user.sync_error_message = None
            db.commit()

            logger.info(f"✅ Portfolio sync completed for user {user_id} in {sync_duration:.2f}s")

            return {
                "success": True,
                "message": "Portfolio sync completed successfully",
                "sync_results": sync_results,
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
            logger.error(f"❌ Portfolio sync failed for user {user_id}: {e}")
            
            # Update sync status as failed
            user = db.query(User).filter(User.id == user_id).first()
            if user:
                user.last_sync_status = "failed"
                user.sync_error_message = str(e)[:500]
                db.commit()
            
            return {
                "success": False,
                "message": f"Portfolio sync failed: {str(e)}",
                "error": "sync_failed"
            }
        finally:
            # Remove from in-progress tracking
            self.sync_in_progress.pop(user_id, None)
    
    async def _get_asset_prices(self, balances: List[Dict]) -> Dict[str, float]:
        """Get current prices for all assets"""
        prices = {}
        client_manager = BinanceClientManager()
        client = await run_sync(client_manager.get_client)

        if not client:
            logger.warning("⚠️ Binance client not available for price fetching")
            return prices

        # Get all tickers at once (blocking call offloaded to a thread)
        try:
            all_tickers = await run_sync(client.get_all_tickers)
            # Keep Decimal from the Binance string straight through - going via
            # float() here and Decimal(str(float)) later double-rounds the value
            # before it's ever stored.
            ticker_dict = {ticker['symbol']: Decimal(str(ticker['price'])) for ticker in all_tickers}

            for balance in balances:
                asset = balance['asset']

                # Try different symbol combinations
                potential_symbols = [
                    f"{asset}USDT",
                    f"{asset}BUSD",
                    f"{asset}BTC",
                    f"{asset}ETH"
                ]

                for symbol in potential_symbols:
                    if symbol in ticker_dict:
                        prices[asset] = ticker_dict[symbol]
                        break

                # For stablecoins, assume $1
                if asset in ['USDT', 'USDC', 'BUSD', 'DAI', 'TUSD', 'USDP']:
                    prices[asset] = Decimal('1')

        except Exception as e:
            logger.warning(f"⚠️ Failed to get prices: {e}")

        return prices

    def _process_assets(self, balances: List[Dict], prices: Dict[str, Decimal]) -> List[Dict]:
        """Process and categorize assets with enhanced metadata"""
        processed = []

        # Asset categories
        major_coins = ['BTC', 'ETH', 'BNB', 'ADA', 'DOT', 'SOL', 'MATIC', 'AVAX', 'LINK']
        stablecoins = ['USDT', 'USDC', 'BUSD', 'DAI', 'TUSD', 'USDP', 'FDUSD']

        for balance in balances:
            asset = balance['asset']
            total_amount = Decimal(str(balance['total']))
            free_amount = Decimal(str(balance['free']))
            locked_amount = Decimal(str(balance['locked']))

            # Determine category
            if asset in major_coins:
                category = "major"
            elif asset in stablecoins:
                category = "stable"
            elif total_amount > 0:
                category = "altcoin" if asset not in ['BTC', 'ETH'] else "major"
            else:
                category = "other"

            # Calculate USD value
            price = prices.get(asset, Decimal('0'))
            usd_value = total_amount * price

            processed.append({
                "asset": asset,
                "total_amount": total_amount,
                "free_amount": free_amount,
                "locked_amount": locked_amount,
                "category": category,
                "price_usd": price,
                "value_usd": usd_value,
                "percentage_locked": (locked_amount / total_amount * 100) if total_amount > 0 else Decimal('0'),
                "last_updated": datetime.utcnow().isoformat()
            })

        # Sort by USD value (descending)
        processed.sort(key=lambda x: x['value_usd'], reverse=True)

        return processed
    
    async def _update_portfolio_database(self, user_id: int, assets: List[Dict], db: Session) -> Dict[str, Any]:
        """Update portfolio in database with sync results"""
        try:
            updated_count = 0
            created_count = 0

            # Batch-resolve assets: one query for all known symbols, instead of
            # one query per asset in the loop below.
            symbols = [asset_data['asset'] for asset_data in assets]
            existing_assets = db.query(Asset).filter(Asset.symbol.in_(symbols)).all()
            asset_by_symbol = {a.symbol: a for a in existing_assets}
            for symbol in symbols:
                if symbol not in asset_by_symbol:
                    # Rare path: first time this symbol is seen, still needs its
                    # own insert to get an id.
                    asset_by_symbol[symbol] = get_or_create_asset(db, symbol)

            # Batch-resolve existing holdings for this user across all synced
            # assets in one query, instead of one query per asset in the loop.
            asset_ids = [a.id for a in asset_by_symbol.values()]
            # with_for_update() locks every matched row for the rest of this
            # transaction, so a concurrent order fill (orders.py::_record_fill,
            # which now takes the same lock) updating one of these same
            # holdings blocks here instead of both this sync and that fill
            # reading the same pre-update row and one silently discarding the
            # other's write on commit.
            existing_holdings = db.query(Holding).filter(
                Holding.user_id == user_id,
                Holding.asset_id.in_(asset_ids)
            ).with_for_update().all()
            holding_by_asset_id = {h.asset_id: h for h in existing_holdings}

            for asset_data in assets:
                asset = asset_by_symbol[asset_data['asset']]

                total_qty = asset_data['total_amount']
                free_qty = asset_data['free_amount']
                locked_qty = asset_data['locked_amount']
                price = asset_data['price_usd'] if asset_data['price_usd'] > 0 else None
                value = asset_data['value_usd'] if asset_data['value_usd'] > 0 else None

                existing = holding_by_asset_id.get(asset.id)

                if existing:
                    # Update market-facing fields; preserve cost basis, which a
                    # balance sync cannot recompute (that comes from trade history).
                    existing.total_quantity = total_qty
                    existing.available_quantity = free_qty
                    existing.locked_quantity = locked_qty
                    existing.current_price_usd = price
                    existing.current_value_usd = value
                    if price is not None and existing.total_cost_usd is not None:
                        existing.unrealized_pnl_usd = (value or Decimal('0')) - existing.total_cost_usd
                    updated_count += 1
                else:
                    # New holding: seed cost basis from current value so initial
                    # unrealized P&L is zero until real trades are imported.
                    #
                    # with_for_update() above only locks rows that already
                    # exist, so it can't prevent this sync and a concurrent
                    # order fill (orders.py::_record_fill) both finding no
                    # holding for a brand-new asset and both trying to insert
                    # one. The UNIQUE(user_id, asset_id) constraint turns the
                    # loser into an IntegrityError instead of a silent
                    # duplicate row; a SAVEPOINT catches just that insert and
                    # falls through to updating the row the other transaction
                    # already created, rather than aborting the whole sync.
                    new_holding = Holding(
                        user_id=user_id,
                        asset_id=asset.id,
                        total_quantity=total_qty,
                        available_quantity=free_qty,
                        locked_quantity=locked_qty,
                        average_cost_usd=price or Decimal('0'),
                        total_cost_usd=value or Decimal('0'),
                        current_price_usd=price,
                        current_value_usd=value,
                        unrealized_pnl_usd=Decimal('0'),
                    )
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
                        winner.total_quantity = total_qty
                        winner.available_quantity = free_qty
                        winner.locked_quantity = locked_qty
                        winner.current_price_usd = price
                        winner.current_value_usd = value
                        if price is not None and winner.total_cost_usd is not None:
                            winner.unrealized_pnl_usd = (value or Decimal('0')) - winner.total_cost_usd
                    created_count += 1

            db.commit()
            
            return {
                "updated_assets": updated_count,
                "created_assets": created_count,
                "total_processed": len(assets),
                "total_value_usd": str(sum((asset['value_usd'] for asset in assets), Decimal('0')))
            }
            
        except Exception as e:
            db.rollback()
            raise e

# Global sync service instance
portfolio_sync_service = AdvancedPortfolioSync()

@router.post("/portfolio/sync", response_model=Dict[str, Any])
async def sync_portfolio(
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Trigger comprehensive portfolio sync with Binance
    """
    try:
        result = await portfolio_sync_service.sync_user_portfolio(current_user.id, db)
        log_audit_event(db, current_user.id, "portfolio_sync",
                         f"Portfolio sync for '{current_user.username}': {result.get('message', '')}",
                         entity_type="user", entity_id=current_user.id,
                         success=bool(result.get("success", False)),
                         error_message=None if result.get("success") else str(result.get("message")))
        return result

    except Exception as e:
        logger.error(f"Portfolio sync failed: {str(e)}")
        log_audit_event(db, current_user.id, "portfolio_sync", f"Portfolio sync failed for '{current_user.username}'",
                         entity_type="user", entity_id=current_user.id, success=False, error_message=str(e))
        raise DatabaseError(f"Portfolio sync failed: {str(e)}")

@router.get("/portfolio/sync/status", response_model=Dict[str, Any])
async def get_sync_status(
    current_user: User = Depends(get_current_active_user)
):
    """
    Get current sync status for user
    """
    is_syncing = current_user.id in portfolio_sync_service.sync_in_progress
    
    return {
        "success": True,
        "user_id": current_user.id,
        "sync_in_progress": is_syncing,
        "last_sync_at": current_user.last_sync_at.isoformat() if current_user.last_sync_at else None,
        "last_sync_status": current_user.last_sync_status,
        "sync_error_message": current_user.sync_error_message
    }

@router.get("/portfolio/enhanced", response_model=Dict[str, Any])
async def get_enhanced_portfolio(
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Get enhanced portfolio with categorization and analytics
    """
    try:
        rows = (
            db.query(Holding, Asset.symbol)
            .join(Asset, Holding.asset_id == Asset.id)
            .filter(Holding.user_id == current_user.id)
            .all()
        )

        if not rows:
            return {
                "success": True,
                "message": "No portfolio data found. Run sync first.",
                "portfolios": [],
                "analytics": {}
            }

        # Categorize and analyze
        major_coins = []
        stablecoins = []
        altcoins = []
        others = []
        total_value = Decimal('0')

        for holding, symbol in rows:
            quantity = holding.total_quantity or Decimal('0')
            current_value = holding.current_value_usd or Decimal('0')
            category = categorize_asset(symbol, float(quantity))
            portfolio_data = {
                "symbol": symbol,
                "quantity": quantity,
                "current_price": holding.current_price_usd or Decimal('0'),
                "current_value": current_value,
                "category": category,
                "last_updated": holding.updated_at.isoformat() if holding.updated_at else None
            }

            if category == 'major':
                major_coins.append(portfolio_data)
            elif category == 'stable':
                stablecoins.append(portfolio_data)
            elif category == 'altcoin':
                altcoins.append(portfolio_data)
            else:
                others.append(portfolio_data)

            total_value += current_value

        analytics = {
            "total_value_usd": total_value,
            "asset_counts": {
                "major_coins": len(major_coins),
                "stablecoins": len(stablecoins),
                "altcoins": len(altcoins),
                "others": len(others),
                "total": len(rows)
            },
            "allocation": {
                "major_coins_value": sum((p['current_value'] for p in major_coins), Decimal('0')),
                "stablecoins_value": sum((p['current_value'] for p in stablecoins), Decimal('0')),
                "altcoins_value": sum((p['current_value'] for p in altcoins), Decimal('0')),
                "others_value": sum((p['current_value'] for p in others), Decimal('0'))
            }
        }

        return stringify_decimals({
            "success": True,
            "portfolios": {
                "major_coins": major_coins,
                "stablecoins": stablecoins,
                "altcoins": altcoins,
                "others": others
            },
            "analytics": analytics,
            "last_sync": current_user.last_sync_at.isoformat() if current_user.last_sync_at else None
        })

    except Exception as e:
        logger.error(f"Failed to get enhanced portfolio: {str(e)}")
        raise DatabaseError(f"Failed to get enhanced portfolio: {str(e)}")