"""
Real-time Price Updates Service
WebSocket-based real-time price streaming, backed by the Phase 6 pipeline:
Binance WS (`data_pipeline/live_stream.py`) -> Redis Stream `price_ticks` ->
this router's reader -> connected WebSocket clients. Also written into
`price_history`/`CurrentPrice` by `data_pipeline/stream_writer.py`.

Ticks arrive from Redis, which is shared: each worker reads the whole stream
itself (plain XREAD, no consumer group, so no worker takes ticks away from
another) and fans them out to its own local WebSocket connections. Only the
connection registry stays per-process (a WebSocket is inherently tied to the
worker that accepted it).
"""
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session
from typing import Dict, Any, Iterable, List, Optional, Set
import asyncio
import json
import logging
import re
import uuid
from datetime import datetime

from core.dependencies import get_db, get_current_active_user, resolve_user_from_token
from core.errors import AuthenticationError
from core.redis_streams import redis_streams, to_pair_symbol
from database.connection import SessionLocal
from database.models import User, Holding, Asset, CurrentPrice

router = APIRouter()
logger = logging.getLogger(__name__)

MAX_SUBSCRIPTIONS_PER_CONNECTION = 100
MAX_CLIENT_MESSAGE_CHARS = 16_384
# A client that stops reading must not stall the fan-out to everyone else.
SEND_TIMEOUT_SECONDS = 5
_PAIR_SYMBOL_RE = re.compile(r"[A-Z0-9]{2,24}")


def normalize_symbols(raw: Any) -> List[str]:
    """Client-supplied symbols -> unique, uppercased, well-formed pair symbols."""
    if not isinstance(raw, (list, tuple, set)):
        return []
    symbols = []
    for item in raw:
        if not isinstance(item, str):
            continue
        symbol = item.strip().upper()
        if _PAIR_SYMBOL_RE.fullmatch(symbol) and symbol not in symbols:
            symbols.append(symbol)
    return symbols


def _query_portfolio_symbols(user_id: int, db: Session) -> List[str]:
    holdings = (
        db.query(Asset.symbol)
        .join(Holding, Holding.asset_id == Asset.id)
        .filter(
            Holding.user_id == user_id,
            Holding.total_quantity > 0,
        )
        .all()
    )
    return sorted({pair for (asset_symbol,) in holdings if (pair := to_pair_symbol(asset_symbol))})


def _authenticate_stream_user(token: str) -> tuple:
    """Validate a WebSocket token and load that user's portfolio symbols.

    Synchronous and self-contained so it can run in the threadpool with a
    session that is returned to the pool before the socket's long-lived loop
    starts; a socket must not hold a pooled DB connection for its lifetime.
    """
    db = SessionLocal()
    try:
        user = resolve_user_from_token(token, db)
        if not user.is_active:
            raise AuthenticationError("User account is disabled")
        if not user.is_verified and not getattr(user, "is_guest", False):
            raise AuthenticationError("Email address not verified")
        return user.id, _query_portfolio_symbols(user.id, db)
    finally:
        db.close()


class RealTimePriceManager:
    """Manage real-time price updates and WebSocket connections for this worker.

    Everything is keyed by a per-socket connection id: one user can hold many
    sockets at once (several tabs, and every demo session shares the one guest
    user), each with its own subscriptions.
    """

    def __init__(self):
        self.active_connections: Dict[str, WebSocket] = {}
        self.connection_users: Dict[str, int] = {}
        self.connection_subscriptions: Dict[str, Set[str]] = {}
        self.price_cache: Dict[str, Dict] = {}
        self.redis_listener_task: Optional[asyncio.Task] = None

    async def connect_user(self, websocket: WebSocket, user_id: int) -> str:
        """Accept a socket and register it under a new unique connection id."""
        await websocket.accept()
        connection_id = uuid.uuid4().hex
        self.active_connections[connection_id] = websocket
        self.connection_users[connection_id] = user_id
        self.connection_subscriptions[connection_id] = set()

        logger.info(f"✅ User {user_id} connected for real-time prices")
        return connection_id

    async def disconnect_user(self, connection_id: str) -> None:
        """Forget one connection. Safe to call more than once."""
        self.connection_subscriptions.pop(connection_id, None)
        user_id = self.connection_users.pop(connection_id, None)
        if self.active_connections.pop(connection_id, None) is not None:
            logger.info(f"❌ User {user_id} disconnected from real-time prices")

    def subscribe(self, connection_id: str, symbols: Any) -> List[str]:
        """Add symbols to one connection, up to the per-connection cap. `symbols`
        may be raw client input; anything malformed is ignored.

        Returns the symbols the connection is subscribed to as a result of this
        call (already-subscribed ones included, over-the-cap ones left out).
        """
        subscriptions = self.connection_subscriptions.get(connection_id)
        if subscriptions is None:
            return []
        accepted = []
        for symbol in normalize_symbols(symbols):
            if symbol not in subscriptions:
                if len(subscriptions) >= MAX_SUBSCRIPTIONS_PER_CONNECTION:
                    continue
                subscriptions.add(symbol)
            accepted.append(symbol)
        return accepted

    def subscribe_user(self, user_id: int, symbols: Iterable[str]) -> int:
        """Add symbols to every connection this user has on this worker."""
        symbols = list(symbols)
        connection_ids = [cid for cid, uid in self.connection_users.items() if uid == user_id]
        for connection_id in connection_ids:
            self.subscribe(connection_id, symbols)
        return len(connection_ids)

    def user_symbols(self, user_id: int) -> Set[str]:
        """Union of the symbols subscribed across this user's local connections."""
        symbols: Set[str] = set()
        for connection_id, uid in self.connection_users.items():
            if uid == user_id:
                symbols |= self.connection_subscriptions.get(connection_id, set())
        return symbols

    async def get_portfolio_symbols(self, user_id: int, db: Session) -> List[str]:
        """Get symbols from user's portfolio for automatic subscription"""
        return _query_portfolio_symbols(user_id, db)

    def start_redis_listener(self):
        """Start this worker's Redis Streams reader, once."""
        if self.redis_listener_task is None or self.redis_listener_task.done():
            self.redis_listener_task = asyncio.create_task(self._redis_listener_loop())

    async def _redis_listener_loop(self):
        """Read price_ticks and fan matching updates out to local WebSocket clients."""
        logger.info("🔌 Started Redis tick listener")
        # Only ticks published from now on are "live": the stream also holds
        # hours of backlog for the DB writer, which must not be replayed to
        # clients as current prices.
        last_id = None

        while True:
            try:
                if last_id is None:
                    last_id = await redis_streams.latest_id()
                entries, last_id = await redis_streams.read_new(last_id, count=100, block_ms=2000)
                for _message_id, payload in entries:
                    try:
                        symbol = payload["symbol"]
                        price = float(payload["price"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if not symbol or not isinstance(symbol, str):
                        continue

                    price_data = {
                        "symbol": symbol,
                        "price": price,
                        "timestamp": payload.get("timestamp") or datetime.utcnow().isoformat(),
                    }
                    self.price_cache[symbol] = price_data
                    await self._broadcast_price_update(symbol, price_data)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"❌ Redis tick listener error: {e}")
                await asyncio.sleep(2)

    async def _broadcast_price_update(self, symbol: str, price_data: Dict):
        """Broadcast price update to this worker's subscribed connections"""
        text = json.dumps({
            "type": "price_update",
            "data": price_data
        })

        # Snapshot: sockets connect and disconnect while the sends below await.
        for connection_id, websocket in list(self.active_connections.items()):
            if symbol not in self.connection_subscriptions.get(connection_id, ()):
                continue
            try:
                await asyncio.wait_for(websocket.send_text(text), timeout=SEND_TIMEOUT_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"⚠️ Dropping price-stream connection {connection_id}: send failed ({e!r})")
                await self.disconnect_user(connection_id)
                try:
                    await websocket.close(code=1011)
                except Exception:
                    pass  # already closed

    async def get_current_prices(self, symbols: List[str], db: Session) -> Dict[str, Dict]:
        """Get current prices for symbols — from the in-memory tick cache first,
        falling back to the DB's CurrentPrice (kept live by the stream writer)."""
        result = {}
        base_symbols = {s: s[:-4] if s.endswith("USDT") else s for s in symbols}
        missing = []

        for symbol in symbols:
            if symbol in self.price_cache:
                result[symbol] = self.price_cache[symbol]
            else:
                missing.append(symbol)

        if missing:
            missing_bases = {base_symbols[s] for s in missing}
            rows = (
                db.query(Asset.symbol, CurrentPrice.price_usd, CurrentPrice.last_updated)
                .join(CurrentPrice, CurrentPrice.asset_id == Asset.id)
                .filter(Asset.symbol.in_(missing_bases))
                .all()
            )
            price_by_base = {symbol: (price, updated) for symbol, price, updated in rows}
            for symbol in missing:
                base = base_symbols[symbol]
                if base in price_by_base:
                    price, updated = price_by_base[base]
                    result[symbol] = {
                        "symbol": symbol,
                        "price": float(price),
                        "timestamp": updated.isoformat() if updated else datetime.utcnow().isoformat(),
                    }

        return result


# Global price manager instance (per-worker)
price_manager = RealTimePriceManager()


@router.websocket("/prices/stream")
async def websocket_price_stream(
    websocket: WebSocket,
    token: str,
):
    """
    WebSocket endpoint for real-time price streaming
    Usage: ws://localhost:8000/api/prices/stream?token=YOUR_JWT_TOKEN

    The token travels in the query string because browsers cannot set headers
    on a WebSocket; it gets the same checks as an HTTP bearer token.
    """
    connection_id = None

    # Authenticate before accepting. A rejected token closes with policy-violation.
    try:
        user_id, portfolio_symbols = await run_in_threadpool(_authenticate_stream_user, token)
    except AuthenticationError as e:
        logger.warning(f"⚠️ Rejected price-stream WebSocket: {e.message}")
        await websocket.close(code=1008)
        return
    except Exception as e:
        logger.error(f"❌ Price-stream WebSocket authentication failed: {type(e).__name__}: {e}")
        await websocket.close(code=1011)
        return

    try:
        price_manager.start_redis_listener()
        connection_id = await price_manager.connect_user(websocket, user_id)
        subscribed = price_manager.subscribe(connection_id, portfolio_symbols)

        # Send initial connection confirmation
        await websocket.send_text(json.dumps({
            "type": "connection_established",
            "message": "Connected to real-time price stream",
            "subscribed_symbols": subscribed
        }))

        # Keep connection alive and handle client messages
        while True:
            try:
                data = await websocket.receive_text()
            except WebSocketDisconnect:
                break

            if len(data) > MAX_CLIENT_MESSAGE_CHARS:
                await websocket.close(code=1009)  # message too big
                break
            try:
                message = json.loads(data)
            except ValueError:
                message = None
            if not isinstance(message, dict):
                await websocket.send_text(json.dumps({"type": "error", "message": "Invalid message"}))
                continue

            if message.get("type") == "subscribe":
                symbols = price_manager.subscribe(connection_id, message.get("symbols"))
                await websocket.send_text(json.dumps({
                    "type": "subscription_confirmed",
                    "symbols": symbols
                }))

            elif message.get("type") == "ping":
                await websocket.send_text(json.dumps({"type": "pong"}))

    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.error(f"❌ WebSocket connection error: {e}")

    finally:
        if connection_id:
            await price_manager.disconnect_user(connection_id)

@router.get("/prices/current", response_model=Dict[str, Any])
async def get_current_prices(
    symbols: str = None,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Get current prices for specified symbols or user's portfolio
    """
    try:
        if symbols:
            symbol_list = normalize_symbols(symbols.split(','))[:MAX_SUBSCRIPTIONS_PER_CONNECTION]
        else:
            # Get from user's portfolio
            symbol_list = await price_manager.get_portfolio_symbols(current_user.id, db)

        if not symbol_list:
            return {
                "success": True,
                "message": "No symbols to get prices for",
                "prices": {}
            }

        prices = await price_manager.get_current_prices(symbol_list, db)

        return {
            "success": True,
            "prices": prices,
            "symbols_requested": symbol_list,
            "symbols_found": len(prices),
            "timestamp": datetime.utcnow().isoformat()
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get prices: {str(e)}")

@router.get("/prices/stream/status", response_model=Dict[str, Any])
async def get_stream_status(
    current_user: User = Depends(get_current_active_user)
):
    """
    Get real-time streaming status
    """
    listener_running = price_manager.redis_listener_task is not None and not price_manager.redis_listener_task.done()
    return {
        "success": True,
        "status": {
            "streaming_active": listener_running,
            "active_connections": len(price_manager.active_connections),
            "subscribed_users": len(set(price_manager.connection_users.values())),
            "cached_prices": len(price_manager.price_cache),
            "user_subscriptions": len(price_manager.user_symbols(current_user.id))
        }
    }

@router.post("/prices/portfolio-watch", response_model=Dict[str, Any])
async def start_portfolio_price_watch(
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Start price watching for user's entire portfolio
    """
    try:
        # Get user's portfolio symbols
        portfolio_symbols = await price_manager.get_portfolio_symbols(current_user.id, db)

        if not portfolio_symbols:
            return {
                "success": False,
                "message": "No portfolio assets found to watch",
                "symbols": []
            }

        # Subscriptions belong to sockets, so this refreshes the ones this
        # user already has open on this worker; a socket opened later picks
        # up the portfolio by itself when it connects.
        price_manager.start_redis_listener()
        price_manager.subscribe_user(current_user.id, portfolio_symbols)

        return {
            "success": True,
            "message": f"Started price watching for {len(portfolio_symbols)} symbols",
            "symbols": portfolio_symbols,
            "websocket_url": "/api/prices/stream"
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to start price watch: {str(e)}")
