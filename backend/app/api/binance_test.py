"""
Binance connection status, account reads and operator controls.

Account routes read the CALLING USER's own connected Binance account.
"""
from fastapi import APIRouter, Depends
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session
from typing import Dict, Any
from decimal import Decimal
import re

from binance.exceptions import BinanceAPIException, BinanceRequestException
from requests.exceptions import RequestException

from core.dependencies import enforce_rate_limit, get_current_active_user, get_db, require_admin, require_not_guest
from core.decimal_utils import stringify_decimals
from core.errors import APIError, ExternalAPIError, NotFoundError, ValidationError, safe_binance_text
from core.guest import is_guest_user
from database.models import User
from services.binance.client import (
    BinanceUnavailableError,
    get_public_client,
    get_user_connection,
    key_warnings,
    public_testnet,
    read_control_flags,
    release_db,
    run_sync,
    set_emergency_disabled,
    single_user_mode,
    user_connection_state,
)
from services.binance.account import get_account_info, get_balances
from services.binance.budget import caller_of, guarded

router = APIRouter()

SYMBOL_PATTERN = re.compile(r"^[A-Z0-9]{5,20}$")


async def _account_call(func, client):
    """Run an account read, mapping Binance failures to structured errors."""
    try:
        return await run_sync(func, client)
    except BinanceAPIException as e:
        raise ExternalAPIError(f"Binance API error: {safe_binance_text(e.message)}", {"binance_code": e.code})
    except (BinanceRequestException, RequestException):
        raise BinanceUnavailableError("Could not reach Binance. Try again shortly.")


async def binance_status(current_user: User, db: Session) -> Dict[str, Any]:
    """
    The caller's own Binance connection state and the global switches.

    `connected` is true only when the caller's stored key has been validated
    against Binance (now, or within the client cache window). Guests have no
    Binance account and are reported as not connected without any Binance call.

    Served at both `/binance/test` and `/binance/status`.
    """
    release_db(db)  # no pooled connection is held while Binance is called
    flags = await run_sync(read_control_flags)
    status = {
        "connected": False,
        "credentials_stored": False,
        "testnet": None,
        "emergency_disabled": flags["emergency_disabled"],
        "maintenance_mode": flags["maintenance_mode"],
        "single_user_mode": single_user_mode(),
    }

    if not is_guest_user(current_user):
        state = user_connection_state(current_user)
        status["credentials_stored"] = state["credentials_stored"]
        status["testnet"] = state["testnet"]
        if state["credentials_stored"]:
            try:
                connection = await get_user_connection(current_user)
                status["connected"] = True
                status["can_trade"] = connection.permissions["can_trade"]
                status["warnings"] = key_warnings(connection.permissions)
            except APIError as e:
                status["error_code"] = e.error_code
                status["error"] = e.message
        elif state.get("reason"):
            status["error_code"] = state["reason"]

    return {
        "success": True,
        "status": status,
        "message": "Binance status retrieved successfully"
    }


@router.get("/binance/test", response_model=Dict[str, Any])
async def test_binance_api(
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """The caller's Binance connection state and the global switches (see
    `binance_status`). This is the path the frontend calls."""
    return await binance_status(current_user, db)


@router.get("/binance/status", response_model=Dict[str, Any], deprecated=True)
async def get_binance_status(
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """Same response as `GET /binance/test`, kept for existing clients. Use
    `/binance/test`."""
    return await binance_status(current_user, db)


@router.post("/binance/test-connection", response_model=Dict[str, Any])
async def test_binance_connection(
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """
    Re-validate the caller's stored key against Binance right now.

    A failed test is reported in the body (`connected: false` with `error_code`),
    not as an HTTP error: the request itself succeeded.
    """
    release_db(db)  # no pooled connection is held while Binance is called
    await run_in_threadpool(enforce_rate_limit, "binance_test", current_user.id, 6, 60)
    try:
        connection = await get_user_connection(current_user, force_refresh=True)
    except APIError as e:
        return {
            "success": False,
            "connected": False,
            "error_code": e.error_code,
            "error": e.message,
            "message": "Binance connection test failed"
        }

    return {
        "success": True,
        "connected": True,
        "testnet": connection.testnet,
        "account_type": connection.account_type,
        "permissions": {
            "can_trade": connection.permissions["can_trade"],
            "can_withdraw": connection.permissions["can_withdraw"],
            "source": connection.permissions["source"],
        },
        "warnings": key_warnings(connection.permissions),
        "message": f"Successfully connected to Binance {'Testnet' if connection.testnet else 'Mainnet'}"
    }

@router.get("/binance/account", response_model=Dict[str, Any])
async def get_binance_account_info(
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """
    The caller's own Binance account information
    """
    release_db(db)  # no pooled connection is held while Binance is called
    connection = await get_user_connection(current_user)
    account_info = await _account_call(get_account_info, connection.client)

    return {
        "success": True,
        "account": account_info,
        "testnet": connection.testnet,
        "message": "Account information retrieved successfully"
    }

@router.get("/binance/balances", response_model=Dict[str, Any])
async def get_binance_balances(
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """
    The caller's own non-zero Binance balances
    """
    release_db(db)  # no pooled connection is held while Binance is called
    connection = await get_user_connection(current_user)
    balances = await _account_call(get_balances, connection.client)

    return stringify_decimals({
        "success": True,
        "balances": balances,
        "total_assets": len(balances),
        "testnet": connection.testnet,
        "message": "Balances retrieved successfully"
    })

@router.get("/binance/test-data", response_model=Dict[str, Any])
async def get_test_data_info(
    current_user: User = Depends(get_current_active_user)
):
    """
    Get information about testnet test data and how to get more
    """
    return {
        "success": True,
        "testnet_info": {
            "faucet_url": "https://testnet.binance.vision/",
            "description": "Get free test funds from the Binance Testnet faucet",
            "available_assets": ["BTC", "ETH", "BNB", "USDT", "ADA", "DOT"],
            "instructions": [
                "1. Go to https://testnet.binance.vision/",
                "2. Login with your testnet account",
                "3. Navigate to 'Faucet' section",
                "4. Request test funds for different cryptocurrencies",
                "5. Use these funds to test portfolio tracking"
            ]
        },
        "message": "Testnet information retrieved successfully"
    }

@router.post("/binance/emergency-disable", response_model=Dict[str, Any])
async def emergency_disable_binance(
    current_user: User = Depends(require_admin)
):
    """
    Emergency disable Binance API access (admin only). Stored in Redis, so it
    applies to every worker immediately and survives a restart.
    """
    await run_sync(set_emergency_disabled, True)

    return {
        "success": True,
        "message": "🚨 EMERGENCY: Binance API access has been DISABLED",
        "disabled": True
    }

@router.post("/binance/emergency-enable", response_model=Dict[str, Any])
async def emergency_enable_binance(
    current_user: User = Depends(require_admin)
):
    """Re-enable Binance API access after an emergency disable (admin only).

    Cannot override EMERGENCY_DISABLE_BINANCE=true in the environment; `disabled`
    reports the state actually in force.
    """
    await run_sync(set_emergency_disabled, False)
    flags = await run_sync(read_control_flags)

    return {
        "success": True,
        "message": (
            "Binance API access is still disabled by EMERGENCY_DISABLE_BINANCE in the environment"
            if flags["emergency_disabled"] else "Binance API access has been RE-ENABLED"
        ),
        "disabled": flags["emergency_disabled"]
    }

@router.get("/binance/prices/{symbol}", response_model=Dict[str, Any])
async def get_symbol_price(
    symbol: str,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """
    Current price for a trading symbol (public data, no account involved)
    """
    release_db(db)  # no pooled connection is held while Binance is called
    symbol = symbol.strip().upper()
    if not SYMBOL_PATTERN.match(symbol):
        raise ValidationError("symbol must be 5-20 letters or digits, e.g. BTCUSDT")

    client = guarded(await get_public_client(), caller_of(current_user))
    try:
        ticker = await run_sync(client.get_symbol_ticker, symbol=symbol)
    except BinanceAPIException as e:
        if e.code in (-1121, -1100):
            raise NotFoundError(f"Unknown symbol: {symbol}")
        raise ExternalAPIError(f"Binance API error: {safe_binance_text(e.message)}", {"binance_code": e.code})
    except (BinanceRequestException, RequestException):
        raise BinanceUnavailableError("Could not reach Binance. Try again shortly.")

    return {
        "success": True,
        "symbol": symbol,
        "price": str(Decimal(str(ticker['price']))),
        "testnet": public_testnet(),
        "message": f"Price for {symbol} retrieved successfully"
    }
