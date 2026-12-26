#!/usr/bin/env python3
"""
Authentication dependencies for FastAPI endpoints
"""

from fastapi import Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from typing import Optional
import logging
import uuid

from database.connection import SessionLocal
from database.models import User
from core.auth import auth_manager
from core.config import settings
from core.errors import (
    AuthenticationError, AuthorizationError, RateLimitError, ServiceUnavailableError,
)
from core.guest import GUEST_CLAIM, GUEST_READONLY_MESSAGE, is_guest_user
from core.redis_client import redis_client

logger = logging.getLogger(__name__)

# Security scheme
security = HTTPBearer(auto_error=False)

# One wording and one status (403) wherever a disabled account is refused,
# whether at login or when presenting a token.
ACCOUNT_DISABLED_MESSAGE = "Account is disabled"

def get_db():
    """Database dependency"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# Sent as Retry-After when a token could not be checked because Redis or the
# database did not answer.
AUTH_BACKEND_RETRY_AFTER_SECONDS = 2
AUTH_BACKEND_UNAVAILABLE_MESSAGE = "Service temporarily unavailable. Please try again shortly."


def _auth_backend_unavailable(what: str, exc: Optional[BaseException] = None) -> ServiceUnavailableError:
    """503 for a token that could not be CHECKED, as opposed to one that failed.

    The request is refused either way, so revocation still fails closed. The
    difference is what the client is told: a 401 means "this session is over"
    and the frontend signs the user out, which is the wrong reaction to an
    exhausted connection pool or a Redis blip that clears in a second.
    """
    if exc is not None:
        logger.error("Token check could not complete (%s): %s: %s", what, type(exc).__name__, exc)
    else:
        logger.error("Token check could not complete (%s)", what)
    return ServiceUnavailableError(
        AUTH_BACKEND_UNAVAILABLE_MESSAGE, retry_after=AUTH_BACKEND_RETRY_AFTER_SECONDS
    )


def resolve_user_from_token(token: str, db: Session) -> User:
    """Resolve a raw access token to its user, or raise AuthenticationError.

    The single implementation of token acceptance, shared by the HTTP
    dependency below and the WebSocket endpoint: signature and expiry, token
    type, blacklist, the per-user revocation epoch, and that the user still
    exists. It does not check is_active / is_verified — callers decide that.

    Blocking (one Redis round trip, one DB query): call it from a worker
    thread, never directly on the event loop. Raises ServiceUnavailableError
    (503) instead when Redis or the database could not be asked.
    """
    if not token or not isinstance(token, str):
        raise AuthenticationError("Authentication token required")

    try:
        payload = auth_manager.verify_token(token)

        # Reject special-purpose tokens (e.g. password reset) as API credentials.
        # Tokens issued before the `type` claim existed carry none and are access tokens.
        if payload.get("type", "access") != "access":
            raise AuthenticationError("This token cannot be used for authentication")

        try:
            user_id = int(payload.get("sub"))
        except (ValueError, TypeError):
            user_id = None

        # Blacklist and revocation epoch in a single pipelined round trip.
        revocation = redis_client.get_token_revocation(token, user_id)
        if revocation is None:
            raise _auth_backend_unavailable("redis")
        blacklisted, epoch = revocation

        if blacklisted:
            raise AuthenticationError("Token has been invalidated")

        if user_id is None:
            raise AuthenticationError("Invalid user ID in token")

        # Reject tokens issued at or before this user's revocation epoch (set by
        # change_password / password reset / logout-all-devices). Both values
        # are integer microseconds, so a token minted after the revocation is
        # always strictly newer, even within the same second. Tokens from
        # before the `iat_us` claim fall back to the start of their `iat` second.
        if epoch is not None:
            issued_us = payload.get("iat_us")
            if not isinstance(issued_us, int) or isinstance(issued_us, bool):
                issued_us = int(payload["iat"]) * 1_000_000
            if issued_us <= epoch:
                raise AuthenticationError("Token has been invalidated")

        try:
            user = db.query(User).filter(User.id == user_id).first()
        except SQLAlchemyError as e:
            # Pool exhausted, connection refused, statement failed: nothing here
            # says anything about the token.
            raise _auth_backend_unavailable("database", e) from None
        if user is None:
            raise AuthenticationError("User not found")

        # Stamp guest-ness from the token claim, not from the row: the demo
        # account is an ordinary user, and it's the token that is restricted.
        # Transient per-request attribute — the session is request-scoped, so
        # this never leaks onto another request's view of the same row.
        user.is_guest = bool(payload.get(GUEST_CLAIM))

        return user

    except (AuthenticationError, ServiceUnavailableError):
        raise
    except Exception as e:
        # Logged server-side only — the exception text can reveal why a token was
        # rejected, which helps an attacker iterate on a forgery.
        logger.warning("Token verification failed: %s: %s", type(e).__name__, e)
        raise AuthenticationError("Invalid authentication token")

# Token resolution blocks on Redis and the database, so the dependencies that
# do it are plain `def`: FastAPI runs those in its threadpool and the event
# loop stays free. (As `async def` they stalled every other request, /health
# included, for as long as a pooled DB connection took to become available.)
# The checks layered on top only read attributes that are already loaded, so
# they stay `async def` and cost no extra thread hop.
def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: Session = Depends(get_db)
) -> User:
    """
    Get the current authenticated user from JWT token
    """
    if not credentials:
        raise AuthenticationError("Authentication token required")

    user = resolve_user_from_token(credentials.credentials, db)

    if not user.is_active:
        raise AuthorizationError(ACCOUNT_DISABLED_MESSAGE)

    return user

async def get_current_active_user(
    current_user: User = Depends(get_current_user)
) -> User:
    """Authenticated, enabled, and email-verified.

    Email verification is enforced here rather than on each route: this is the
    dependency every feature endpoint already uses, so putting the check in one
    place means a new route can't accidentally skip it.

    The handful of endpoints an unverified user still needs — reading their own
    profile (the frontend's session check), logging out, and requesting a new
    verification code — deliberately depend on `get_current_user` instead, or
    they'd have no way to reach the verification screen at all.
    """
    if not current_user.is_active:
        raise AuthorizationError(ACCOUNT_DISABLED_MESSAGE)
    if not current_user.is_verified:
        raise AuthorizationError(
            "Email address not verified. Check your inbox for the verification code."
        )
    return current_user

# Kept as an explicit alias: some routes read better naming the requirement
# outright, and it documents that verification is part of the active check.
get_current_verified_user = get_current_active_user

async def require_not_guest(
    current_user: User = Depends(get_current_active_user)
) -> User:
    """Reject demo-mode sessions.

    The guest middleware in `main.py` already refuses every unsafe HTTP method,
    so this is defence in depth rather than the primary control — use it on
    routes where the restriction is part of the route's own contract (the AI
    advisor) so the rule is visible at the definition instead of only in a
    middleware allowlist.
    """
    if is_guest_user(current_user):
        raise AuthorizationError(GUEST_READONLY_MESSAGE)
    return current_user


async def require_admin(
    current_user: User = Depends(get_current_active_user)
) -> User:
    """
    Require the current user to be an administrator.

    Admins are defined by the ADMIN_EMAILS setting (comma-separated). The list is
    empty by default, so privileged routes (e.g. database backup/restore) are
    locked down until an operator explicitly opts specific accounts in.
    """
    admins = settings.admin_email_list
    email = (current_user.email or "").strip().lower()
    if not email or email not in admins or is_guest_user(current_user):
        raise AuthorizationError("Administrator privileges required")
    return current_user

def get_optional_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: Session = Depends(get_db)
) -> Optional[User]:
    """
    Get the current user if token is provided, otherwise return None
    Useful for endpoints that work for both authenticated and anonymous users
    """
    if not credentials:
        return None
    
    try:
        return get_current_user(credentials, db)
    except Exception:
        return None


def enforce_rate_limit(
    scope: str,
    identifier,
    limit: int,
    window_seconds: int,
    message: str = "Too many requests. Please try again later.",
) -> None:
    """Count one request against a per-key limit; raise RateLimitError (429) once over it.

    `scope` names the limit ("advisor", "login", ...), `identifier` is whatever
    it is counted per (a user id, a validated client IP). At most `limit` calls
    are allowed per `window_seconds` for each (scope, identifier) pair; the
    window is fixed from the first call. The error carries Retry-After.
    """
    retry_after = redis_client.hit_rate_limit(f"{scope}:{identifier}", limit, window_seconds)
    if retry_after:
        raise RateLimitError(message, retry_after=retry_after)

def require_user_access(resource_user_id: int):
    """
    Dependency factory to ensure user can only access their own resources
    """
    async def check_user_access(
        current_user: User = Depends(get_current_active_user)
    ) -> User:
        if current_user.id != resource_user_id:
            raise AuthorizationError("Access denied: Cannot access other user's resources")
        return current_user
    
    return check_user_access

class RequestIDMiddleware:
    """
    Middleware to add unique request ID to each request
    """
    def __init__(self, app):
        self.app = app
    
    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            request_id = str(uuid.uuid4())
            scope["state"]["request_id"] = request_id
        
        await self.app(scope, receive, send)