#!/usr/bin/env python3
"""
Comprehensive error handling for the Crypto Portfolio API
"""

from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import SQLAlchemyError, IntegrityError, TimeoutError as PoolTimeoutError
from starlette.exceptions import HTTPException as StarletteHTTPException
from binance.exceptions import BinanceAPIException
from typing import Any, Dict, Optional
import logging
import re
import traceback
from datetime import datetime

from core.config import settings

# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

def _strip_exception_text(message: Any) -> str:
    """Keep only the leading description of a server-error message."""
    text = str(message).split(":", 1)[0].strip()
    return text[:200] or "An unexpected error occurred"


_REQUEST_IP = re.compile(r"[,;.]?\s*request ip:?\s*[0-9a-fA-F.:]*", re.IGNORECASE)
_ADDRESS = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b|\b(?:[0-9a-fA-F]{1,4}:){3,}[0-9a-fA-F:]*")


def safe_binance_text(message: Any) -> str:
    """Binance's own wording for the client, without this server's address in it
    (rejected keys and rate limits are answered with the IP the call came from)."""
    text = _ADDRESS.sub("[address]", _REQUEST_IP.sub("", str(message or ""))).strip()
    return text[:200] or "no reason given"


class APIError(Exception):
    """Base API error class"""
    def __init__(
        self, 
        message: str, 
        status_code: int = status.HTTP_500_INTERNAL_SERVER_ERROR,
        error_code: str = "INTERNAL_ERROR",
        details: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None
    ):
        self.message = message
        self.status_code = status_code
        self.error_code = error_code
        self.details = details or {}
        self.headers = headers
        super().__init__(self.message)

    @property
    def public_message(self) -> str:
        """The message as it may be shown to the client.

        Server-error messages are routinely built as f"<what failed>: {exc}",
        and exception text carries SQL, bound parameters and file paths. For
        5xx errors only the part before the first colon leaves the process;
        the full message is still logged by the handler.
        """
        if self.status_code >= 500 and self.status_code != status.HTTP_502_BAD_GATEWAY:
            return _strip_exception_text(self.message)
        return self.message

class AuthenticationError(APIError):
    """Authentication related errors"""
    def __init__(self, message: str = "Authentication failed", details: Optional[Dict[str, Any]] = None):
        super().__init__(
            message=message,
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_code="AUTH_ERROR",
            details=details
        )

class AuthorizationError(APIError):
    """Authorization related errors"""
    def __init__(self, message: str = "Access denied", details: Optional[Dict[str, Any]] = None):
        super().__init__(
            message=message,
            status_code=status.HTTP_403_FORBIDDEN,
            error_code="AUTHORIZATION_ERROR",
            details=details
        )

class ValidationError(APIError):
    """Data validation errors"""
    def __init__(self, message: str = "Validation failed", details: Optional[Dict[str, Any]] = None):
        super().__init__(
            message=message,
            status_code=422,
            error_code="VALIDATION_ERROR",
            details=details
        )

class NotFoundError(APIError):
    """Resource not found errors"""
    def __init__(self, message: str = "Resource not found", details: Optional[Dict[str, Any]] = None):
        super().__init__(
            message=message,
            status_code=status.HTTP_404_NOT_FOUND,
            error_code="NOT_FOUND",
            details=details
        )

class DatabaseError(APIError):
    """Database related errors"""
    def __init__(self, message: str = "Database error", details: Optional[Dict[str, Any]] = None):
        super().__init__(
            message=message,
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            error_code="DATABASE_ERROR",
            details=details
        )

class RateLimitError(APIError):
    """Too many requests. Carries Retry-After so clients know when to try again.

    Deliberately not a 401: clients treat 401 as "session is gone" and sign the
    user out, which is the wrong reaction to being throttled.
    """
    def __init__(
        self,
        message: str = "Too many requests. Please try again later.",
        retry_after: int = 60,
        details: Optional[Dict[str, Any]] = None
    ):
        retry_after = max(1, int(retry_after))
        super().__init__(
            message=message,
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            error_code="RATE_LIMITED",
            details={**(details or {}), "retry_after": retry_after},
            headers={"Retry-After": str(retry_after)}
        )

class ServiceUnavailableError(APIError):
    """A dependency this request needs (Redis, a third party) is unreachable or not configured"""
    def __init__(
        self,
        message: str = "Service temporarily unavailable",
        details: Optional[Dict[str, Any]] = None,
        retry_after: Optional[int] = None,
    ):
        # retry_after (seconds) adds a Retry-After header for failures that are
        # expected to clear by themselves, e.g. an exhausted connection pool.
        super().__init__(
            message=message,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            error_code="SERVICE_UNAVAILABLE",
            details=details,
            headers={"Retry-After": str(max(1, int(retry_after)))} if retry_after else None,
        )

class PayloadTooLargeError(APIError):
    """The request body is larger than the server accepts"""
    def __init__(self, limit_bytes: int):
        super().__init__(
            message=f"Request body too large. The limit is {int(limit_bytes)} bytes.",
            status_code=413,
            error_code="PAYLOAD_TOO_LARGE",
            details={"max_bytes": int(limit_bytes)},
        )

class ExternalAPIError(APIError):
    """External API related errors (e.g., Binance)"""
    def __init__(self, message: str = "External API error", details: Optional[Dict[str, Any]] = None):
        super().__init__(
            message=message,
            status_code=status.HTTP_502_BAD_GATEWAY,
            error_code="EXTERNAL_API_ERROR",
            details=details
        )

# Retry-After sent when the database could not take the request (pool or
# request-slot wait timed out).
DB_BUSY_RETRY_AFTER_SECONDS = 2


def create_error_response(
    error: APIError,
    request_id: Optional[str] = None,
    timestamp: Optional[datetime] = None
) -> Dict[str, Any]:
    """Create standardized error response"""
    return {
        "error": {
            "code": error.error_code,
            "message": error.public_message,
            "details": error.details,
            "status": error.status_code,
            "timestamp": (timestamp or datetime.utcnow()).isoformat(),
            "request_id": request_id
        }
    }

async def api_error_handler(request: Request, exc: APIError) -> JSONResponse:
    """Handle custom API errors"""
    request_id = getattr(request.state, 'request_id', None)
    
    logger.error(
        f"API Error: {exc.error_code} - {exc.message}",
        extra={
            "request_id": request_id,
            "path": request.url.path,
            "method": request.method,
            "details": exc.details
        }
    )
    
    return JSONResponse(
        status_code=exc.status_code,
        content=create_error_response(exc, request_id),
        headers=exc.headers
    )

async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Handle FastAPI validation errors"""
    request_id = getattr(request.state, 'request_id', None)
    
    error_details = {
        "validation_errors": []
    }
    
    for error in exc.errors():
        error_details["validation_errors"].append({
            "field": " -> ".join(str(loc) for loc in error["loc"]),
            "message": error["msg"],
            "type": error["type"]
        })
    
    logger.warning(
        f"Validation Error: {len(exc.errors())} validation errors",
        extra={
            "request_id": request_id,
            "path": request.url.path,
            "method": request.method,
            "errors": error_details["validation_errors"]
        }
    )
    
    api_error = ValidationError("Request validation failed", error_details)
    return JSONResponse(
        status_code=api_error.status_code,
        content=create_error_response(api_error, request_id)
    )

# Codes for HTTP errors raised by the framework itself (no route matched,
# wrong method) rather than by a handler. An HTTPException raised from
# application code keeps the generic HTTP_<status> code it always had.
_FRAMEWORK_ERROR_CODES = {
    status.HTTP_404_NOT_FOUND: "NOT_FOUND",
    status.HTTP_405_METHOD_NOT_ALLOWED: "METHOD_NOT_ALLOWED",
}


async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Handle HTTP exceptions: FastAPI's, and Starlette's own (unknown route, 405)"""
    request_id = getattr(request.state, 'request_id', None)
    error_code = f"HTTP_{exc.status_code}"
    if not isinstance(exc, HTTPException):
        error_code = _FRAMEWORK_ERROR_CODES.get(exc.status_code, error_code)
    
    logger.warning(
        f"HTTP Exception: {exc.status_code} - {exc.detail}",
        extra={
            "request_id": request_id,
            "path": request.url.path,
            "method": request.method
        }
    )
    
    # Same rule as APIError.public_message: a 5xx detail is usually
    # f"<what failed>: {exc}", so only its leading description is returned.
    detail = exc.detail
    if exc.status_code >= 500 and exc.status_code != status.HTTP_502_BAD_GATEWAY:
        detail = _strip_exception_text(detail)

    return JSONResponse(
        status_code=exc.status_code,
        headers=getattr(exc, "headers", None),
        content={
            "error": {
                "code": error_code,
                "message": detail,
                "details": {},
                "status": exc.status_code,
                "timestamp": datetime.utcnow().isoformat(),
                "request_id": request_id
            }
        }
    )

async def database_error_handler(request: Request, exc: SQLAlchemyError) -> JSONResponse:
    """Handle database errors"""
    request_id = getattr(request.state, 'request_id', None)
    
    if isinstance(exc, PoolTimeoutError):
        # Every pooled connection stayed checked out for DB_POOL_TIMEOUT. That
        # is overload, not a fault in this request: say "try again", the same
        # way the auth dependency does, instead of a 500.
        api_error: APIError = ServiceUnavailableError(
            "Service temporarily unavailable. Please try again shortly.",
            retry_after=DB_BUSY_RETRY_AFTER_SECONDS,
        )
    elif isinstance(exc, IntegrityError):
        api_error = DatabaseError(
            "Data integrity constraint violation",
            {"database_error": "Duplicate or invalid data"}
        )
    else:
        # str(exc) on a SQLAlchemy error routinely includes the failing SQL
        # statement, bound parameters and table/column names -- never put it
        # in the client-facing response. The full text still goes to the log
        # line below, where an operator (not a caller) can see it.
        api_error = DatabaseError(
            "Database operation failed",
            {}
        )
    
    logger.error(
        f"Database Error: {type(exc).__name__} - {str(exc)}",
        extra={
            "request_id": request_id,
            "path": request.url.path,
            "method": request.method
        }
    )
    
    return JSONResponse(
        status_code=api_error.status_code,
        content=create_error_response(api_error, request_id),
        headers=api_error.headers
    )

async def binance_error_handler(request: Request, exc: BinanceAPIException) -> JSONResponse:
    """Handle Binance API errors"""
    request_id = getattr(request.state, 'request_id', None)
    
    api_error = ExternalAPIError(
        f"Binance API error: {safe_binance_text(exc.message)}",
        {
            "binance_code": exc.code,
            "binance_message": safe_binance_text(exc.message),
            "status_code": exc.status_code
        }
    )
    
    logger.error(
        f"Binance API Error: {exc.code} - {exc.message}",
        extra={
            "request_id": request_id,
            "path": request.url.path,
            "method": request.method,
            "binance_code": exc.code
        }
    )
    
    return JSONResponse(
        status_code=api_error.status_code,
        content=create_error_response(api_error, request_id)
    )

async def unencodable_text_handler(request: Request, exc: UnicodeEncodeError) -> JSONResponse:
    """Half a surrogate pair ("\\ud800"): valid JSON, but not text that can be stored or sent."""
    error = ValidationError("The request contains text that is not valid Unicode.")
    return JSONResponse(
        status_code=error.status_code,
        content=create_error_response(error, getattr(request.state, "request_id", None)),
    )

async def general_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Handle unexpected exceptions"""
    request_id = getattr(request.state, 'request_id', None)
    
    logger.error(
        f"Unexpected Error: {type(exc).__name__} - {str(exc)}",
        extra={
            "request_id": request_id,
            "path": request.url.path,
            "method": request.method,
            "traceback": traceback.format_exc()
        }
    )
    
    # logger.level is NOTSET (0) unless something calls .setLevel() -- which
    # nothing here does -- so `logger.level <= logging.DEBUG` was always True
    # regardless of environment, and the exception's class name leaked to
    # every caller in production. Gate on the actual debug setting instead.
    api_error = APIError(
        "An unexpected error occurred",
        details={"error_type": type(exc).__name__} if settings.debug else {}
    )
    
    return JSONResponse(
        status_code=api_error.status_code,
        content=create_error_response(api_error, request_id)
    )