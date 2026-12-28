#!/usr/bin/env python3
"""
Read-only views of the caller's orders and fills, straight from Binance: open
orders, order history, and executed trades for a symbol.

VaultX analyses a portfolio; it does not trade. Nothing here, or anywhere else
in the application, places, changes or cancels an order
(tests/test_orders.py checks that).

Every route reads the CALLING USER's own connected Binance account (their
stored credentials, testnet or mainnet as they connected it). A user with no
connected account gets BINANCE_NOT_CONNECTED; guests are refused.
"""
from fastapi import APIRouter, Depends, Query
from typing import Dict, Any, Optional
import re

from sqlalchemy.orm import Session

from core.dependencies import get_db, require_not_guest
from core.errors import ValidationError
from database.models import User
from services.binance.client import get_user_client, release_db, run_sync

router = APIRouter()

SYMBOL_PATTERN = re.compile(r"^[A-Z0-9]{5,20}$")


def clean_symbol(symbol: str) -> str:
    symbol = (symbol or "").strip().upper()
    if not SYMBOL_PATTERN.match(symbol):
        raise ValidationError("symbol must be 5-20 letters or digits, e.g. BTCUSDT")
    return symbol


@router.get("/orders/open", response_model=Dict[str, Any])
async def get_open_orders(
    symbol: Optional[str] = Query(None),
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Currently open (unfilled) orders on the caller's account."""
    release_db(db)
    kwargs = {"symbol": clean_symbol(symbol)} if symbol else {}
    client = await get_user_client(current_user)
    orders = await run_sync(client.get_open_orders, **kwargs)
    return {
        "success": True,
        "orders": orders,
        "count": len(orders),
    }


@router.get("/orders/history", response_model=Dict[str, Any])
async def get_order_history(
    symbol: str = Query(..., description="Order history requires a symbol"),
    limit: int = Query(50, ge=1, le=1000),
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Full order history (all statuses) for a symbol, straight from the caller's Binance account."""
    release_db(db)
    symbol = clean_symbol(symbol)
    client = await get_user_client(current_user)
    orders = await run_sync(client.get_all_orders, symbol=symbol, limit=limit)
    return {
        "success": True,
        "symbol": symbol,
        "orders": orders,
        "count": len(orders),
    }


@router.get("/orders/trades", response_model=Dict[str, Any])
async def get_trade_fills(
    symbol: str = Query(..., description="Trade history requires a symbol"),
    limit: int = Query(50, ge=1, le=1000),
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Executed trade fills for a symbol, straight from the caller's Binance account."""
    release_db(db)
    symbol = clean_symbol(symbol)
    client = await get_user_client(current_user)
    trades = await run_sync(client.get_my_trades, symbol=symbol, limit=limit)
    return {
        "success": True,
        "symbol": symbol,
        "trades": trades,
        "count": len(trades),
    }
