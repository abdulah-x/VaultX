from fastapi import Depends, FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import SQLAlchemyError
from binance.exceptions import BinanceAPIException
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import WebSocketRoute
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
import anyio.to_thread
import asyncio
import logging
import time
import uvicorn
import sys
import os
import threading
import uuid

logger = logging.getLogger(__name__)

# Add the app directory to Python path
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from core.config import settings
from core.deployment import check_deployment
from core.errors import (
    APIError, PayloadTooLargeError, create_error_response,
    api_error_handler, validation_error_handler,
    http_exception_handler, database_error_handler,
    binance_error_handler, general_exception_handler, unencodable_text_handler
)

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup/shutdown hook.

    Replaces @app.on_event("startup"), which FastAPI has deprecated and plans to
    remove. The names referenced below are defined further down this module; that
    is fine because the body only executes once the module has fully imported.
    """
    task = None

    # Before anything is served: raises on a public deployment with published passwords.
    check_deployment()

    threading.Thread(target=_finish_startup, name="finish-startup", daemon=True).start()

    # Threads for blocking handlers and dependencies (anyio's default is 40).
    # Has to be set from inside the event loop, hence here.
    anyio.to_thread.current_default_thread_limiter().total_tokens = max(
        4, int(settings.api_threadpool_size)
    )

    # Off by default. The API runs multiple uvicorn workers and this hook fires in
    # each worker process, so an in-API producer would open one Binance
    # subscription per worker and XADD every tick that many times. Ingestion lives
    # in the `worker` compose service; see its note there.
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


# Interactive docs and the OpenAPI schema are served unless ENABLE_DOCS=false.
DOCS_ENABLED = bool(settings.enable_docs)

# Create FastAPI application
app = FastAPI(
    title=settings.app_name,
    version=settings.version,
    description="A comprehensive crypto portfolio management API with JWT authentication",
    debug=settings.debug,
    lifespan=lifespan,
    docs_url="/docs" if DOCS_ENABLED else None,
    redoc_url="/redoc" if DOCS_ENABLED else None,
    openapi_url="/openapi.json" if DOCS_ENABLED else None,
)

# Middleware is written as plain ASGI classes rather than with the
# app.middleware("http") decorator. The decorator wraps each one in Starlette's
# BaseHTTPMiddleware, which runs the rest of the stack in a separate task and
# relays every response through an in-memory stream: two of those cost a
# measurable slice of every request and buy nothing here.
#
# Order matters and is the reverse of registration: the middleware added LAST
# is outermost. A request passes
#
#   request id -> security headers -> gzip -> CORS -> body limit
#     -> guest guard -> unhandled-error net -> router
#
# so every response, including the ones a middleware produces itself (CORS
# preflight, 413, the guest 403, the 500 for an unhandled exception), leaves
# with X-Request-ID and the security headers, and everything from the body
# limit inwards also with the CORS headers a browser needs to read it.

def _error_response(scope, error: APIError) -> JSONResponse:
    """An APIError as a response, for middleware (which runs outside the handlers)."""
    request_id = (scope.get("state") or {}).get("request_id")
    return JSONResponse(
        status_code=error.status_code,
        content=create_error_response(error, request_id),
        headers=error.headers,
    )


class UnhandledErrorMiddleware:
    """Answer an exception no handler claimed from INSIDE the other middleware.

    Starlette turns such an exception into the 500 response in its outermost
    layer, outside every middleware registered here, so that response used to
    leave without CORS headers (a browser then reports a network error and the
    frontend cannot read the body), without X-Request-ID and without the
    security headers. Same body as before: `general_exception_handler` builds it.

    With DEBUG on this steps aside, so Starlette's traceback page still shows.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or settings.debug:
            await self.app(scope, receive, send)
            return

        started = False

        async def tracking_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception as exc:
            if started:
                raise
            # The handler logs a one-line summary; the traceback, which the
            # server used to print when the exception reached it, is logged here.
            logger.error(
                "Unhandled exception in %s %s", scope.get("method"), scope.get("path"), exc_info=exc
            )
            response = await general_exception_handler(Request(scope), exc)
            await response(scope, receive, send)


app.add_middleware(UnhandledErrorMiddleware)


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
        path = scope["path"]  # what the router matches, not a URL rebuilt from headers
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
                response = _error_response(scope, APIError(
                    message,
                    status_code=status.HTTP_403_FORBIDDEN,
                    error_code="GUEST_RESTRICTED",
                ))
                await response(scope, receive, send)
                return

        await self.app(scope, receive, send)


app.add_middleware(GuestRestrictionMiddleware)


# Request body size limit.
#
# Every body the API takes is a small JSON document, so anything larger than
# MAX_REQUEST_BODY_BYTES is refused with 413 before it is read: by its
# Content-Length when there is one, otherwise (chunked) as soon as the bytes
# received pass the limit. Only requests are counted; responses, streamed or
# not, and WebSockets pass through untouched.
#
# Routes that legitimately take more are listed here by path prefix and get
# MAX_UPLOAD_BODY_BYTES instead.
LARGE_BODY_PREFIXES: Tuple[str, ...] = (
    "/api/trades/import/csv",
    "/api/transfers/p2p/import/csv",
)


def _body_limit(path: str) -> int:
    if LARGE_BODY_PREFIXES and path.startswith(LARGE_BODY_PREFIXES):
        return max(int(settings.max_upload_body_bytes), int(settings.max_request_body_bytes))
    return int(settings.max_request_body_bytes)


class BodyLimitMiddleware:
    def __init__(self, app):
        self.app = app

    # A client that is still uploading when the connection closes usually sees
    # a reset instead of the 413. So for a body up to this many times the
    # limit (an honest mistake: the wrong file) the connection stays open and
    # the server discards the rest as it arrives, without buffering it. Only
    # a larger declared body is cut off.
    DISCARD_UP_TO_LIMITS = 10

    @classmethod
    def _too_large(cls, scope, limit: int, declared: Optional[int] = None) -> JSONResponse:
        response = _error_response(scope, PayloadTooLargeError(limit))
        if declared is not None and declared > limit * cls.DISCARD_UP_TO_LIMITS:
            response.headers["Connection"] = "close"
        return response

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = None
        chunked = False
        for name, value in scope["headers"]:
            if name == b"content-length":
                declared = value
            elif name == b"transfer-encoding":
                chunked = True

        limit = _body_limit(scope["path"])

        if declared is not None and not chunked:
            try:
                length = int(declared)
            except ValueError:
                length = 0  # malformed: the HTTP parser's problem
            if length > limit:
                await self._too_large(scope, limit, length)(scope, receive, send)
                return
            # The server never delivers more than the declared length.
            await self.app(scope, receive, send)
            return

        if not chunked:
            await self.app(scope, receive, send)  # no body at all
            return

        received = 0
        overflow = False
        started = False

        async def limited_receive():
            nonlocal received, overflow
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body") or b"")
                if received > limit:
                    overflow = True
                    # An HTTPException is what FastAPI lets through unchanged
                    # while it reads a body; the response is replaced below.
                    raise StarletteHTTPException(
                        status_code=413,
                        detail="Request body too large",
                    )
            return message

        async def guarded_send(message):
            nonlocal started
            if overflow and not started:
                return  # the app's answer to the aborted read; ours follows
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            if not overflow or started:
                raise
        if overflow and not started:
            await self._too_large(scope, limit)(scope, receive, send)


app.add_middleware(BodyLimitMiddleware)


# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["*"],
    expose_headers=["X-Export-Warnings", "Content-Disposition", "Retry-After", "X-Request-ID"],
)

# Compress responses of 1 kB and up for clients that send Accept-Encoding: gzip
# (the portfolio, trade and P&L payloads are repetitive JSON and shrink ~10x).
# Outside CORS, so it sees the final body including the CORS headers set inside
# it; it only handles HTTP, so the WebSocket route passes straight through.
# Level 5, not the default 9: compression runs on the event loop, and 9 costs
# several times the CPU for a few percent of extra ratio.
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)


class SecurityHeadersMiddleware:
    """Baseline security headers on every HTTP response.

    * X-Content-Type-Options: nosniff - a response is what its Content-Type says.
    * X-Frame-Options: DENY - no page of this origin (the docs UI included) can be framed.
    * Content-Security-Policy on JSON answers: opened as a page, one can load and run nothing.
    * Referrer-Policy: no-referrer - URLs of this API never travel in a Referer header.
    * Cache-Control: no-store on JSON answers to requests that carried an
      Authorization header, unless the handler set its own, so account data is
      never kept by a browser or an intermediary cache.
    * Strict-Transport-Security only with HSTS_ENABLED=true (the API is behind HTTPS).
    """

    def __init__(self, app):
        self.app = app
        self.hsts = (
            f"max-age={max(0, int(settings.hsts_max_age_seconds))}; includeSubDomains"
            if settings.hsts_enabled else None
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        authenticated = any(name == b"authorization" for name, _ in scope["headers"])

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("X-Frame-Options", "DENY")
                headers.setdefault("Referrer-Policy", "no-referrer")
                if headers.get("content-type", "").startswith("application/json"):
                    headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
                if self.hsts:
                    headers.setdefault("Strict-Transport-Security", self.hsts)
                if (
                    authenticated
                    and "cache-control" not in headers
                    and headers.get("content-type", "").startswith("application/json")
                ):
                    headers["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_with_headers)


app.add_middleware(SecurityHeadersMiddleware)


class RequestIDMiddleware:
    """Give each request a unique id: `request.state.request_id` + X-Request-ID.

    Outermost, so the id is on every response and available to every layer
    that builds an error body.
    """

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


# Import and include API routers
from core.auth import dummy_password_hash
from core.dependencies import rate_limited
from core.optional_deps import ADVISOR_MODULES, ANALYTICS_MODULES, find_broken

from api.auth import router as auth_router
from api.portfolio import router as portfolio_router
from api.trades import router as trades_router
from api.pnl import router as pnl_router
from api.binance_test import router as binance_test_router


def _import_failed(label: str, error: BaseException) -> None:
    """A feature router that does not import is dropped, loudly, instead of
    taking the whole API down with it; /health then reports "degraded"."""
    print(f"⚠️ {label} import failed: {type(error).__name__}: {error}")
    logger.error("%s import failed", label, exc_info=error)


# Import advanced features with error handling
try:
    from api.portfolio_sync import router as portfolio_sync_router
    PORTFOLIO_SYNC_AVAILABLE = True
except Exception as e:
    _import_failed("Portfolio Sync", e)
    PORTFOLIO_SYNC_AVAILABLE = False

try:
    from api.trade_import import router as trade_import_router
    TRADE_IMPORT_AVAILABLE = True
except Exception as e:
    _import_failed("Trade Import", e)
    TRADE_IMPORT_AVAILABLE = False

try:
    from api.realtime_prices import router as realtime_prices_router
    REALTIME_PRICES_AVAILABLE = True
except Exception as e:
    _import_failed("Real-time Prices", e)
    REALTIME_PRICES_AVAILABLE = False

try:
    from api.advanced_pnl import router as advanced_pnl_router
    ADVANCED_PNL_AVAILABLE = True
except Exception as e:
    _import_failed("Advanced P&L", e)
    ADVANCED_PNL_AVAILABLE = False

try:
    from api.backup import router as backup_router
    BACKUP_AVAILABLE = True
except Exception as e:
    _import_failed("Backup routes", e)
    BACKUP_AVAILABLE = False

try:
    from api.google_auth import router as google_auth_router
    GOOGLE_AUTH_AVAILABLE = True
except Exception as e:
    _import_failed("Google OAuth routes", e)
    GOOGLE_AUTH_AVAILABLE = False

try:
    from api.password_reset import router as password_reset_router
    PASSWORD_RESET_AVAILABLE = True
except Exception as e:
    _import_failed("Password Reset routes", e)
    PASSWORD_RESET_AVAILABLE = False

try:
    from api.email_verification import router as email_verification_router
    EMAIL_VERIFICATION_AVAILABLE = True
except Exception as e:
    _import_failed("Email Verification routes", e)
    EMAIL_VERIFICATION_AVAILABLE = False

try:
    from api.advisor import router as advisor_router
    ADVISOR_AVAILABLE = True
except Exception as e:
    _import_failed("Portfolio Advisor routes", e)
    ADVISOR_AVAILABLE = False

try:
    from api.market_data import router as market_data_router
    MARKET_DATA_AVAILABLE = True
except Exception as e:
    _import_failed("Market Data routes", e)
    MARKET_DATA_AVAILABLE = False

try:
    from api.orders import router as orders_router
    ORDERS_AVAILABLE = True
except Exception as e:
    _import_failed("Orders routes", e)
    ORDERS_AVAILABLE = False

try:
    from api.exports import router as exports_router
    EXPORTS_AVAILABLE = True
except Exception as e:
    _import_failed("Exports routes", e)
    EXPORTS_AVAILABLE = False

try:
    from api.portfolio_analytics import router as portfolio_analytics_router
    PORTFOLIO_ANALYTICS_AVAILABLE = True
except Exception as e:
    _import_failed("Portfolio Analytics routes", e)
    PORTFOLIO_ANALYTICS_AVAILABLE = False

try:
    from api.strategy import router as strategy_router
    STRATEGY_AVAILABLE = True
except Exception as e:
    _import_failed("Strategy routes", e)
    STRATEGY_AVAILABLE = False

try:
    from api.binance_connect import router as binance_connect_router
    BINANCE_CONNECT_AVAILABLE = True
except Exception as e:
    _import_failed("Binance Connect routes", e)
    BINANCE_CONNECT_AVAILABLE = False

# Registration.
#
# `_register` is the one place a router is added: it includes the router with
# its rate-limit policy and records it, which is what /health and /api/info
# report from. Nothing else in this file lists features or endpoints by hand.
#
#   feature   name shown by /health and /api/info
#   router    the APIRouter, or None when its import failed (the feature is
#             then recorded as unavailable and nothing is included)
#   limit     rate-limit policy for every route of the router
#             (core.dependencies.RATE_POLICIES): "default", "analytics" for
#             CPU-bound P&L and trade analytics, "heavy" for exports,
#             optimisation and backtests; None for no limit
#   core      True for the routers the API cannot run without; they are not
#             counted among the optional features
_FEATURES: Dict[str, bool] = {}
_ROUTERS: List[Tuple[str, Any, str, bool]] = []  # (feature, router, prefix, core)


def _register(
    feature: str,
    router: Optional[Any],
    *,
    tags: List[str],
    prefix: str = "/api",
    limit: Optional[str] = "default",
    core: bool = False,
) -> None:
    if not core:
        _FEATURES[feature] = _FEATURES.get(feature, True) and router is not None
    if router is None:
        return
    app.include_router(
        router,
        prefix=prefix,
        tags=tags,
        dependencies=[Depends(rate_limited(limit))] if limit else None,
    )
    _ROUTERS.append((feature, router, prefix, core))
    if not core:
        print(f"✅ {tags[0]} routes registered")


# IMPORTANT ordering rule: the trades and pnl routers contain greedy catch-all
# routes (`/trades/{symbol}`, `/pnl/{symbol}`). FastAPI matches routes in
# registration order across all routers, so those catch-alls would swallow the
# static sub-paths declared in the advanced routers (e.g. `/pnl/comprehensive`,
# `/trades/analysis`). We therefore register auth/portfolio + all advanced
# feature routers FIRST, and the catch-all-bearing trades/pnl routers LAST.
_register("auth", auth_router, tags=["Authentication"], core=True)
_register("portfolio", portfolio_router, tags=["Portfolio"], core=True)
_register("binance", binance_test_router, tags=["Binance Testing"], core=True)

# Advanced features (before the catch-all routers). The order of these lines
# is the order /health lists the features in.
_register("portfolio_sync", PORTFOLIO_SYNC_AVAILABLE and portfolio_sync_router or None,
          tags=["Portfolio Sync"])
_register("trade_import", TRADE_IMPORT_AVAILABLE and trade_import_router or None,
          tags=["Trade Import"], limit="analytics")
_register("realtime_prices", REALTIME_PRICES_AVAILABLE and realtime_prices_router or None,
          tags=["Real-time Prices"])
_register("advanced_pnl", ADVANCED_PNL_AVAILABLE and advanced_pnl_router or None,
          tags=["Advanced P&L"], limit="analytics")
_register("advisor", ADVISOR_AVAILABLE and advisor_router or None,
          tags=["Advisor"])
_register("market_data", MARKET_DATA_AVAILABLE and market_data_router or None,
          tags=["Market Data"])
_register("orders", ORDERS_AVAILABLE and orders_router or None,
          tags=["Orders"])
_register("exports", EXPORTS_AVAILABLE and exports_router or None,
          tags=["Exports"], limit="heavy")
_register("portfolio_analytics", PORTFOLIO_ANALYTICS_AVAILABLE and portfolio_analytics_router or None,
          tags=["Portfolio Analytics"], limit="heavy")
_register("strategy", STRATEGY_AVAILABLE and strategy_router or None,
          tags=["Strategy"], limit="heavy")
_register("binance_connect", BINANCE_CONNECT_AVAILABLE and binance_connect_router or None,
          tags=["Binance Connect"])
# These two carry their own prefix (/api/backup, /api/auth).
_register("backup", BACKUP_AVAILABLE and backup_router or None,
          tags=["Backup & Restore"], prefix="")
_register("google_auth", GOOGLE_AUTH_AVAILABLE and google_auth_router or None,
          tags=["Google OAuth"], prefix="")
_register("password_reset", PASSWORD_RESET_AVAILABLE and password_reset_router or None,
          tags=["Password Reset"])
_register("email_verification", EMAIL_VERIFICATION_AVAILABLE and email_verification_router or None,
          tags=["Email Verification"])

# ╔══════════════════════════════════════════════════════════════════════════╗
# ║ NEW ROUTERS GO HERE: after the lines above, BEFORE the catch-all routers  ║
# ║ below. A router with static paths under /trades/... or /pnl/...          ║
# ║ registered after them is shadowed by /trades/{symbol} and /pnl/{symbol}. ║
# ╚══════════════════════════════════════════════════════════════════════════╝
#
# For each one: import it with the same try/except as above, then one
# `_register` line. That line is all /health and /api/info need. Example:
#
#   try:
#       from api.account import router as account_router
#       ACCOUNT_AVAILABLE = True
#   except Exception as e:
#       _import_failed("Account routes", e)
#       ACCOUNT_AVAILABLE = False
#   _register("account", ACCOUNT_AVAILABLE and account_router or None, tags=["Account"])
#
# Pick `limit="analytics"` or `limit="heavy"` for routes that compute or
# export; a route that takes a body over MAX_REQUEST_BODY_BYTES also needs its
# path in LARGE_BODY_PREFIXES above; a GET that must be closed to guests needs
# a prefix in core/guest.py (GUEST_DENIED_ROUTES).

def _optional_router(module: str, label: str):
    """Import `module.router`, or None (logged) when the module cannot load."""
    try:
        return __import__(module, fromlist=["router"]).router
    except Exception as e:
        _import_failed(label, e)
        return None


_register("account", _optional_router("api.account", "Account routes"), tags=["Account"])
_register("auto_sync", _optional_router("api.auto_sync", "Auto-sync routes"), tags=["Auto Sync"])
# Static /trades/manual and /trades/import/csv paths: must precede the trades catch-all.
_register("manual_trades", _optional_router("api.manual_trades", "Manual trades routes"),
          tags=["Manual Trades"], limit="ledger")
_register("transfers", _optional_router("api.transfers", "Transfers routes"), tags=["Transfers"],
          limit="ledger")

# ── end of the new-router block ─────────────────────────────────────────────

# Catch-all-bearing routers LAST so their `/{symbol}` routes don't shadow the
# static advanced routes above.
_register("trades", trades_router, tags=["Trades"], core=True)
_register("pnl", pnl_router, tags=["P&L"], limit="analytics", core=True)

# Features whose heavy libraries are imported on first use (core/optional_deps.py)
# and the modules each needs. A library that is not INSTALLED already fails the
# router's import above, like any other; one that is installed but does not
# load is found by the check below.
_LAZY_FEATURES: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "advisor": ("Portfolio Advisor routes", ADVISOR_MODULES + ANALYTICS_MODULES),
    "portfolio_analytics": ("Portfolio Analytics routes", ANALYTICS_MODULES),
    "strategy": ("Strategy routes", ANALYTICS_MODULES),
}


def _check_lazy_features() -> None:
    """Report a feature as unavailable when a library it loads on first use is
    broken: logged like a failed router import, and /health turns "degraded".

    Its routes are registered by now and stay; they answer with an error."""
    stacks = {name: modules for name, (_label, modules) in _LAZY_FEATURES.items() if _FEATURES.get(name)}
    for name, error in find_broken(stacks).items():
        _FEATURES[name] = False
        _import_failed(_LAZY_FEATURES[name][0], ImportError(error))


def _finish_startup() -> None:
    """Start-up work no request has to wait for. Runs once per process on a thread of its own."""
    try:
        dummy_password_hash()
        _check_lazy_features()
    except Exception:
        logger.exception("Background start-up work failed")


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
# so the component probes are (a) cached for a moment, (b) run on their own
# threads, and (c) given their own database connection. None of the three is
# shared with request handling, which means a saturated threadpool or an
# exhausted connection pool can slow requests down without making the API
# report itself dead -- and a burst of /health calls costs one probe, not one
# per call.
HEALTH_CACHE_SECONDS = 2.0
_health_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="health")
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


# The price pipeline is two jobs (price-ingest, stream-writer) in the worker container.
# Each keeps a heartbeat key in Redis holding the time of its last progress
# (written by core.redis_streams, 120 s expiry). Names and thresholds are
# taken from that module when it imports; the literals are its defaults.
try:
    from core.redis_streams import (
        HEARTBEAT_KEY_PREFIX as _HEARTBEAT_PREFIX,
        HEARTBEAT_STALE_SECONDS as _HEARTBEAT_STALE_SECONDS,
    )
except Exception:
    _HEARTBEAT_PREFIX = "vaultx:heartbeat:"
    _HEARTBEAT_STALE_SECONDS = 45.0

PIPELINE_PROCESSES = {"price_ingest": "price-ingest", "stream_writer": "stream-writer"}


def _check_pipeline_health() -> Dict[str, Any]:
    """The `price_pipeline` component. Blocking; runs on a health thread.

    Per process: "running" (heartbeat fresh), "stale" (the key is there but
    has not been refreshed for PIPELINE_HEARTBEAT_STALE_SECONDS: hung, or
    crashed within the last two minutes) or "not_running" (no key). Overall:
    "running" when both are, "not_running" when neither has a heartbeat,
    "degraded" otherwise, "unknown" when Redis could not be asked.

    Informational only. The pipeline is optional (the API serves stored and
    last-known prices without it), so it never changes the overall status or
    the status code of /health.
    """
    from core.redis_client import redis_client, _RedisUnavailable

    names = list(PIPELINE_PROCESSES)

    def read(r):
        pipe = r.pipeline(transaction=False)
        pipe.time()
        for name in names:
            pipe.get(f"{_HEARTBEAT_PREFIX}{PIPELINE_PROCESSES[name]}")
        return pipe.execute()

    try:
        server_time, *beats = redis_client._run(read)
        now = float(server_time[0]) + float(server_time[1]) / 1_000_000
    except (_RedisUnavailable, TypeError, ValueError, IndexError):
        return {"status": "unknown", "processes": {name: {"status": "unknown"} for name in names}}

    processes = {}
    for name, beat in zip(names, beats):
        if beat is None:
            processes[name] = {"status": "not_running", "heartbeat_age_seconds": None}
            continue
        try:
            age = max(0.0, now - float(beat))
        except (TypeError, ValueError):
            processes[name] = {"status": "stale", "heartbeat_age_seconds": None}
            continue
        processes[name] = {
            "status": "running" if age <= float(_HEARTBEAT_STALE_SECONDS) else "stale",
            "heartbeat_age_seconds": round(age, 1),
        }

    states = {p["status"] for p in processes.values()}
    if states == {"running"}:
        overall = "running"
    elif states == {"not_running"}:
        overall = "not_running"
    else:
        overall = "degraded"
    return {"status": overall, "processes": processes}


async def _probe_components():
    """Run the DB, Redis and pipeline probes concurrently, each under its own deadline."""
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

    async def pipeline():
        try:
            return await asyncio.wait_for(
                loop.run_in_executor(_health_executor, _check_pipeline_health),
                timeout=REDIS_HEALTH_TIMEOUT_SECONDS,
            )
        except Exception as e:
            logger.error("Health check pipeline failure: %s", type(e).__name__)
            return {"status": "unknown", "processes": {}}

    db_result, redis_result, pipeline_result = await asyncio.gather(database(), redis(), pipeline())
    return db_result, redis_result, _check_binance_health(), pipeline_result


async def _component_health():
    """The component verdicts, at most HEALTH_CACHE_SECONDS old."""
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


def _overall_status(db_status: str, redis_status: str, binance_status: str) -> Tuple[str, bool]:
    """(overall status, components healthy). Three levels:

      unhealthy - a component every request depends on is down (HTTP 503)
      degraded  - the API serves requests, but a feature router failed to
                  import and its endpoints are missing (HTTP 200)
      healthy   - everything is up
    """
    components_healthy = (
        db_status == "healthy" and
        redis_status == "healthy" and
        binance_status in ["healthy", "not_configured"]
    )
    if not components_healthy:
        return "unhealthy", False
    if not all(_FEATURES.values()):
        return "degraded", True
    return "healthy", True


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
        pipeline,
    ) = await _component_health()

    # Optional features: one entry per `_register`ed feature router.
    features_health = {
        name: {"available": available, "status": "healthy" if available else "unavailable"}
        for name, available in _FEATURES.items()
    }

    overall_status, components_healthy = _overall_status(db_status, redis_status, binance_status)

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
            # Optional: reported, never part of the verdict (see _check_pipeline_health).
            "price_pipeline": pipeline,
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
    body = {
        "message": f"Welcome to {settings.app_name}",
        "version": settings.version,
        "health": "/health",
        "info": "/api/info",
    }
    if DOCS_ENABLED:
        body["docs"] = "/docs"
    return body


_endpoint_map_cache: Optional[Dict[str, Dict[str, Any]]] = None


def _endpoint_map() -> Dict[str, Dict[str, Any]]:
    """{"core": {...}, "advanced": {...}}: the routes that are really registered.

    Built once from the routers `_register` included, so a path listed here is
    a path that answers. Each entry is {"path", "methods"}, keyed by the
    handler's name; a WebSocket route has methods ["WEBSOCKET"].
    """
    global _endpoint_map_cache
    if _endpoint_map_cache is not None:
        return _endpoint_map_cache

    def entry(path: str, methods) -> Dict[str, Any]:
        return {"path": path, "methods": sorted(methods)}

    core: Dict[str, Any] = {"health": entry("/health", ["GET"]), "info": entry("/api/info", ["GET"])}
    if DOCS_ENABLED:
        core["docs"] = entry("/docs", ["GET"])
        core["redoc"] = entry("/redoc", ["GET"])
        core["openapi"] = entry("/openapi.json", ["GET"])
    advanced: Dict[str, Any] = {}

    for feature, router, prefix, is_core in _ROUTERS:
        group = (core if is_core else advanced).setdefault(feature, {})
        for route in router.routes:
            path = prefix + getattr(route, "path_format", route.path)
            if isinstance(route, WebSocketRoute):
                methods = ["WEBSOCKET"]
            else:
                methods = [m for m in (getattr(route, "methods", None) or []) if m != "HEAD"]
            name = getattr(route, "name", None) or path
            if name in group and group[name]["path"] != path:
                name = f"{name}:{path}"  # one handler registered under two paths
            if name in group:
                methods = set(group[name]["methods"]) | set(methods)
            group[name] = entry(path, methods)

    _endpoint_map_cache = {"core": core, "advanced": advanced}
    return _endpoint_map_cache


# API Info endpoint
@app.get("/api/info")
async def api_info():
    """
    Get API information and available endpoints
    """
    (db_status, _), (redis_status, _), (binance_status, _), pipeline = await _component_health()
    overall_status, _ = _overall_status(db_status, redis_status, binance_status)

    return {
        "app_name": settings.app_name,
        "version": settings.version,
        "debug_mode": settings.debug,
        # The same verdict /health gives: healthy, degraded or unhealthy.
        "status": overall_status,
        "price_pipeline": pipeline["status"],
        # Lets a client decide whether to offer the demo (POST /api/auth/guest)
        # and the docs link instead of assuming.
        "guest_mode": bool(settings.guest_mode_enabled),
        "docs_enabled": DOCS_ENABLED,
        "features": {"core_api": True, **_FEATURES},
        "endpoints": _endpoint_map(),
    }

# Register error handlers. The HTTP handler is registered for Starlette's
# HTTPException (FastAPI's is a subclass), so the 404 for an unknown route and
# the 405 for a wrong method come back in the same error shape as everything else.
app.add_exception_handler(APIError, api_error_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.add_exception_handler(StarletteHTTPException, http_exception_handler)
app.add_exception_handler(UnicodeEncodeError, unencodable_text_handler)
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
