from fastapi import FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import SQLAlchemyError
from binance.exceptions import BinanceAPIException
from starlette.datastructures import MutableHeaders
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime
import asyncio
import logging
import time
import uvicorn
import sys
import os
import uuid

logger = logging.getLogger(__name__)

# Add the app directory to Python path
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from core.config import settings
from core.errors import (
    APIError, api_error_handler, validation_error_handler,
    http_exception_handler, database_error_handler, 
    binance_error_handler, general_exception_handler
)

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup/shutdown hook.

    Replaces @app.on_event("startup"), which FastAPI has deprecated and plans to
    remove. The names referenced below are defined further down this module; that
    is fine because the body only executes once the module has fully imported.
    """
    task = None

    # Off by default. The API runs multiple uvicorn workers and this hook fires in
    # each worker process, so an in-API producer would open one Binance
    # subscription per worker and XADD every tick that many times. Ingestion lives
    # in the dedicated `price-ingest` compose service; see its note there.
    if (
        os.getenv("RUN_PRICE_INGESTION_IN_API", "false").lower() == "true"
        and REALTIME_PRICES_AVAILABLE
    ):
        try:
            task = asyncio.create_task(_supervised_stream_ticks())
            print("✅ Live price ingestion task started (in-API mode)")
        except Exception as e:
            print(f"⚠️ Live price ingestion failed to start: {e}")

    yield

    # Cancel on shutdown so a reload or SIGTERM doesn't leave the Binance socket
    # and its retry loop running against a half-torn-down event loop.
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


# Create FastAPI application
app = FastAPI(
    title=settings.app_name,
    version=settings.version,
    description="A comprehensive crypto portfolio management API with JWT authentication",
    debug=settings.debug,
    lifespan=lifespan,
)

# Middleware is written as plain ASGI classes rather than with the
# app.middleware("http") decorator. The decorator wraps each one in Starlette's
# BaseHTTPMiddleware, which runs the rest of the stack in a separate task and
# relays every response through an in-memory stream: two of those cost a
# measurable slice of every request and buy nothing here.
#
# Order matters and is the reverse of registration: the middleware added LAST
# is outermost. Registered below as request id, guest guard, CORS, gzip, so a
# request passes gzip -> CORS -> guest guard -> request id -> router.
class RequestIDMiddleware:
    """Give each request a unique id: `request.state.request_id` + X-Request-ID."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = str(uuid.uuid4())
        scope.setdefault("state", {})["request_id"] = request_id

        async def send_with_request_id(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        await self.app(scope, receive, send_with_request_id)


app.add_middleware(RequestIDMiddleware)


# Guest ("demo mode") enforcement.
#
# Every guest shares ONE seeded demo account, so a single reachable write
# endpoint would let any anonymous visitor corrupt the demo for everyone at
# once. Rather than guard mutating routes one at a time — which holds only until
# someone adds a route and forgets — the rule is inverted here: a guest token may
# use safe methods only, for every route that exists or will ever exist.
#
# This runs before routing on purpose, so it also covers routes that skip the
# auth dependency entirely.
from core.guest import (
    GUEST_ALLOWED_WRITES,
    GUEST_DENIED_PREFIXES,
    GUEST_READONLY_MESSAGE,
    SAFE_METHODS,
    guest_denied_message,
    request_is_guest,
)


class GuestRestrictionMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        path = request.url.path
        method = request.method

        needs_check = (
            method not in SAFE_METHODS
            or path.startswith(GUEST_DENIED_PREFIXES)
        )
        # Skip the JWT decode entirely for the overwhelmingly common case: a plain
        # read that isn't a gated surface.
        if needs_check and request_is_guest(request):
            denied_message = guest_denied_message(path)
            if denied_message:
                message = denied_message
            elif (method, path) in GUEST_ALLOWED_WRITES:
                message = None
            else:
                message = GUEST_READONLY_MESSAGE

            if message is not None:
                response = JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content={"error": {"message": message, "code": "GUEST_RESTRICTED"}},
                )
                await response(scope, receive, send)
                return

        await self.app(scope, receive, send)


app.add_middleware(GuestRestrictionMiddleware)


# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["*"],
    expose_headers=["X-Export-Warnings", "Content-Disposition", "Retry-After", "X-Request-ID"],
)

# Compress responses of 1 kB and up for clients that send Accept-Encoding: gzip
# (the portfolio, trade and P&L payloads are repetitive JSON and shrink ~10x).
# Outermost, so it sees the final body including the CORS headers set inside
# it; it only handles HTTP, so the WebSocket route passes straight through.
# Level 5, not the default 9: compression runs on the event loop, and 9 costs
# several times the CPU for a few percent of extra ratio.
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)

# Import and include API routers
from api.auth import router as auth_router
from api.portfolio import router as portfolio_router
from api.trades import router as trades_router
from api.pnl import router as pnl_router
from api.binance_test import router as binance_test_router

# Import advanced features with error handling
try:
    from api.portfolio_sync import router as portfolio_sync_router
    PORTFOLIO_SYNC_AVAILABLE = True
except ImportError as e:
    print(f"⚠️ Portfolio Sync import failed: {e}")
    PORTFOLIO_SYNC_AVAILABLE = False

try:
    from api.trade_import import router as trade_import_router
    TRADE_IMPORT_AVAILABLE = True
except ImportError as e:
    print(f"⚠️ Trade Import import failed: {e}")
    TRADE_IMPORT_AVAILABLE = False

try:
    from api.realtime_prices import router as realtime_prices_router
    REALTIME_PRICES_AVAILABLE = True
except ImportError as e:
    print(f"⚠️ Real-time Prices import failed: {e}")
    REALTIME_PRICES_AVAILABLE = False

try:
    from api.advanced_pnl import router as advanced_pnl_router
    ADVANCED_PNL_AVAILABLE = True
except ImportError as e:
    print(f"⚠️ Advanced P&L import failed: {e}")
    ADVANCED_PNL_AVAILABLE = False

try:
    from api.backup import router as backup_router
    BACKUP_AVAILABLE = True
except ImportError as e:
    print(f"⚠️ Backup routes import failed: {e}")
    BACKUP_AVAILABLE = False

try:
    from api.google_auth import router as google_auth_router
    GOOGLE_AUTH_AVAILABLE = True
except ImportError as e:
    print(f"⚠️ Google OAuth routes import failed: {e}")
    GOOGLE_AUTH_AVAILABLE = False

try:
    from api.password_reset import router as password_reset_router
    PASSWORD_RESET_AVAILABLE = True
except ImportError as e:
    print(f"⚠️ Password Reset routes import failed: {e}")
    PASSWORD_RESET_AVAILABLE = False

try:
    from api.email_verification import router as email_verification_router
    EMAIL_VERIFICATION_AVAILABLE = True
except ImportError as e:
    print(f"⚠️ Email Verification routes import failed: {e}")
    EMAIL_VERIFICATION_AVAILABLE = False

try:
    from api.advisor import router as advisor_router
    ADVISOR_AVAILABLE = True
except ImportError as e:
    print(f"⚠️ Portfolio Advisor routes import failed: {e}")
    ADVISOR_AVAILABLE = False

try:
    from api.market_data import router as market_data_router
    MARKET_DATA_AVAILABLE = True
except ImportError as e:
    print(f"⚠️ Market Data routes import failed: {e}")
    MARKET_DATA_AVAILABLE = False

try:
    from api.orders import router as orders_router
    ORDERS_AVAILABLE = True
except ImportError as e:
    print(f"⚠️ Orders routes import failed: {e}")
    ORDERS_AVAILABLE = False

try:
    from api.exports import router as exports_router
    EXPORTS_AVAILABLE = True
except ImportError as e:
    print(f"⚠️ Exports routes import failed: {e}")
    EXPORTS_AVAILABLE = False

try:
    from api.portfolio_analytics import router as portfolio_analytics_router
    PORTFOLIO_ANALYTICS_AVAILABLE = True
except ImportError as e:
    print(f"⚠️ Portfolio Analytics routes import failed: {e}")
    PORTFOLIO_ANALYTICS_AVAILABLE = False

try:
    from api.strategy import router as strategy_router
    STRATEGY_AVAILABLE = True
except ImportError as e:
    print(f"⚠️ Strategy routes import failed: {e}")
    STRATEGY_AVAILABLE = False

try:
    from api.binance_connect import router as binance_connect_router
    BINANCE_CONNECT_AVAILABLE = True
except ImportError as e:
    print(f"⚠️ Binance Connect routes import failed: {e}")
    BINANCE_CONNECT_AVAILABLE = False

# Include API routes.
#
# IMPORTANT ordering rule: the trades and pnl routers contain greedy catch-all
# routes (`/trades/{symbol}`, `/pnl/{symbol}`). FastAPI matches routes in
# registration order across all routers, so those catch-alls would swallow the
# static sub-paths declared in the advanced routers (e.g. `/pnl/comprehensive`,
# `/trades/analysis`). We therefore register auth/portfolio + all advanced
# feature routers FIRST, and the catch-all-bearing trades/pnl routers LAST.
app.include_router(auth_router, prefix="/api", tags=["Authentication"])
app.include_router(portfolio_router, prefix="/api", tags=["Portfolio"])
app.include_router(binance_test_router, prefix="/api", tags=["Binance Testing"])

# Include advanced features if available (before the catch-all routers)
if PASSWORD_RESET_AVAILABLE:
    app.include_router(password_reset_router, prefix="/api", tags=["Password Reset"])
    print("✅ Password Reset routes registered")

if EMAIL_VERIFICATION_AVAILABLE:
    app.include_router(email_verification_router, prefix="/api", tags=["Email Verification"])
    print("✅ Email Verification routes registered")

if PORTFOLIO_SYNC_AVAILABLE:
    app.include_router(portfolio_sync_router, prefix="/api", tags=["Portfolio Sync"])
    print("✅ Portfolio Sync routes registered")

if TRADE_IMPORT_AVAILABLE:
    app.include_router(trade_import_router, prefix="/api", tags=["Trade Import"])
    print("✅ Trade Import routes registered")

if REALTIME_PRICES_AVAILABLE:
    app.include_router(realtime_prices_router, prefix="/api", tags=["Real-time Prices"])
    print("✅ Real-time Prices routes registered")

if ADVANCED_PNL_AVAILABLE:
    app.include_router(advanced_pnl_router, prefix="/api", tags=["Advanced P&L"])
    print("✅ Advanced P&L routes registered")

if ADVISOR_AVAILABLE:
    app.include_router(advisor_router, prefix="/api", tags=["Advisor"])
    print("✅ Portfolio Advisor routes registered")

if MARKET_DATA_AVAILABLE:
    app.include_router(market_data_router, prefix="/api", tags=["Market Data"])
    print("✅ Market Data routes registered")

if ORDERS_AVAILABLE:
    app.include_router(orders_router, prefix="/api", tags=["Orders"])
    print("✅ Orders routes registered")

if EXPORTS_AVAILABLE:
    app.include_router(exports_router, prefix="/api", tags=["Exports"])
    print("✅ Exports routes registered")

if PORTFOLIO_ANALYTICS_AVAILABLE:
    app.include_router(portfolio_analytics_router, prefix="/api", tags=["Portfolio Analytics"])
    print("✅ Portfolio Analytics routes registered")

if STRATEGY_AVAILABLE:
    app.include_router(strategy_router, prefix="/api", tags=["Strategy"])
    print("✅ Strategy (DCA backtest) routes registered")

if BINANCE_CONNECT_AVAILABLE:
    app.include_router(binance_connect_router, prefix="/api", tags=["Binance Connect"])
    print("✅ Binance Connect routes registered")

if BACKUP_AVAILABLE:
    app.include_router(backup_router, tags=["Backup & Restore"])
    print("✅ Backup & Restore routes registered")

if GOOGLE_AUTH_AVAILABLE:
    app.include_router(google_auth_router, tags=["Google OAuth"])
    print("✅ Google OAuth routes registered")

# Catch-all-bearing routers LAST so their `/{symbol}` routes don't shadow the
# static advanced routes above.
app.include_router(trades_router, prefix="/api", tags=["Trades"])
app.include_router(pnl_router, prefix="/api", tags=["P&L"])

# Start the live price ingestion pipeline (Phase 6) alongside the API. This
# replaces the old REST-polling simulation in realtime_prices.py — real
# Binance WS ticks now flow to Redis Streams -> the stream-writer service ->
# price_history/CurrentPrice.
async def _supervised_stream_ticks():
    """Keep the ingestion task alive forever.

    stream_binance_ticks() already retries connection/stream drops internally
    (tenacity, in live_stream.py), but anything that raises *before* that
    retry-wrapped section (e.g. Redis unreachable at the ensure_group() call)
    would otherwise propagate out of this asyncio task and silently end
    ingestion for good - nothing awaits this task, so the exception would only
    ever surface as an easy-to-miss "Task exception was never retrieved" log.
    """
    from data_pipeline.live_stream import stream_binance_ticks
    while True:
        try:
            await stream_binance_ticks()
            # A clean return (e.g. BINANCE_API_KEY not configured) is a
            # deliberate no-op, not a crash - don't spin-restart it.
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"⚠️ Live price ingestion task crashed, restarting in 5s: {e}")
            await asyncio.sleep(5)

# Never issued as a token, so it can only read as revoked when Redis is down.
REDIS_HEALTH_PROBE_TOKEN = "vaultx-health-probe"
REDIS_HEALTH_TIMEOUT_SECONDS = 3
DB_HEALTH_TIMEOUT_SECONDS = 3

# /health is polled every 10 s by Docker and by anything else watching the API,
# so the component probes are (a) cached for a moment, (b) run on their own two
# threads, and (c) given their own database connection. None of the three is
# shared with request handling, which means a saturated threadpool or an
# exhausted connection pool can slow requests down without making the API
# report itself dead -- and a burst of /health calls costs one probe, not one
# per call.
HEALTH_CACHE_SECONDS = 2.0
_health_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="health")
_health_lock = asyncio.Lock()
_health_cache = {"expires": 0.0, "value": None}


def _check_database_health():
    """(status, error) for the database. Blocking; runs on a health thread."""
    try:
        from database.connection import health_engine
        from sqlalchemy import text
        with health_engine.connect() as connection:
            # Connectivity.
            connection.execute(text("SELECT 1"))
            # ...and schema. SELECT 1 succeeds against a database with zero
            # tables, so on a fresh volume where migrations never ran this check
            # used to pass while every real query failed. alembic_version only
            # exists once `alembic upgrade head` has been applied.
            migrated = connection.execute(
                text("SELECT to_regclass('public.alembic_version') IS NOT NULL")
            ).scalar()

        if migrated:
            return "healthy", None
        return "unhealthy", "Database reachable but not migrated (no alembic_version table)"
    except Exception as e:
        # /health requires no auth and is polled continuously -- str(e) can
        # carry connection-string fragments, hostnames or driver internals.
        # Log the real text server-side, return a generic one to the caller.
        logger.error("Health check DB failure: %s", e)
        return "unhealthy", "Database check failed"


def _check_redis_health():
    """(status, error) for Redis. Blocking; runs on a health thread.

    Redis backs token revocation, and those reads fail closed: while it is
    down every authenticated request is rejected, so it counts as critical.
    The probe relies on exactly that contract -- a token that was never
    revoked reads as revoked only when Redis could not answer.
    """
    from core.redis_client import redis_client
    if redis_client.is_token_blacklisted(REDIS_HEALTH_PROBE_TOKEN):
        return "unhealthy", "Redis unreachable"
    return "healthy", None


def _check_binance_health():
    """(status, error) for the Binance key configuration.

    This intentionally does NOT make a live Binance API call: /health is polled
    every 10s by Docker's healthcheck, and a real connect()+get_account() round
    trip here would hammer Binance continuously. Use
    /api/binance/test-connection for an actual live connectivity check.
    """
    try:
        from services.binance.client import BinanceClientManager
        client = BinanceClientManager()
        has_valid_key = bool(
            client.api_key and client.secret_key
            and client.api_key != "your_testnet_api_key_here"
        )
        return ("healthy" if has_valid_key else "not_configured"), None
    except Exception as e:
        logger.error("Health check Binance config failure: %s", e)
        return "unhealthy", "Binance configuration check failed"


async def _probe_components():
    """Run the DB and Redis probes concurrently, each under its own deadline."""
    loop = asyncio.get_running_loop()

    async def database():
        try:
            return await asyncio.wait_for(
                loop.run_in_executor(_health_executor, _check_database_health),
                timeout=DB_HEALTH_TIMEOUT_SECONDS,
            )
        except Exception as e:
            logger.error("Health check DB failure: %s", type(e).__name__)
            return "unhealthy", "Database check failed"

    async def redis():
        try:
            return await asyncio.wait_for(
                loop.run_in_executor(_health_executor, _check_redis_health),
                timeout=REDIS_HEALTH_TIMEOUT_SECONDS,
            )
        except Exception as e:
            logger.error("Health check Redis failure: %s", type(e).__name__)
            return "unhealthy", "Redis check failed"

    db_result, redis_result = await asyncio.gather(database(), redis())
    return db_result, redis_result, _check_binance_health()


async def _component_health():
    """The three component verdicts, at most HEALTH_CACHE_SECONDS old."""
    if time.monotonic() < _health_cache["expires"]:
        return _health_cache["value"]
    # Single flight: concurrent callers wait for the one probe in progress.
    async with _health_lock:
        if time.monotonic() < _health_cache["expires"]:
            return _health_cache["value"]
        value = await _probe_components()
        _health_cache["value"] = value
        _health_cache["expires"] = time.monotonic() + HEALTH_CACHE_SECONDS
        return value


# Health check endpoint
@app.get("/health")
async def health_check():
    """
    Comprehensive health check endpoint to verify API and all features
    """
    (
        (db_status, db_error),
        (redis_status, redis_error),
        (binance_status, binance_error),
    ) = await _component_health()

    # Advanced features health
    features_health = {
        "portfolio_sync": {
            "available": PORTFOLIO_SYNC_AVAILABLE,
            "status": "healthy" if PORTFOLIO_SYNC_AVAILABLE else "unavailable"
        },
        "trade_import": {
            "available": TRADE_IMPORT_AVAILABLE,
            "status": "healthy" if TRADE_IMPORT_AVAILABLE else "unavailable"
        },
        "realtime_prices": {
            "available": REALTIME_PRICES_AVAILABLE,
            "status": "healthy" if REALTIME_PRICES_AVAILABLE else "unavailable"
        },
        "advanced_pnl": {
            "available": ADVANCED_PNL_AVAILABLE,
            "status": "healthy" if ADVANCED_PNL_AVAILABLE else "unavailable"
        },
        "advisor": {
            "available": ADVISOR_AVAILABLE,
            "status": "healthy" if ADVISOR_AVAILABLE else "unavailable"
        },
        "market_data": {
            "available": MARKET_DATA_AVAILABLE,
            "status": "healthy" if MARKET_DATA_AVAILABLE else "unavailable"
        },
        "orders": {
            "available": ORDERS_AVAILABLE,
            "status": "healthy" if ORDERS_AVAILABLE else "unavailable"
        },
        "exports": {
            "available": EXPORTS_AVAILABLE,
            "status": "healthy" if EXPORTS_AVAILABLE else "unavailable"
        },
        "portfolio_analytics": {
            "available": PORTFOLIO_ANALYTICS_AVAILABLE,
            "status": "healthy" if PORTFOLIO_ANALYTICS_AVAILABLE else "unavailable"
        },
        "strategy": {
            "available": STRATEGY_AVAILABLE,
            "status": "healthy" if STRATEGY_AVAILABLE else "unavailable"
        },
        "binance_connect": {
            "available": BINANCE_CONNECT_AVAILABLE,
            "status": "healthy" if BINANCE_CONNECT_AVAILABLE else "unavailable"
        },
        "backup": {
            "available": BACKUP_AVAILABLE,
            "status": "healthy" if BACKUP_AVAILABLE else "unavailable"
        },
        "google_auth": {
            "available": GOOGLE_AUTH_AVAILABLE,
            "status": "healthy" if GOOGLE_AUTH_AVAILABLE else "unavailable"
        },
        "password_reset": {
            "available": PASSWORD_RESET_AVAILABLE,
            "status": "healthy" if PASSWORD_RESET_AVAILABLE else "unavailable"
        },
        "email_verification": {
            "available": EMAIL_VERIFICATION_AVAILABLE,
            "status": "healthy" if EMAIL_VERIFICATION_AVAILABLE else "unavailable"
        }
    }
    
    # Overall status. Three levels:
    #   unhealthy - a component every request depends on is down (HTTP 503)
    #   degraded  - the API serves requests, but a feature router failed to
    #               import and its endpoints are missing (HTTP 200)
    #   healthy   - everything is up
    components_healthy = (
        db_status == "healthy" and
        redis_status == "healthy" and
        binance_status in ["healthy", "not_configured"]
    )
    all_features_available = all(f["available"] for f in features_health.values())

    if not components_healthy:
        overall_status = "unhealthy"
    elif not all_features_available:
        overall_status = "degraded"
    else:
        overall_status = "healthy"

    payload = {
        "status": overall_status,
        "timestamp": datetime.utcnow().isoformat(),
        "version": settings.version,
        "app_name": settings.app_name,
        "components": {
            "database": {
                "status": db_status,
                "error": db_error
            },
            "redis": {
                "status": redis_status,
                "error": redis_error
            },
            "binance_api": {
                "status": binance_status,
                "error": binance_error
            },
            "advanced_features": features_health
        },
        "summary": {
            "total_features": len(features_health),
            "available_features": sum(1 for f in features_health.values() if f["available"]),
            "healthy_components": sum(1 for status in [db_status, redis_status, binance_status] if status == "healthy")
        }
    }

    # The status CODE has to carry the verdict, not just the body.
    #
    # This previously returned 200 unconditionally with "degraded" in the JSON.
    # Docker's healthcheck is `curl -f`, which only fails on HTTP >= 400, so an
    # unreachable database left the container marked healthy: the frontend's
    # depends_on(service_healthy) was satisfied and any load balancer kept
    # routing traffic, while every data endpoint returned 500. An outage that
    # reports green is worse than one that reports red.
    return JSONResponse(
        status_code=(
            status.HTTP_200_OK if components_healthy else status.HTTP_503_SERVICE_UNAVAILABLE
        ),
        content=payload,
    )

# Root endpoint
@app.get("/")
async def root():
    """
    Root endpoint with API information
    """
    return {
        "message": f"Welcome to {settings.app_name}",
        "version": settings.version,
        "docs": "/docs",
        "health": "/health"
    }

# API Info endpoint
@app.get("/api/info")
async def api_info():
    """
    Get API information and available endpoints
    """
    # Core endpoints
    core_endpoints = {
        "health": "/health",
        "docs": "/docs",
        "redoc": "/redoc",
        "auth": "/api/auth",
        "portfolio": "/api/portfolio",
        "trades": "/api/trades", 
        "pnl": "/api/pnl",
        "binance_test": "/api/binance-test"
    }
    
    # Let the landing page know whether to render the "Try as guest" button
    # rather than hardcoding the assumption client-side.
    if settings.guest_mode_enabled:
        core_endpoints["guest_session"] = "/api/auth/guest"

    # Advanced features endpoints
    advanced_endpoints = {}

    if PORTFOLIO_SYNC_AVAILABLE:
        advanced_endpoints["portfolio_sync"] = {
            "sync": "/api/portfolio/sync",
            "sync_status": "/api/portfolio/sync/status",
            "enhanced_view": "/api/portfolio/enhanced"
        }
    
    if TRADE_IMPORT_AVAILABLE:
        advanced_endpoints["trade_import"] = {
            "import": "/api/trades/import",
            "analysis": "/api/trades/analysis", 
            "import_status": "/api/trades/import/status"
        }
        
    if REALTIME_PRICES_AVAILABLE:
        advanced_endpoints["realtime_prices"] = {
            "websocket_stream": "/api/prices/stream",
            "current_prices": "/api/prices/current",
            "stream_status": "/api/prices/stream/status",
            "portfolio_watch": "/api/prices/portfolio-watch"
        }
        
    if ADVANCED_PNL_AVAILABLE:
        advanced_endpoints["advanced_pnl"] = {
            "comprehensive": "/api/pnl/comprehensive",
            "summary": "/api/pnl/advanced-summary",
            "performance": "/api/pnl/performance"
        }

    if ADVISOR_AVAILABLE:
        advanced_endpoints["advisor"] = {
            "chat": "/api/advisor/chat"
        }

    if MARKET_DATA_AVAILABLE:
        advanced_endpoints["market_data"] = {
            "orderbook": "/api/market/orderbook/{symbol}",
            "volume_profile": "/api/market/volume-profile/{symbol}",
            "klines": "/api/market/klines/{symbol}",
            "ticker": "/api/market/ticker/{symbol}"
        }

    if ORDERS_AVAILABLE:
        advanced_endpoints["orders"] = {
            "place": "/api/orders",
            "open": "/api/orders/open",
            "history": "/api/orders/history"
        }

    if EXPORTS_AVAILABLE:
        advanced_endpoints["exports"] = {
            "transactions": "/api/export/transactions",
            "tax": "/api/export/tax"
        }

    if PORTFOLIO_ANALYTICS_AVAILABLE:
        advanced_endpoints["portfolio_analytics"] = {
            "optimize": "/api/portfolio/optimize"
        }

    if STRATEGY_AVAILABLE:
        advanced_endpoints["strategy"] = {
            "dca_backtest": "/api/strategy/dca-backtest",
            "dca_presets": "/api/strategy/dca-presets"
        }

    return {
        "app_name": settings.app_name,
        "version": settings.version,
        "debug_mode": settings.debug,
        "status": "All systems operational",
        "features": {
            "core_api": bool(len(core_endpoints)),
            "portfolio_sync": PORTFOLIO_SYNC_AVAILABLE,
            "trade_import": TRADE_IMPORT_AVAILABLE,
            "realtime_prices": REALTIME_PRICES_AVAILABLE,
            "advanced_pnl": ADVANCED_PNL_AVAILABLE
        },
        "endpoints": {
            "core": core_endpoints,
            "advanced": advanced_endpoints
        }
    }

# Register error handlers
app.add_exception_handler(APIError, api_error_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.add_exception_handler(HTTPException, http_exception_handler)
app.add_exception_handler(SQLAlchemyError, database_error_handler)
app.add_exception_handler(BinanceAPIException, binance_error_handler)
app.add_exception_handler(Exception, general_exception_handler)

if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
        log_level="info" if not settings.debug else "debug"
    )