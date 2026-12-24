#!/usr/bin/env python3
"""
Authentication API endpoints
User registration, login, logout, profile management
"""

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, EmailStr, Field, field_validator
from typing import Optional, Dict, Any
from datetime import datetime, timedelta
import hashlib
import logging
import math
import time

from core.config import settings
from core.dependencies import (
    ACCOUNT_DISABLED_MESSAGE,
    get_db,
    get_current_active_user,
    get_current_user,
)
from core.auth import auth_manager
from core.errors import (
    APIError,
    AuthenticationError,
    AuthorizationError,
    ValidationError,
    NotFoundError,
    DatabaseError,
    RateLimitError,
    ServiceUnavailableError,
)
from core.guest import (
    GUEST_CLAIM,
    GUEST_MAX_PER_IP,
    GUEST_TOKEN_MINUTES,
    GUEST_WINDOW_SECONDS,
)
from database.models import User
from core.redis_client import redis_client
from core.audit import log_audit_event
from core.validators import (
    MAX_LOGIN_PASSWORD_LENGTH,
    get_client_ip,
    normalize_email,
    validate_currency,
    validate_login_identifier,
    validate_password_strength,
    validate_person_name,
    validate_timezone,
    validate_username,
)
from services.email_service import email_service, run_in_background

logger = logging.getLogger(__name__)

router = APIRouter()

# Login throttle. Counted per (client IP, account) so neither a shared egress
# IP nor a targeted account can be used to lock out a third party. The account
# part is the resolved user id, so guessing by username and by email draws on
# the same budget; identifiers that match no account are counted under a hash,
# which keeps the key a fixed size whatever was typed.
MAX_LOGIN_ATTEMPTS = 10
LOGIN_ATTEMPT_WINDOW_SECONDS = 900  # 15 minutes

# Wrong current-password guesses on change-password, per account.
MAX_PASSWORD_CHANGE_ATTEMPTS = 5
PASSWORD_CHANGE_WINDOW_SECONDS = 900

REVOCATION_UNAVAILABLE_MESSAGE = (
    "Sessions cannot be revoked right now. Nothing was changed; please try again shortly."
)

# Security scheme for token extraction
security = HTTPBearer()

async def get_current_token(credentials: HTTPAuthorizationCredentials = Depends(security)) -> str:
    """Extract the current JWT token"""
    return credentials.credentials

def _no_store(response: Response) -> None:
    """Keep a token-bearing response out of browser and proxy caches."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"

def _user_agent(request: Request) -> str:
    return request.headers.get("user-agent", "unknown")

def _login_throttle_key(client_ip: str, user: Optional[User], identifier: str) -> str:
    if user is not None:
        subject = f"u{user.id}"
    else:
        subject = "x" + hashlib.sha256(identifier.lower().encode("utf-8", "surrogatepass")).hexdigest()[:32]
    return f"login:{client_ip}:{subject}"

def _record_session(db: Session, user: User, user_agent: str, client_ip: str) -> None:
    """Bookkeeping after a successful sign-in. Never fails the sign-in itself.

    UserSession rows are informational (nothing reads them to gate a request),
    so expired ones are simply dropped here rather than by a separate job.
    """
    try:
        auth_manager.cleanup_expired_sessions(db)
        auth_manager.create_user_session(db, user.id, user_agent, client_ip)
        user.last_login = datetime.utcnow()
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Could not record session for user %s", user.id)

def _blacklist_presented_token(token: str) -> bool:
    """Blacklist a token for its remaining lifetime; True only if it was recorded."""
    payload = auth_manager.verify_token(token)
    remaining_seconds = max(1, math.ceil(payload["exp"] - time.time()))
    return redis_client.blacklist_token(token, remaining_seconds)

# Pydantic models for requests and responses
class UserRegistration(BaseModel):
    username: str
    email: EmailStr
    password: str
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    timezone: Optional[str] = "UTC"
    preferred_currency: Optional[str] = "USD"

    _username = field_validator('username')(validate_username)
    _email = field_validator('email')(normalize_email)
    _password = field_validator('password')(validate_password_strength)
    _names = field_validator('first_name', 'last_name')(validate_person_name)

    @field_validator('timezone')
    @classmethod
    def _timezone(cls, v):
        return validate_timezone(v) or "UTC"

    @field_validator('preferred_currency')
    @classmethod
    def _currency(cls, v):
        return validate_currency(v) or "USD"

class UserLogin(BaseModel):
    username: str  # Can be username or email
    password: str = Field(max_length=MAX_LOGIN_PASSWORD_LENGTH)

    _username = field_validator('username')(validate_login_identifier)

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: Dict[str, Any]

class UserProfile(BaseModel):
    id: int
    username: str
    email: str
    first_name: Optional[str]
    last_name: Optional[str]
    timezone: str
    preferred_currency: str
    is_active: bool
    is_verified: bool
    created_at: datetime
    last_login: Optional[datetime]

class UserProfileUpdate(BaseModel):
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    timezone: Optional[str] = None
    preferred_currency: Optional[str] = None

    _names = field_validator('first_name', 'last_name')(validate_person_name)
    _timezone = field_validator('timezone')(validate_timezone)
    _currency = field_validator('preferred_currency')(validate_currency)

class PasswordChange(BaseModel):
    current_password: str = Field(max_length=MAX_LOGIN_PASSWORD_LENGTH)
    new_password: str

    _new_password = field_validator('new_password')(validate_password_strength)

@router.post("/auth/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
async def register_user(
    user_data: UserRegistration,
    request: Request,
    response: Response,
    db: Session = Depends(get_db)
):
    """
    Register a new user account
    """
    client_ip = get_client_ip(request)
    user_agent = _user_agent(request)
    try:
        # Usernames and emails are unique regardless of case; the lower()
        # comparison also catches rows stored before emails were normalized.
        existing_user = db.query(User).filter(
            or_(
                func.lower(User.username) == user_data.username.lower(),
                func.lower(User.email) == user_data.email,
            )
        ).first()

        if existing_user:
            # A username collision is safe to state plainly — usernames are public
            # and the user has to be told to pick another. An *email* collision is
            # not: saying "email already registered" confirms an address has an
            # account here. Both cases therefore return the same wording, and
            # the real reason is recorded only in the audit log.
            reason = "username_taken" if existing_user.username.lower() == user_data.username.lower() else "email_taken"
            log_audit_event(db, None, "register", f"Registration failed: {reason}",
                             ip_address=client_ip, user_agent=user_agent, success=False, error_message=reason)
            raise ValidationError("Username or email is unavailable")

        hashed_password = await run_in_threadpool(auth_manager.get_password_hash, user_data.password)

        new_user = User(
            username=user_data.username,
            email=user_data.email,
            hashed_password=hashed_password,
            first_name=user_data.first_name,
            last_name=user_data.last_name,
            timezone=user_data.timezone,
            preferred_currency=user_data.preferred_currency,
            is_active=True,
            is_verified=False  # Require email verification
        )

        db.add(new_user)
        try:
            db.commit()
        except IntegrityError:
            # Lost a race with a concurrent registration of the same name/email.
            db.rollback()
            raise ValidationError("Username or email is unavailable")
        db.refresh(new_user)

    except APIError:
        raise
    except Exception:
        db.rollback()
        logger.exception("Registration failed (ip=%s)", client_ip)
        raise DatabaseError("Failed to create user account")

    # The account exists from here on, so nothing below may turn this request
    # into an error: the client would retry and find the username taken.
    token_data = {"sub": str(new_user.id), "username": new_user.username}
    access_token = auth_manager.create_access_token(token_data)

    _record_session(db, new_user, user_agent, client_ip)

    log_audit_event(db, new_user.id, "register", f"User '{new_user.username}' registered",
                     entity_type="user", entity_id=new_user.id, ip_address=client_ip, user_agent=user_agent)

    # First verification code. SMTP is slow and can fail, so it goes out after
    # the response; /auth/resend-verification covers a send that did not arrive.
    run_in_background(email_service.issue_verification_code, new_user.email)

    _no_store(response)
    return TokenResponse(
        access_token=access_token,
        token_type="bearer",
        expires_in=auth_manager.access_token_expire_minutes * 60,
        user={
            "id": new_user.id,
            "username": new_user.username,
            "email": new_user.email,
            "is_verified": new_user.is_verified
        }
    )

@router.post("/auth/guest", response_model=TokenResponse)
async def guest_login(request: Request, response: Response, db: Session = Depends(get_db)):
    """Start a read-only demo session — no signup, no credentials.

    Every guest is issued a short-lived token pointing at the *same* seeded demo
    account (`backend/create_demo_account.py`), so there is nothing to create here
    and nothing to clean up afterwards: the portfolio, the analytics and the
    exported reports a guest sees are the ones that were generated once for that
    account, not regenerated per visitor.

    The token carries a `guest` claim which the middleware in `main.py` uses to
    refuse every unsafe HTTP method, keeping the shared account read-only.
    """
    if not settings.guest_mode_enabled:
        raise NotFoundError("Demo mode is not available")

    client_ip = get_client_ip(request)

    # This endpoint takes no credentials, so the IP is the only thing to throttle
    # on. Without it, anyone could mint tokens in a loop and drive traffic to the
    # market-data and export endpoints on our Binance rate limit.
    retry_after = redis_client.hit_rate_limit(f"guest:{client_ip}", GUEST_MAX_PER_IP, GUEST_WINDOW_SECONDS)
    if retry_after:
        raise RateLimitError(
            "Too many demo sessions from this address. Please try again later.",
            retry_after=retry_after,
        )

    demo_user = db.query(User).filter(
        func.lower(User.email) == settings.demo_user_email.strip().lower()
    ).order_by(User.id).first()
    if not demo_user or not demo_user.is_active:
        # Misconfiguration (seeder never run), not a client error — but don't
        # advertise which of the two it is.
        raise NotFoundError("Demo mode is not available")

    access_token = auth_manager.create_access_token(
        {
            "sub": str(demo_user.id),
            "username": demo_user.username,
            GUEST_CLAIM: True,
        },
        expires_delta=timedelta(minutes=GUEST_TOKEN_MINUTES),
    )

    # Deliberately no UserSession row and no audit entry: guests are anonymous
    # and share one user_id, so both would accumulate thousands of identical
    # rows that identify nobody.
    _no_store(response)
    return TokenResponse(
        access_token=access_token,
        expires_in=GUEST_TOKEN_MINUTES * 60,
        user={
            "id": demo_user.id,
            "username": demo_user.username,
            "email": demo_user.email,
            "first_name": demo_user.first_name,
            "last_name": demo_user.last_name,
            "is_active": True,
            "is_verified": True,
            "is_guest": True,
        },
    )


@router.post("/auth/login", response_model=TokenResponse)
async def login_user(
    login_data: UserLogin,
    request: Request,
    response: Response,
    db: Session = Depends(get_db)
):
    """
    Authenticate user and return access token
    """
    client_ip = get_client_ip(request)
    user_agent = _user_agent(request)
    identifier = login_data.username
    try:
        user = auth_manager.find_user_by_identifier(db, identifier)
        rate_key = _login_throttle_key(client_ip, user, identifier)

        # Every attempt is counted before any password work (one atomic step,
        # so parallel guesses cannot all pass the check first), and a locked-out
        # attacker can't keep consuming bcrypt CPU. A success clears the count.
        retry_after = redis_client.hit_rate_limit(rate_key, MAX_LOGIN_ATTEMPTS, LOGIN_ATTEMPT_WINDOW_SECONDS)
        if retry_after:
            log_audit_event(db, None, "login", f"Login blocked for '{identifier}': too many attempts",
                             ip_address=client_ip, user_agent=user_agent, success=False, error_message="rate_limited")
            raise RateLimitError(
                "Too many failed login attempts. Please try again later.",
                retry_after=retry_after,
            )

        password_ok = await run_in_threadpool(auth_manager.check_password, user, login_data.password)

        if not password_ok:
            log_audit_event(db, None, "login", f"Login failed for '{identifier}': invalid credentials",
                             ip_address=client_ip, user_agent=user_agent, success=False, error_message="invalid_credentials")
            raise AuthenticationError("Invalid username/email or password")

        if not user.is_active:
            log_audit_event(db, user.id, "login", f"Login failed for '{user.username}': account disabled",
                             ip_address=client_ip, user_agent=user_agent, success=False, error_message="account_disabled")
            raise AuthorizationError(ACCOUNT_DISABLED_MESSAGE)

        # The seeded demo account has only a random, discarded password
        # (create_demo_account.py) and must only be reachable through
        # /auth/guest, whose tokens carry the `guest` claim the middleware
        # keys its read-only restrictions on. A normal /auth/login token for
        # this account would carry no such claim, silently escaping every
        # guest restriction (writes, the AI advisor) on the one account every
        # visitor shares. Reject exactly like a wrong password so the account
        # isn't distinguishable from any other via this endpoint.
        if user.email.lower() == settings.demo_user_email.strip().lower():
            log_audit_event(db, user.id, "login", "Login rejected for demo account via password auth",
                             ip_address=client_ip, user_agent=user_agent, success=False, error_message="demo_account_login_blocked")
            raise AuthenticationError("Invalid username/email or password")

        redis_client.clear_rate_limit(rate_key)

        token_data = {"sub": str(user.id), "username": user.username}
        access_token = auth_manager.create_access_token(token_data)

        _record_session(db, user, user_agent, client_ip)

        log_audit_event(db, user.id, "login", f"User '{user.username}' logged in",
                         entity_type="user", entity_id=user.id, ip_address=client_ip, user_agent=user_agent)

        _no_store(response)
        return TokenResponse(
            access_token=access_token,
            token_type="bearer",
            expires_in=auth_manager.access_token_expire_minutes * 60,
            user={
                "id": user.id,
                "username": user.username,
                "email": user.email,
                "is_verified": user.is_verified
            }
        )

    except APIError:
        raise
    except Exception:
        db.rollback()
        logger.exception("Login failed unexpectedly (ip=%s)", client_ip)
        raise DatabaseError("Login failed")

def _logout(request: Request, current_user: User, current_token: str, db: Session, method: str) -> Dict[str, Any]:
    try:
        token_invalidated = _blacklist_presented_token(current_token)
    except Exception:
        logger.exception("Logout failed for user %s", current_user.id)
        raise DatabaseError("Logout failed")

    log_audit_event(db, current_user.id, "logout", f"User '{current_user.username}' logged out ({method})",
                     entity_type="user", entity_id=current_user.id,
                     ip_address=get_client_ip(request), user_agent=_user_agent(request),
                     success=token_invalidated,
                     error_message=None if token_invalidated else "blacklist_unavailable")

    return {
        "message": "Successfully logged out" if token_invalidated
        else "Logged out (token blacklisting unavailable)",
        "method": method,
        "token_invalidated": token_invalidated,
    }

@router.get("/auth/logout")
async def logout_user_get(
    request: Request,
    current_user: User = Depends(get_current_user),
    current_token: str = Depends(get_current_token),
    db: Session = Depends(get_db)
):
    """
    Logout current user (GET method for compatibility).
    Blacklists the presented token for its remaining lifetime, same as POST.
    """
    try:
        payload = auth_manager.verify_token(current_token)
        remaining_seconds = max(0, int(payload.get("exp", 0) - datetime.utcnow().timestamp()))
        token_invalidated = True
        if remaining_seconds > 0:
            token_invalidated = bool(redis_client.blacklist_token(current_token, remaining_seconds))

        log_audit_event(db, current_user.id, "logout", f"User '{current_user.username}' logged out (GET)",
                         entity_type="user", entity_id=current_user.id,
                         ip_address=request.client.host if request.client else "unknown",
                         user_agent=request.headers.get("user-agent", "unknown"))

        return {
            "message": "Successfully logged out",
            "method": "GET",
            "token_invalidated": token_invalidated,
        }

    except Exception as e:
        raise DatabaseError(f"Logout failed: {str(e)}")

@router.post("/auth/logout")
async def logout_user(
    request: Request,
    current_user: User = Depends(get_current_user),
    current_token: str = Depends(get_current_token),
    db: Session = Depends(get_db)
):
    """
    Logout current user (invalidate current session)
    """
    try:
        # Get token expiration time to set blacklist expiration
        payload = auth_manager.verify_token(current_token)
        exp_timestamp = payload.get("exp", 0)
        current_timestamp = datetime.utcnow().timestamp()

        # Calculate remaining time until token expires
        remaining_seconds = max(0, int(exp_timestamp - current_timestamp))

        log_audit_event(db, current_user.id, "logout", f"User '{current_user.username}' logged out (POST)",
                         entity_type="user", entity_id=current_user.id,
                         ip_address=request.client.host if request.client else "unknown",
                         user_agent=request.headers.get("user-agent", "unknown"))

        # Blacklist the token for its remaining lifetime
        if remaining_seconds > 0:
            success = redis_client.blacklist_token(current_token, remaining_seconds)
            if success:
                return {
                    "message": "Successfully logged out",
                    "method": "POST",
                    "token_invalidated": True
                }
            else:
                return {
                    "message": "Logged out (token blacklisting unavailable)",
                    "method": "POST",
                    "token_invalidated": False
                }
        else:
            return {
                "message": "Successfully logged out (token already expired)",
                "method": "POST",
                "token_invalidated": True
            }

    except Exception as e:
        raise DatabaseError(f"Logout failed: {str(e)}")

@router.post("/auth/logout-all")
async def logout_all_devices(
    request: Request,
    current_user: User = Depends(get_current_user),
    current_token: str = Depends(get_current_token),
    db: Session = Depends(get_db)
):
    """
    Logout from all devices (invalidate all user sessions)
    """
    try:
        # Invalidate database sessions
        auth_manager.invalidate_user_sessions(db, current_user.id)

        # The DB session rows above are informational only -- nothing reads
        # them to gate a request. This epoch is what actually revokes every
        # outstanding token for this user (get_current_user rejects any
        # token whose iat predates it), not just the one presenting this
        # request.
        redis_client.invalidate_tokens_before_now(current_user.id)

        # Also blacklist current token
        payload = auth_manager.verify_token(current_token)
        exp_timestamp = payload.get("exp", 0)
        current_timestamp = datetime.utcnow().timestamp()
        remaining_seconds = max(0, int(exp_timestamp - current_timestamp))

        if remaining_seconds > 0:
            redis_client.blacklist_token(current_token, remaining_seconds)

        log_audit_event(db, current_user.id, "logout_all", f"User '{current_user.username}' logged out from all devices",
                         entity_type="user", entity_id=current_user.id,
                         ip_address=request.client.host if request.client else "unknown",
                         user_agent=request.headers.get("user-agent", "unknown"))

        return {
            "message": "Successfully logged out from all devices",
            "current_token_invalidated": True
        }
        
    except Exception as e:
        raise DatabaseError(f"Logout all failed: {str(e)}")

@router.get("/auth/profile", response_model=UserProfile)
async def get_user_profile(
    current_user: User = Depends(get_current_user)
):
    """
    Get current user's profile information
    """
    return UserProfile(
        id=current_user.id,
        username=current_user.username,
        email=current_user.email,
        first_name=current_user.first_name,
        last_name=current_user.last_name,
        timezone=current_user.timezone,
        preferred_currency=current_user.preferred_currency,
        is_active=current_user.is_active,
        is_verified=current_user.is_verified,
        created_at=current_user.created_at,
        last_login=current_user.last_login
    )

@router.put("/auth/profile", response_model=UserProfile)
async def update_user_profile(
    profile_data: UserProfileUpdate,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Update current user's profile information
    """
    try:
        # Update only provided fields
        if profile_data.first_name is not None:
            current_user.first_name = profile_data.first_name
        if profile_data.last_name is not None:
            current_user.last_name = profile_data.last_name
        if profile_data.timezone is not None:
            current_user.timezone = profile_data.timezone
        if profile_data.preferred_currency is not None:
            current_user.preferred_currency = profile_data.preferred_currency
        
        current_user.updated_at = datetime.utcnow()
        db.commit()
        db.refresh(current_user)
        
        return UserProfile(
            id=current_user.id,
            username=current_user.username,
            email=current_user.email,
            first_name=current_user.first_name,
            last_name=current_user.last_name,
            timezone=current_user.timezone,
            preferred_currency=current_user.preferred_currency,
            is_active=current_user.is_active,
            is_verified=current_user.is_verified,
            created_at=current_user.created_at,
            last_login=current_user.last_login
        )
        
    except Exception as e:
        raise DatabaseError(f"Failed to update profile: {str(e)}")

@router.post("/auth/change-password")
async def change_password(
    password_data: PasswordChange,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Change user's password
    """
    try:
        # Verify current password
        if not auth_manager.verify_password(password_data.current_password, current_user.hashed_password):
            raise AuthenticationError("Current password is incorrect")
        
        # Hash new password
        new_hashed_password = auth_manager.get_password_hash(password_data.new_password)
        
        # Update password
        current_user.hashed_password = new_hashed_password
        current_user.updated_at = datetime.utcnow()
        db.commit()
        
        # Invalidate all sessions (force re-login on all devices). The DB rows
        # deleted here are informational only; the epoch below is what actually
        # revokes every outstanding token, including this request's own.
        auth_manager.invalidate_user_sessions(db, current_user.id)
        redis_client.invalidate_tokens_before_now(current_user.id)

        return {"message": "Password changed successfully. Please log in again on all devices."}
        
    except AuthenticationError:
        raise
    except Exception as e:
        raise DatabaseError(f"Failed to change password: {str(e)}")

@router.get("/auth/verify-token")
async def verify_token(
    current_user: User = Depends(get_current_user)
):
    """
    Verify if the current token is valid
    """
    return {
        "valid": True,
        "user": {
            "id": current_user.id,
            "username": current_user.username,
            "is_active": current_user.is_active
        }
    }