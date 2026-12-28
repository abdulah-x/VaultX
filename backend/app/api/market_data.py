#!/usr/bin/env python3
"""
Live Binance market data endpoints: order book depth, recent public trades,
klines/candlesticks, 24hr ticker stats, and symbol trading rules.

These are public data: they use a keyless client and never touch any account.
All Binance calls are offloaded via run_sync (services.binance.client) since
python-binance is fully synchronous.
"""
from fastapi import APIRouter, Depends, Query
from typing import Dict, Any, List, Optional, Tuple
from decimal import Decimal
import asyncio
import re
import statistics
import time

from binance.exceptions import BinanceAPIException, BinanceRequestException
from requests.exceptions import RequestException

from core.dependencies import get_current_active_user
from core.errors import ExternalAPIError, NotFoundError, ValidationError, safe_binance_text
from core.decimal_utils import stringify_decimals
from database.models import User
from services.binance.budget import caller_of, guarded
from services.binance.client import (
    BinanceUnavailableError,
    get_public_client,
    load_exchange_symbols,
    public_testnet,
    run_sync,
)

router = APIRouter()

SYMBOL_PATTERN = re.compile(r"^[A-Z0-9]{5,20}$")
KLINE_INTERVALS = (
    "1s", "1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h",
    "1d", "3d", "1w", "1M",
)
# Binance codes for a symbol it does not know or cannot parse.
_BAD_SYMBOL_CODES = {-1121, -1100}


def clean_symbol(symbol: str) -> str:
    symbol = (symbol or "").strip().upper()
    if not SYMBOL_PATTERN.match(symbol):
        raise ValidationError("symbol must be 5-20 letters or digits, e.g. BTCUSDT")
    return symbol


# ── Short TTL cache for public market data ──────────────────────────────────
#
# Every request used to be its own Binance round trip (200-600 ms), so a page
# that polls an order book, or several users watching the same symbol, paid for
# and waited on identical calls. Answers are reused for a moment instead: long
# enough to share, short enough that the data still reads as live. Per process,
# successes only -- a failed call is never remembered.
ORDERBOOK_TTL_SECONDS = 1.5
TRADES_TTL_SECONDS = 5.0  # the dearest of these calls (request weight 25)
TICKER_TTL_SECONDS = 2.0
_KLINES_TTL_SECONDS = {"1s": 1.0, "1m": 5.0, "3m": 10.0, "5m": 10.0, "15m": 20.0, "30m": 20.0}
_KLINES_TTL_HOURLY = 30.0   # 1h .. 12h candles
_KLINES_TTL_DAILY = 60.0    # 1d and longer
_CACHE_MAX_ENTRIES = 512
# Expired answers are dropped this often. Without it they stayed until the
# table was full: up to 512 order books (1,000 levels a side each) per process,
# seconds-old and never read again.
_CACHE_SWEEP_SECONDS = 5.0
_cache_sweep = {"next": 0.0}

_CacheKey = Tuple[Any, ...]
_market_cache: Dict[_CacheKey, Tuple[float, Any]] = {}
# One Binance call per key at a time; concurrent identical requests await it.
_market_in_flight: Dict[_CacheKey, "asyncio.Future"] = {}


def klines_ttl(interval: str) -> float:
    if interval in _KLINES_TTL_SECONDS:
        return _KLINES_TTL_SECONDS[interval]
    return _KLINES_TTL_HOURLY if interval.endswith("h") else _KLINES_TTL_DAILY


def _remember(key: _CacheKey, value: Any, ttl: float) -> None:
    now = time.monotonic()
    if len(_market_cache) >= _CACHE_MAX_ENTRIES or now >= _cache_sweep["next"]:
        _cache_sweep["next"] = now + _CACHE_SWEEP_SECONDS
        for stale in [k for k, (expires, _) in _market_cache.items() if expires <= now]:
            _market_cache.pop(stale, None)
        if len(_market_cache) >= _CACHE_MAX_ENTRIES:
            _market_cache.clear()
    _market_cache[key] = (now + ttl, value)


async def _fetch(client, method: str, symbol: str, kwargs: Dict[str, Any]):
    try:
        return await run_sync(getattr(client, method), symbol=symbol, **kwargs)
    except BinanceAPIException as e:
        if e.code in _BAD_SYMBOL_CODES:
            raise NotFoundError(f"Unknown symbol: {symbol}")
        raise ExternalAPIError(f"Binance API error: {safe_binance_text(e.message)}", {"binance_code": e.code})
    except (BinanceRequestException, RequestException):
        raise BinanceUnavailableError("Could not reach Binance. Try again shortly.")


async def public_call(method: str, symbol: str, user: User, ttl: float = 0, **kwargs):
    """Call a public market-data method for a symbol on the keyless client,
    turning Binance's failures into structured errors.

    With `ttl`, a successful answer is reused for that many seconds for the same
    method, symbol and arguments. The result is shared between callers: treat it
    as read-only. A call that is really sent is charged to `user`'s share of the
    request allowance.
    """
    # Always resolved first: this is where the kill switch / maintenance flag
    # is checked, and a cached answer must not outlive it.
    client = guarded(await get_public_client(), caller_of(user))
    if ttl <= 0:
        return await _fetch(client, method, symbol, kwargs)

    key = (method, symbol, tuple(sorted(kwargs.items())))
    entry = _market_cache.get(key)
    if entry is not None and entry[0] > time.monotonic():
        return entry[1]

    pending = _market_in_flight.get(key)
    if pending is None:
        pending = asyncio.ensure_future(_fetch(client, method, symbol, kwargs))
        _market_in_flight[key] = pending

        def _settle(done: "asyncio.Future", key=key, ttl=ttl) -> None:
            _market_in_flight.pop(key, None)
            # Reading the exception marks it retrieved even if every waiter left.
            if not done.cancelled() and done.exception() is None:
                _remember(key, done.result(), ttl)

        pending.add_done_callback(_settle)
    # Shielded: one client disconnecting must not cancel the call for the rest.
    return await asyncio.shield(pending)


async def order_book(symbol: str, limit: int, user: User) -> Dict[str, Any]:
    """Depth with `limit` levels a side, cut from one of the three sizes that
    Binance prices differently: asking for 101, 102, 103 levels in turn would
    otherwise be a new call each time."""
    size = next(s for s in (100, 500, 1000) if limit <= s)
    depth = await public_call("get_order_book", symbol, user, ttl=ORDERBOOK_TTL_SECONDS, limit=size)
    return {**depth, "bids": depth.get("bids", [])[:limit], "asks": depth.get("asks", [])[:limit]}


@router.get("/market/orderbook/{symbol}", response_model=Dict[str, Any])
async def get_order_book(
    symbol: str,
    limit: int = Query(20, ge=5, le=1000, description="Depth levels per side"),
    current_user: User = Depends(get_current_active_user),
):
    """Live order book depth (bids/asks) for a symbol."""
    symbol = clean_symbol(symbol)
    depth = await order_book(symbol, limit, current_user)
    return {
        "success": True,
        "symbol": symbol,
        "last_update_id": depth.get("lastUpdateId"),
        "bids": depth.get("bids", []),
        "asks": depth.get("asks", []),
    }


@router.get("/market/trades/{symbol}", response_model=Dict[str, Any])
async def get_recent_trades(
    symbol: str,
    limit: int = Query(20, ge=1, le=1000),
    current_user: User = Depends(get_current_active_user),
):
    """Recent public trades for a symbol (not the current user's own trades)."""
    symbol = clean_symbol(symbol)
    trades = await public_call("get_recent_trades", symbol, current_user, ttl=TRADES_TTL_SECONDS, limit=limit)
    return {
        "success": True,
        "symbol": symbol,
        "trades": trades,
        "count": len(trades),
    }


@router.get("/market/klines/{symbol}", response_model=Dict[str, Any])
async def get_klines(
    symbol: str,
    interval: str = Query("1h", description="e.g. 1m, 5m, 1h, 4h, 1d"),
    limit: int = Query(100, ge=1, le=1000),
    current_user: User = Depends(get_current_active_user),
):
    """Candlestick data for a symbol."""
    symbol = clean_symbol(symbol)
    if interval not in KLINE_INTERVALS:
        raise ValidationError(f"interval must be one of {', '.join(KLINE_INTERVALS)}")
    raw = await public_call(
        "get_klines", symbol, current_user, ttl=klines_ttl(interval), interval=interval, limit=limit
    )
    candles = [
        {
            "open_time": k[0],
            "open": k[1],
            "high": k[2],
            "low": k[3],
            "close": k[4],
            "volume": k[5],
            "close_time": k[6],
            "trades": k[8],
        }
        for k in raw
    ]
    return {
        "success": True,
        "symbol": symbol,
        "interval": interval,
        "candles": candles,
    }


@router.get("/market/ticker/{symbol}", response_model=Dict[str, Any])
async def get_24h_ticker(
    symbol: str,
    current_user: User = Depends(get_current_active_user),
):
    """24hr price change stats for a symbol."""
    symbol = clean_symbol(symbol)
    ticker = await public_call("get_ticker", symbol, current_user, ttl=TICKER_TTL_SECONDS)
    return {
        "success": True,
        "symbol": symbol,
        "last_price": ticker.get("lastPrice"),
        "price_change": ticker.get("priceChange"),
        "price_change_percent": ticker.get("priceChangePercent"),
        "high_price": ticker.get("highPrice"),
        "low_price": ticker.get("lowPrice"),
        "volume": ticker.get("volume"),
        "quote_volume": ticker.get("quoteVolume"),
        "trade_count": ticker.get("count"),
    }


@router.get("/market/symbol-info/{symbol}", response_model=Dict[str, Any])
async def get_symbol_trading_rules(
    symbol: str,
    current_user: User = Depends(get_current_active_user),
):
    """Exchange trading rules for a symbol (tick size, lot size, min notional, etc.)."""
    symbol = clean_symbol(symbol)
    # From the shared symbol table (cached for an hour in services.binance.client)
    # rather than `get_symbol_info`, which downloads the entire exchangeInfo
    # document on every call to pick one symbol out of it.
    testnet = public_testnet()
    client = guarded(await get_public_client(testnet), caller_of(current_user))
    try:
        symbols = await run_sync(load_exchange_symbols, client, testnet)
    except BinanceAPIException as e:
        if e.code in _BAD_SYMBOL_CODES:
            raise NotFoundError(f"Unknown symbol: {symbol}")
        raise ExternalAPIError(f"Binance API error: {safe_binance_text(e.message)}", {"binance_code": e.code})
    except (BinanceRequestException, RequestException):
        raise BinanceUnavailableError("Could not reach Binance. Try again shortly.")

    info = symbols.get(symbol)
    if not info:
        raise NotFoundError(f"Unknown symbol: {symbol}")

    return {
        "success": True,
        "symbol": info.get("symbol"),
        "status": info.get("status"),
        "base_asset": info.get("base"),
        "quote_asset": info.get("quote"),
        "filters": info.get("filters", {}),
    }


def _analyze_side(levels: List, buckets: int, wall_sigma: float) -> Dict[str, Any]:
    """Aggregate one order-book side into total volume, a volume-by-price profile,
    and 'walls' — levels whose size is far above the side's average."""
    parsed = [(Decimal(str(p)), Decimal(str(q))) for p, q in levels]
    if not parsed:
        return {"total_volume": Decimal('0'), "levels": 0, "walls": [], "profile": []}

    qtys = [float(q) for _, q in parsed]
    total = sum((q for _, q in parsed), Decimal('0'))
    mean = statistics.mean(qtys)
    std = statistics.pstdev(qtys) if len(qtys) > 1 else 0.0
    threshold = mean + wall_sigma * std

    walls = sorted(
        [{"price": p, "quantity": q} for p, q in parsed if threshold > 0 and float(q) > threshold],
        key=lambda w: w["quantity"], reverse=True,
    )[:10]

    # Volume-by-price histogram across the side's price range.
    prices = [float(p) for p, _ in parsed]
    lo, hi = min(prices), max(prices)
    profile = []
    if hi > lo:
        width = (hi - lo) / buckets
        sums = [Decimal('0')] * buckets
        for p, q in parsed:
            idx = min(int((float(p) - lo) / width), buckets - 1)
            sums[idx] += q
        profile = [
            {
                "price_low": Decimal(str(round(lo + i * width, 8))),
                "price_high": Decimal(str(round(lo + (i + 1) * width, 8))),
                "volume": sums[i],
            }
            for i in range(buckets)
        ]

    return {"total_volume": total, "levels": len(parsed), "walls": walls, "profile": profile}


@router.get("/market/volume-profile/{symbol}", response_model=Dict[str, Any])
async def get_volume_profile(
    symbol: str,
    limit: int = Query(500, ge=50, le=1000, description="Depth levels per side to analyze"),
    buckets: int = Query(10, ge=2, le=50, description="Price buckets for the volume profile"),
    wall_sigma: float = Query(2.0, ge=1.0, le=5.0, description="Std-devs above mean to flag a wall"),
    current_user: User = Depends(get_current_active_user),
):
    """Aggregate live order-book depth into a volume-by-price profile and flag
    buy walls (large bids = support) and sell walls (large asks = resistance)."""
    symbol = clean_symbol(symbol)
    depth = await order_book(symbol, limit, current_user)

    bids = _analyze_side(depth.get("bids", []), buckets, wall_sigma)
    asks = _analyze_side(depth.get("asks", []), buckets, wall_sigma)

    best_bid = Decimal(str(depth["bids"][0][0])) if depth.get("bids") else None
    best_ask = Decimal(str(depth["asks"][0][0])) if depth.get("asks") else None
    mid = ((best_bid + best_ask) / 2) if (best_bid is not None and best_ask is not None) else None
    spread = (best_ask - best_bid) if (best_bid is not None and best_ask is not None) else None

    return stringify_decimals({
        "success": True,
        "symbol": symbol,
        "mid_price": mid,
        "spread": spread,
        "buy_walls": bids["walls"],
        "sell_walls": asks["walls"],
        "bids": {"total_volume": bids["total_volume"], "levels": bids["levels"], "profile": bids["profile"]},
        "asks": {"total_volume": asks["total_volume"], "levels": asks["levels"], "profile": asks["profile"]},
    })
