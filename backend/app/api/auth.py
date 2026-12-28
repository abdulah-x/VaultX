#!/usr/bin/env python3
"""
Authentication API endpoints
User registration, login, logout, token refresh, sessions, profile management
"""

from fastapi import APIRouter, Depends, Path, Request, Response, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from pydantic import BaseModel, EmailStr, Field, field_validator
from typing import Optional, Dict, Any, Tuple
from datetime import datetime, timedelta
import hashlib
import hmac
import logging
import math
import time

from core.config import settings
from core.dependencies import (
    ACCOUNT_DISABLED_MESSAGE,
    enforce_rate_limit,
    get_db,
    get_current_active_user,
    get_current_user,
)
from core.auth import (
    ACCESS_SESSION_CLAIM,
    REFRESH_OK,
    REFRESH_REUSED,
    auth_manager,
    keep_loaded_on_commit,
)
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
    GUEST_READONLY_MESSAGE,
    GUEST_TOKEN_MINUTES,
    GUEST_WINDOW_SECONDS,
    is_guest_user,
    token_is_guest,
)
from database.models import User, UserSession
from core.redis_client import redis_client
from core.audit import log_audit_event
from core.validators import (
    MAX_LOGIN_PASSWORD_LENGTH,
    get_client_ip,
    network_of,
    normalize_email,
    validate_currency,
    validate_login_identifier,
    validate_password_strength,
    validate_person_name,
    validate_timezone,
    validate_username,
)
from services.email_service import (
    OTP_LIFETIME_SECONDS,
    OTP_RESEND_COOLDOWN_SECONDS,
    email_service,
    email_verification_required,
    run_in_background,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# The handlers below that touch the database, Redis or bcrypt are plain `def`:
# FastAPI runs those on its worker threads, so none of that blocking work sits
# on the event loop. (Which is also why bcrypt is called directly in them.)

# Login throttle. Counted per (client IP, account) so neither a shared egress
# IP nor a targeted account can be used to lock out a third party. The account
# part is the resolved user id, so guessing by username and by email draws on
# the same budget; identifiers that match no account are counted under a hash,
# which keeps the key a fixed size whatever was typed.
MAX_LOGIN_ATTEMPTS = 10
LOGIN_ATTEMPT_WINDOW_SECONDS = 900  # 15 minutes

# The same account tried from many addresses at once. Only for networks the
# account has no session from, so a flood of guesses cannot lock its owner out
# of the places they use (and a password reset works from anywhere).
MAX_LOGIN_ATTEMPTS_FROM_NEW_NETWORKS = 100
NEW_NETWORK_LOGIN_WINDOW_SECONDS = 3600

# Wrong current-password guesses, per account. One budget for every route that
# asks for the current password (change password, change email, delete
# account), so adding such a route does not add guesses.
MAX_PASSWORD_CHANGE_ATTEMPTS = 5
PASSWORD_CHANGE_WINDOW_SECONDS = 900

# Sign-ups per client IP. Each one costs a bcrypt hash and (with SMTP) an
# email, and creates a row nobody has to prove an address for.
REGISTER_MAX_PER_IP = 10
REGISTER_WINDOW_SECONDS = 3600

# Refresh calls per client IP. A session needs one per access-token lifetime;
# this leaves room for many users behind one address.
REFRESH_MAX_PER_IP = 60
REFRESH_WINDOW_SECONDS = 300

# Email changes: requests (each may send an email) and code guesses, per account.
EMAIL_CHANGE_REQUESTS_PER_USER = 5
EMAIL_CHANGE_REQUEST_WINDOW_SECONDS = 3600
# Codes sent to one new address, whichever accounts ask. Each code can be
# guessed at a few times, so without this many accounts together could have
# enough of them out to hit one, and could flood a mailbox.
EMAIL_CHANGE_CODES_PER_ADDRESS = 3
EMAIL_CHANGE_CONFIRM_ATTEMPTS = 10
EMAIL_CHANGE_CONFIRM_WINDOW_SECONDS = 900

REVOCATION_UNAVAILABLE_MESSAGE = (
    "Sessions cannot be revoked right now. Nothing was changed; please try again shortly."
)

# One wording for every refresh token that is not accepted: malformed, unknown,
# expired, revoked, already rotated.
INVALID_REFRESH_MESSAGE = "Invalid or expired refresh token"

INVALID_EMAIL_CHANGE_CODE_MESSAGE = "Invalid or expired confirmation code"
EMAIL_UNAVAILABLE_MESSAGE = "Email address is unavailable"
EMAIL_DELIVERY_UNAVAILABLE_MESSAGE = (
    "Email delivery is not configured on this server, so the new address cannot be verified."
)

# Security scheme for token extraction
security = HTTPBearer()

async def get_current_token(credentials: HTTPAuthorizationCredentials = Depends(security)) -> str:
    """Extract the current JWT token"""
    return credentials.credentials

async def get_current_account_user(
    current_user: User = Depends(get_current_user),
    current_token: str = Depends(get_current_token),
) -> User:
    """A signed-in account of its own: any real user, never a demo session.

    The guest middleware only refuses unsafe methods, so a GET that shows
    account-level data (sessions, the data export) names the rule itself.
    Verification is not required: an unverified user can still see and end
    their own sessions.
    """
    if is_guest_user(current_user) or token_is_guest(current_token):
        raise AuthorizationError(GUEST_READONLY_MESSAGE)
    return current_user

def _no_store(response: Response) -> None:
    """Keep a token-bearing response out of browser and proxy caches."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"

def request_user_agent(request: Request) -> str:
    return request.headers.get("user-agent", "unknown")

def _login_throttle_key(client_ip: str, user: Optional[User], identifier: str) -> str:
    if user is not None:
        subject = f"u{user.id}"
    else:
        subject = "x" + hashlib.sha256(identifier.lower().encode("utf-8", "surrogatepass")).hexdigest()[:32]
    return f"login:{network_of(client_ip)}:{subject}"

def is_demo_email(email: Optional[str]) -> bool:
    return (email or "").strip().lower() == settings.demo_user_email.strip().lower()

def persistent_user(db: Session, current_user: User) -> User:
    """The caller's row, attached to this request's session, for writing.

    `current_user` comes from the auth dependency, which may hand it over
    already detached from any session (it releases its connection once the
    user is loaded). Assigning to a detached object and committing writes
    nothing, so every handler that changes the user loads it here first. When
    the object is still attached this is an identity-map hit, not a query.
    """
    user = db.get(User, current_user.id)
    if user is None:
        raise AuthenticationError("User not found")
    return user

def may_waive_verification(email: Optional[str]) -> bool:
    """Whether an address may be accepted without proof of ownership.

    Never for an address in ADMIN_EMAILS: admin rights are granted by address
    alone, so an unverified claim to one must not become a usable account.
    """
    return (email or "").strip().lower() not in settings.admin_email_list

def _waive_verification_if_not_required(db: Session, user: User, reason: str) -> bool:
    """Activate an unverified account when this server does not verify addresses.

    Returns True if the account was activated; the caller commits. The address
    is recorded as unproven (AuthManager.mark_email_unproven).
    """
    if user.is_verified or email_verification_required():
        return False
    if not may_waive_verification(user.email):
        logger.warning(
            "User %s has an administrator address and stays unverified: admin addresses "
            "are never activated without email verification.", user.id
        )
        return False
    user.is_verified = True
    auth_manager.mark_email_unproven(db, user.id, reason)
    logger.warning(
        "User %s activated WITHOUT email verification (%s): this server does not "
        "require it (no SMTP configured, or REQUIRE_EMAIL_VERIFICATION=false).", user.id, reason
    )
    return True

def _distrust_unproven_admin_address(db: Session, user: User) -> bool:
    """Lock an account that holds an administrator address it never proved.

    An address can be added to ADMIN_EMAILS after someone registered it on a
    server that was not verifying addresses. Admin rights follow the address,
    so such an account goes back to unverified (and so to no access at all)
    until it proves ownership. Returns True if it was locked; caller commits.
    """
    if not user.is_verified or may_waive_verification(user.email):
        return False
    if not auth_manager.email_is_unproven(db, user.id):
        return False
    user.is_verified = False
    logger.warning(
        "User %s holds an administrator address that was never verified; the account "
        "is set back to unverified until it is.", user.id
    )
    return True

def _purge_expired_sessions_occasionally(db: Session) -> None:
    """Drop expired session rows at most once an hour, across all workers."""
    if not redis_client.acquire_cooldown("session_purge", 3600):
        return
    try:
        with db.begin_nested():
            auth_manager.purge_expired_sessions(db)
    except Exception:
        logger.exception("Could not purge expired sessions")

def sign_in(db: Session, user: User, user_agent: str, client_ip: str) -> Tuple[str, Optional[str], Optional[UserSession]]:
    """Start a session for an authenticated user and mint its tokens.

    Returns (access_token, refresh_token, session). Commits once, together
    with anything the caller has pending on `db`. Never fails the sign-in
    itself: if the session cannot be recorded the user still gets an access
    token, just without a refresh token (and with no session to list or end).
    """
    session: Optional[UserSession] = None
    refresh_token: Optional[str] = None
    try:
        with db.begin_nested():
            session, refresh_token = auth_manager.start_session(db, user.id, user_agent, client_ip)
    except Exception:
        session, refresh_token = None, None
        logger.exception("Could not create a session for user %s; signing in without a refresh token", user.id)

    try:
        user.last_login = datetime.utcnow()
        _purge_expired_sessions_occasionally(db)
        with keep_loaded_on_commit(db):
            db.commit()
    except Exception:
        db.rollback()
        session, refresh_token = None, None
        logger.exception("Could not record the sign-in of user %s", user.id)

    claims = {"sub": str(user.id), "username": user.username}
    if session is not None:
        claims[ACCESS_SESSION_CLAIM] = session.session_token
    return auth_manager.create_access_token(claims), refresh_token, session

def refresh_expires_in(session: Optional[UserSession]) -> Optional[int]:
    """Seconds until the session's refresh token stops being accepted."""
    if session is None or session.expires_at is None:
        return None
    return max(0, int((session.expires_at - datetime.utcnow()).total_seconds()))

def token_session_id(token: str) -> Optional[str]:
    """The `sid` claim of an already-validated access token, if it has one."""
    try:
        sid = auth_manager.verify_token(token).get(ACCESS_SESSION_CLAIM)
    except AuthenticationError:
        return None
    return sid if isinstance(sid, str) and sid else None

def _blacklist_presented_token(token: str) -> bool:
    """Blacklist a token for its remaining lifetime; True only if it was recorded."""
    payload = auth_manager.verify_token(token)
    remaining_seconds = max(1, math.ceil(payload["exp"] - time.time()))
    return redis_client.blacklist_token(token, remaining_seconds)

def check_current_password(
    db: Session, user: User, password: str, action_type: str, what: str, client_ip: str, user_agent: str
) -> None:
    """Require the account's current password before a sensitive change.

    Raises RateLimitError after too many wrong guesses and ValidationError for
    a wrong one (422, not 401: the session is fine, and a 401 makes clients
    drop it). A stolen session must not be a free oracle for the password.
    """
    rate_key = f"change_password:{user.id}"
    retry_after = redis_client.hit_rate_limit(
        rate_key, MAX_PASSWORD_CHANGE_ATTEMPTS, PASSWORD_CHANGE_WINDOW_SECONDS
    )
    if retry_after:
        log_audit_event(db, user.id, action_type, f"{what} blocked: too many attempts",
                         entity_type="user", entity_id=user.id, ip_address=client_ip,
                         user_agent=user_agent, success=False, error_message="rate_limited")
        raise RateLimitError(
            "Too many incorrect password attempts. Please try again later.",
            retry_after=retry_after,
        )

    if not auth_manager.verify_password(password, user.hashed_password):
        log_audit_event(db, user.id, action_type, f"{what} failed: wrong current password",
                         entity_type="user", entity_id=user.id, ip_address=client_ip,
                         user_agent=user_agent, success=False, error_message="invalid_current_password")
        raise ValidationError("Current password is incorrect")

    redis_client.clear_rate_limit(rate_key)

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
    # Present for sessions that can be refreshed (not for guests): exchange it
    # at POST /auth/refresh for a new access token before or after this one
    # expires. It is replaced on every use.
    refresh_token: Optional[str] = None
    refresh_expires_in: Optional[int] = None
    session_id: Optional[int] = None

class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=1, max_length=512)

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

class EmailChangeRequest(BaseModel):
    new_email: EmailStr
    current_password: str = Field(max_length=MAX_LOGIN_PASSWORD_LENGTH)

    _new_email = field_validator('new_email')(normalize_email)

class EmailChangeConfirmation(BaseModel):
    code: str = Field(min_length=1, max_length=12)

    @field_validator('code')
    @classmethod
    def _code(cls, v):
        return v.strip()

@router.post("/auth/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
def register_user(
    user_data: UserRegistration,
    request: Request,
    response: Response,
    db: Session = Depends(get_db)
):
    """
    Register a new user account
    """
    client_ip = get_client_ip(request)
    user_agent = request_user_agent(request)

    # Counted before the bcrypt hash and before anything is written.
    enforce_rate_limit(
        "register", network_of(client_ip), REGISTER_MAX_PER_IP, REGISTER_WINDOW_SECONDS,
        "Too many sign-up attempts from this address. Please try again later.",
    )

    # Without a way to send a code (or when the operator turned verification
    # off) the account is usable straight away; otherwise it has to verify.
    # An administrator address is never taken on trust.
    verification_waived = not email_verification_required() and may_waive_verification(user_data.email)

    try:
        # Usernames and emails are unique regardless of case; the lower()
        # comparison also catches rows stored before emails were normalized.
        existing_user = db.query(User).filter(
            or_(
                func.lower(User.username) == user_data.username.lower(),
                func.lower(User.email) == user_data.email,
            )
        ).first()

        # The demo address is reserved even before the demo account is seeded:
        # whoever held it would become what every guest session is shown.
        if existing_user or is_demo_email(user_data.email):
            # A username collision is safe to state plainly — usernames are public
            # and the user has to be told to pick another. An *email* collision is
            # something to announce, so both cases share one wording and the real
            # reason goes to the audit log only. That hides it from a person, not
            # from a script: a fresh username refused with this answer means the
            # address is known. What bounds such a script is the limit above.
            if existing_user is None:
                reason = "email_reserved"
            elif existing_user.username.lower() == user_data.username.lower():
                reason = "username_taken"
            else:
                reason = "email_taken"
            log_audit_event(db, None, "register", f"Registration failed: {reason}",
                             ip_address=client_ip, user_agent=user_agent, success=False, error_message=reason)
            raise ValidationError("Username or email is unavailable")

        hashed_password = auth_manager.get_password_hash(user_data.password)

        new_user = User(
            username=user_data.username,
            email=user_data.email,
            hashed_password=hashed_password,
            first_name=user_data.first_name,
            last_name=user_data.last_name,
            timezone=user_data.timezone,
            preferred_currency=user_data.preferred_currency,
            is_active=True,
            is_verified=verification_waived,
        )

        db.add(new_user)
        try:
            db.flush()
            if verification_waived:
                auth_manager.mark_email_unproven(db, new_user.id, "registration")
            db.commit()
        except IntegrityError:
            # Lost a race with a concurrent registration of the same name/email
            # (the unique indexes on lower(username) / lower(email) decide it).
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
    access_token, refresh_token, session = sign_in(db, new_user, user_agent, client_ip)

    log_audit_event(db, new_user.id, "register", f"User '{new_user.username}' registered",
                     entity_type="user", entity_id=new_user.id, ip_address=client_ip, user_agent=user_agent)

    if verification_waived:
        logger.warning(
            "User %s registered and was activated WITHOUT email verification: this server "
            "does not require it (no SMTP configured, or REQUIRE_EMAIL_VERIFICATION=false).",
            new_user.id,
        )
        log_audit_event(db, new_user.id, "email_verification_waived",
                         "Account activated without email verification (not required on this server)",
                         entity_type="user", entity_id=new_user.id, ip_address=client_ip, user_agent=user_agent)
    elif not email_service.can_deliver:
        logger.warning(
            "User %s registered but no verification code can be sent (SMTP is not "
            "configured); the account stays locked until it is verified.", new_user.id
        )
    else:
        # First verification code. SMTP is slow and can fail, so it goes out after
        # the response; /auth/resend-verification covers a send that did not arrive.
        run_in_background(email_service.issue_verification_code, new_user.email, client_ip, True)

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
        },
        refresh_token=refresh_token,
        refresh_expires_in=refresh_expires_in(session),
        session_id=session.id if session is not None else None,
    )

@router.post("/auth/guest", response_model=TokenResponse)
def guest_login(request: Request, response: Response, db: Session = Depends(get_db)):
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
    retry_after = redis_client.hit_rate_limit(f"guest:{network_of(client_ip)}", GUEST_MAX_PER_IP, GUEST_WINDOW_SECONDS)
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

    # Deliberately no UserSession row, no refresh token and no audit entry:
    # guests are anonymous and share one user_id, so the rows would accumulate
    # by the thousand and identify nobody, and a guest session is meant to end
    # with its token.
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
def login_user(
    login_data: UserLogin,
    request: Request,
    response: Response,
    db: Session = Depends(get_db)
):
    """
    Authenticate user and return access token
    """
    client_ip = get_client_ip(request)
    user_agent = request_user_agent(request)
    identifier = login_data.username
    try:
        user = auth_manager.find_user_by_identifier(db, identifier)
        rate_key = _login_throttle_key(client_ip, user, identifier)
        # For the audit log. What was typed is not written down when it matches
        # no account: people type their password into the wrong box.
        who = f"'{user.username}'" if user is not None else "an unknown account"

        # Every attempt is counted before any password work (one atomic step,
        # so parallel guesses cannot all pass the check first), and a locked-out
        # attacker can't keep consuming bcrypt CPU. A success clears the count.
        retry_after = redis_client.hit_rate_limit(rate_key, MAX_LOGIN_ATTEMPTS, LOGIN_ATTEMPT_WINDOW_SECONDS)
        if retry_after:
            log_audit_event(db, None, "login", f"Login blocked for {who}: too many attempts",
                             ip_address=client_ip, user_agent=user_agent, success=False, error_message="rate_limited")
            raise RateLimitError(
                "Too many failed login attempts. Please try again later.",
                retry_after=retry_after,
            )

        if user is not None and not auth_manager.has_signed_in_from(db, user.id, client_ip):
            retry_after = redis_client.hit_rate_limit(
                f"login_new_network:u{user.id}", MAX_LOGIN_ATTEMPTS_FROM_NEW_NETWORKS, NEW_NETWORK_LOGIN_WINDOW_SECONDS
            )
            if retry_after:
                log_audit_event(db, user.id, "login", "Login blocked: too many attempts from new networks",
                                 ip_address=client_ip, user_agent=user_agent, success=False,
                                 error_message="rate_limited_account")
                raise RateLimitError(
                    "Too many failed login attempts. Please try again later.",
                    retry_after=retry_after,
                )

        password_ok = auth_manager.check_password(user, login_data.password)
        if password_ok:
            # The password may have been changed while it was being checked.
            # From here to the commit in sign_in the row is locked, so a change
            # comes either before this look or after the session it must end.
            checked_hash = user.hashed_password
            user = auth_manager.lock_user(db, user.id)
            password_ok = user is not None and hmac.compare_digest(user.hashed_password, checked_hash)

        if not password_ok:
            log_audit_event(db, None, "login", f"Login failed for {who}: invalid credentials",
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
        if is_demo_email(user.email):
            log_audit_event(db, user.id, "login", "Login rejected for demo account via password auth",
                             ip_address=client_ip, user_agent=user_agent, success=False, error_message="demo_account_login_blocked")
            raise AuthenticationError("Invalid username/email or password")

        redis_client.clear_rate_limit(rate_key)

        # An account left unverified from a time this server could send codes
        # (or from before sign-up stopped requiring one) would otherwise be
        # locked out for good where no code can be sent any more.
        _distrust_unproven_admin_address(db, user)
        waived = _waive_verification_if_not_required(db, user, "login")

        access_token, refresh_token, session = sign_in(db, user, user_agent, client_ip)

        log_audit_event(db, user.id, "login", f"User '{user.username}' logged in",
                         entity_type="user", entity_id=user.id, ip_address=client_ip, user_agent=user_agent)
        if waived:
            log_audit_event(db, user.id, "email_verification_waived",
                             "Account activated without email verification (not required on this server)",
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
            },
            refresh_token=refresh_token,
            refresh_expires_in=refresh_expires_in(session),
            session_id=session.id if session is not None else None,
        )

    except APIError:
        raise
    except Exception:
        db.rollback()
        logger.exception("Login failed unexpectedly (ip=%s)", client_ip)
        raise DatabaseError("Login failed")

@router.post("/auth/refresh", response_model=TokenResponse)
def refresh_session(
    refresh_data: RefreshRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db)
):
    """
    Exchange a refresh token for a new access token and a new refresh token.

    The presented refresh token stops working with this call. Presenting it
    (or any older one) again ends the session it belongs to.
    """
    client_ip = get_client_ip(request)
    user_agent = request_user_agent(request)

    enforce_rate_limit(
        "auth_refresh", network_of(client_ip), REFRESH_MAX_PER_IP, REFRESH_WINDOW_SECONDS,
        "Too many token refresh attempts. Please try again later.",
    )

    try:
        outcome, session, new_refresh_token = auth_manager.rotate_session(
            db, refresh_data.refresh_token, user_agent, client_ip
        )

        if outcome == REFRESH_REUSED:
            # A token that was already rotated away came back: someone other
            # than the session's rightful client holds a copy. The session is
            # over for both; its access tokens are cut off as well.
            sid, user_id, session_id = session.session_token, session.user_id, session.id
            db.commit()
            auth_manager.mark_session_revoked(sid)
            log_audit_event(db, user_id, "refresh_token_reuse",
                             "A refresh token that had already been used was presented; the session was revoked",
                             entity_type="session", entity_id=session_id, ip_address=client_ip,
                             user_agent=user_agent, success=False, error_message="refresh_token_reuse")
            raise AuthenticationError(INVALID_REFRESH_MESSAGE)

        if outcome != REFRESH_OK:
            db.rollback()  # nothing changed; lets go of the row lock
            raise AuthenticationError(INVALID_REFRESH_MESSAGE)

        user = db.get(User, session.user_id)
        if user is None or is_demo_email(user.email):
            db.rollback()
            raise AuthenticationError(INVALID_REFRESH_MESSAGE)
        if not user.is_active:
            db.rollback()
            raise AuthorizationError(ACCOUNT_DISABLED_MESSAGE)

        _distrust_unproven_admin_address(db, user)
        waived = _waive_verification_if_not_required(db, user, "login")

        claims = {
            "sub": str(user.id),
            "username": user.username,
            ACCESS_SESSION_CLAIM: session.session_token,
        }
        session_id = session.id
        expires_in = refresh_expires_in(session)
        user_payload = {
            "id": user.id,
            "username": user.username,
            "email": user.email,
            "is_verified": user.is_verified,
        }
        with keep_loaded_on_commit(db):
            db.commit()

        # Minted only once the rotation is committed: if the commit fails the
        # old refresh token is still the valid one and nothing was handed out.
        access_token = auth_manager.create_access_token(claims)

        log_audit_event(db, user_payload["id"], "token_refresh",
                         f"Session refreshed for '{user_payload['username']}'",
                         entity_type="session", entity_id=session_id,
                         ip_address=client_ip, user_agent=user_agent)
        if waived:
            log_audit_event(db, user_payload["id"], "email_verification_waived",
                             "Account activated without email verification (not required on this server)",
                             entity_type="user", entity_id=user_payload["id"],
                             ip_address=client_ip, user_agent=user_agent)

        _no_store(response)
        return TokenResponse(
            access_token=access_token,
            token_type="bearer",
            expires_in=auth_manager.access_token_expire_minutes * 60,
            user=user_payload,
            refresh_token=new_refresh_token,
            refresh_expires_in=expires_in,
            session_id=session_id,
        )

    except APIError:
        raise
    except Exception:
        db.rollback()
        logger.exception("Token refresh failed unexpectedly (ip=%s)", client_ip)
        raise DatabaseError("Token refresh failed")

@router.post("/auth/logout")
def logout_user(
    request: Request,
    current_user: User = Depends(get_current_user),
    current_token: str = Depends(get_current_token),
    db: Session = Depends(get_db)
):
    """
    Logout current user: the presented access token stops working, and so does
    the refresh token of the session it belongs to.
    """
    try:
        token_invalidated = _blacklist_presented_token(current_token)
    except Exception:
        logger.exception("Logout failed for user %s", current_user.id)
        raise DatabaseError("Logout failed")

    # End the session too, so its refresh token cannot bring it back. Guest
    # tokens (and tokens from before sessions existed) have none.
    sid = token_session_id(current_token)
    if sid:
        try:
            session = auth_manager.find_session(db, current_user.id, sid)
            if session is not None and auth_manager.revoke_session(db, session, "logout"):
                with keep_loaded_on_commit(db):
                    db.commit()
            # Earlier access tokens of this session (from before its last
            # refresh) are not the one blacklisted above.
            auth_manager.mark_session_revoked(sid)
        except Exception:
            db.rollback()
            logger.exception("Could not end the session of user %s on logout", current_user.id)

    log_audit_event(db, current_user.id, "logout", f"User '{current_user.username}' logged out (POST)",
                     entity_type="user", entity_id=current_user.id,
                     ip_address=get_client_ip(request), user_agent=request_user_agent(request),
                     success=token_invalidated,
                     error_message=None if token_invalidated else "blacklist_unavailable")

    return {
        "message": "Successfully logged out" if token_invalidated
        else "Logged out (token blacklisting unavailable)",
        "method": "POST",
        "token_invalidated": token_invalidated,
    }

@router.post("/auth/logout-all")
def logout_all_devices(
    request: Request,
    current_user: User = Depends(get_current_user),
    current_token: str = Depends(get_current_token),
    db: Session = Depends(get_db)
):
    """
    Logout from all devices (invalidate all user sessions)
    """
    try:
        # This epoch is what revokes every outstanding access token for this
        # user (resolve_user_from_token rejects any token issued at or before
        # it), including the one presenting this request. Ending the session
        # rows below is what stops their refresh tokens.
        if not redis_client.invalidate_tokens_before_now(current_user.id):
            raise ServiceUnavailableError(REVOCATION_UNAVAILABLE_MESSAGE)

        auth_manager.revoke_user_sessions(db, current_user.id, "logout_all")
        with keep_loaded_on_commit(db):
            db.commit()

        log_audit_event(db, current_user.id, "logout_all", f"User '{current_user.username}' logged out from all devices",
                         entity_type="user", entity_id=current_user.id,
                         ip_address=get_client_ip(request), user_agent=request_user_agent(request))

        return {
            "message": "Successfully logged out from all devices",
            "current_token_invalidated": True
        }

    except APIError:
        raise
    except Exception:
        db.rollback()
        logger.exception("Logout-all failed for user %s", current_user.id)
        raise DatabaseError("Logout all failed")

def _session_payload(session: UserSession, current_sid: Optional[str]) -> Dict[str, Any]:
    """A session as its owner may see it. Never the token id or the hashes."""
    def iso(value: Optional[datetime]) -> Optional[str]:
        return value.isoformat() if value is not None else None

    return {
        "id": session.id,
        "current": bool(current_sid) and session.session_token == current_sid,
        "device": session.device_info,
        "ip_address": session.ip_address,
        "last_ip_address": session.last_ip_address or session.ip_address,
        "created_at": iso(session.created_at),
        "last_used_at": iso(session.last_used_at or session.created_at),
        "expires_at": iso(session.expires_at),
    }

@router.get("/auth/sessions")
def list_sessions(
    current_user: User = Depends(get_current_account_user),
    current_token: str = Depends(get_current_token),
    db: Session = Depends(get_db)
):
    """
    The signed-in user's active sessions, most recently used first. The one
    this request belongs to has `current: true`.
    """
    try:
        current_sid = token_session_id(current_token)
        sessions = [
            _session_payload(session, current_sid)
            for session in auth_manager.active_sessions(db, current_user.id)
        ]
    except Exception:
        db.rollback()
        logger.exception("Listing sessions failed for user %s", current_user.id)
        raise DatabaseError("Failed to list sessions")
    return {"sessions": sessions, "count": len(sessions)}

@router.delete("/auth/sessions/{session_id}")
def revoke_session(
    request: Request,
    session_id: int = Path(ge=1, le=2147483647),
    current_user: User = Depends(get_current_account_user),
    current_token: str = Depends(get_current_token),
    db: Session = Depends(get_db)
):
    """
    End one of the signed-in user's sessions: its refresh token stops working
    and so do the access tokens issued for it.
    """
    client_ip = get_client_ip(request)
    user_agent = request_user_agent(request)
    try:
        session = (
            db.query(UserSession)
            .filter(UserSession.id == session_id, UserSession.user_id == current_user.id)
            .with_for_update()
            .first()
        )
        # Someone else's session, an ended one and a missing one all look the same.
        if (
            session is None
            or session.revoked_at is not None
            or session.expires_at is None
            or session.expires_at <= datetime.utcnow()
        ):
            db.rollback()
            raise NotFoundError("Session not found")

        sid = session.session_token
        is_current = sid == token_session_id(current_token)
        auth_manager.revoke_session(db, session, "revoked_by_user")
        with keep_loaded_on_commit(db):
            db.commit()

        # The refresh token is dead as of the commit. This is what stops the
        # session's access tokens before they expire by themselves.
        access_tokens_revoked = auth_manager.mark_session_revoked(sid)
        if is_current:
            try:
                access_tokens_revoked = _blacklist_presented_token(current_token) or access_tokens_revoked
            except Exception:
                logger.exception("Could not blacklist the current token of user %s", current_user.id)

        log_audit_event(db, current_user.id, "session_revoked",
                         f"Session {session_id} ended by '{current_user.username}'",
                         entity_type="session", entity_id=session_id,
                         ip_address=client_ip, user_agent=user_agent,
                         success=True,
                         error_message=None if access_tokens_revoked else "access_token_revocation_unavailable")

        return {
            "message": "Session ended",
            "session_id": session_id,
            "current": is_current,
            # False only if Redis could not record it: the session's access
            # token then keeps working until it expires (at most
            # ACCESS_TOKEN_EXPIRE_MINUTES); it can no longer be refreshed.
            "access_token_revoked": access_tokens_revoked,
        }

    except APIError:
        raise
    except Exception:
        db.rollback()
        logger.exception("Revoking session %s failed for user %s", session_id, current_user.id)
        raise DatabaseError("Failed to end session")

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
def update_user_profile(
    profile_data: UserProfileUpdate,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Update current user's profile information
    """
    user_id = current_user.id
    try:
        user = persistent_user(db, current_user)

        # Only fields present in the request change. A name sent as "" clears
        # it; timezone and currency always keep a value.
        updates = profile_data.model_dump(exclude_unset=True)
        if "first_name" in updates:
            user.first_name = updates["first_name"]
        if "last_name" in updates:
            user.last_name = updates["last_name"]
        if updates.get("timezone") is not None:
            user.timezone = updates["timezone"]
        if updates.get("preferred_currency") is not None:
            user.preferred_currency = updates["preferred_currency"]

        user.updated_at = datetime.utcnow()
        db.commit()
        db.refresh(user)

        return UserProfile(
            id=user.id,
            username=user.username,
            email=user.email,
            first_name=user.first_name,
            last_name=user.last_name,
            timezone=user.timezone,
            preferred_currency=user.preferred_currency,
            is_active=user.is_active,
            is_verified=user.is_verified,
            created_at=user.created_at,
            last_login=user.last_login
        )

    except APIError:
        raise
    except Exception:
        db.rollback()
        logger.exception("Profile update failed for user %s", user_id)
        raise DatabaseError("Failed to update profile")

@router.post("/auth/change-password")
def change_password(
    password_data: PasswordChange,
    request: Request,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Change user's password
    """
    client_ip = get_client_ip(request)
    user_agent = request_user_agent(request)
    user_id = current_user.id
    try:
        user = persistent_user(db, current_user)

        check_current_password(
            db, user, password_data.current_password, "password_change", "Password change",
            client_ip, user_agent,
        )

        if password_data.new_password == password_data.current_password:
            raise ValidationError("New password must be different from the current password")

        new_hashed_password = auth_manager.get_password_hash(password_data.new_password)

        # Locked until the commit, so that a sign-in with the old password is
        # either finished (and ended below) or refused. See lock_user.
        checked_hash = user.hashed_password
        user = auth_manager.lock_user(db, user_id)
        if user is None or not hmac.compare_digest(user.hashed_password, checked_hash):
            raise ValidationError("Current password is incorrect")

        # Revoke first: every outstanding token (this request's included) must
        # stop working with the old password. If that cannot be recorded the
        # password is left unchanged rather than changed with live sessions.
        if not redis_client.invalidate_tokens_before_now(user.id):
            raise ServiceUnavailableError(REVOCATION_UNAVAILABLE_MESSAGE)

        # The sessions end in the same transaction as the password, so no
        # refresh token issued under the old password outlives it.
        username = user.username
        user.hashed_password = new_hashed_password
        user.updated_at = datetime.utcnow()
        auth_manager.revoke_user_sessions(db, user.id, "password_change")
        db.commit()

        log_audit_event(db, user_id, "password_change",
                         f"Password changed for '{username}'",
                         entity_type="user", entity_id=user_id,
                         ip_address=client_ip, user_agent=user_agent)

        return {"message": "Password changed successfully. Please log in again on all devices."}

    except APIError:
        raise
    except Exception:
        db.rollback()
        logger.exception("Password change failed for user %s", user_id)
        raise DatabaseError("Failed to change password")

def _mask_email(email: str) -> str:
    """`j***@example.com`: enough to recognise, not enough to learn the address."""
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}" if domain else f"{email[:1]}***"

def _email_taken(db: Session, email: str, except_user_id: int) -> bool:
    if is_demo_email(email):
        return True
    return db.query(User.id).filter(
        func.lower(User.email) == email, User.id != except_user_id
    ).first() is not None

def _apply_email_change(db: Session, user: User, new_email: str, proven: bool) -> None:
    """Move the account to `new_email` and commit. ValidationError if it is taken.

    `proven` says whether a code sent to the new address was presented. A
    Google link, if any, is dropped: it vouched for the old address.
    """
    if _email_taken(db, new_email, user.id):
        db.rollback()
        raise ValidationError(EMAIL_UNAVAILABLE_MESSAGE)
    user.email = new_email
    user.oauth_provider = None
    user.oauth_id = None
    user.updated_at = datetime.utcnow()
    if proven:
        user.is_verified = True
        auth_manager.clear_email_unproven(db, user.id)
    else:
        auth_manager.mark_email_unproven(db, user.id, "email_change")
    try:
        with keep_loaded_on_commit(db):
            db.commit()
    except IntegrityError:
        # Another account took the address between the check and the commit.
        db.rollback()
        raise ValidationError(EMAIL_UNAVAILABLE_MESSAGE)

@router.post("/auth/change-email")
def request_email_change(
    change: EmailChangeRequest,
    request: Request,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Start changing the account's email address. Needs the current password.

    Where this server verifies addresses, a confirmation code is sent to the
    NEW address and nothing changes until POST /auth/confirm-email-change.
    Where it does not (no SMTP), the address is changed straight away.
    """
    client_ip = get_client_ip(request)
    user_agent = request_user_agent(request)
    user_id = current_user.id
    try:
        user = persistent_user(db, current_user)
        if is_guest_user(current_user) or is_demo_email(user.email):
            raise AuthorizationError(GUEST_READONLY_MESSAGE)

        check_current_password(
            db, user, change.current_password, "email_change", "Email change", client_ip, user_agent
        )

        new_email = change.new_email
        old_email = user.email
        if new_email == (old_email or "").lower():
            raise ValidationError("That is already your email address")

        verification_required = email_verification_required()
        if verification_required and not email_service.can_deliver:
            raise ServiceUnavailableError(EMAIL_DELIVERY_UNAVAILABLE_MESSAGE)

        enforce_rate_limit(
            "change_email", user.id, EMAIL_CHANGE_REQUESTS_PER_USER, EMAIL_CHANGE_REQUEST_WINDOW_SECONDS,
            "Too many email change requests. Please try again later.",
        )

        username = user.username
        taken = _email_taken(db, new_email, user.id)

        if not verification_required:
            # No code can be asked for, so the password check above is the whole
            # confirmation. An administrator address is never taken on trust.
            if taken or not may_waive_verification(new_email):
                log_audit_event(db, user_id, "email_change", "Email change refused: address unavailable",
                                 entity_type="user", entity_id=user_id, ip_address=client_ip,
                                 user_agent=user_agent, success=False, error_message="email_unavailable")
                raise ValidationError(EMAIL_UNAVAILABLE_MESSAGE)

            _apply_email_change(db, user, new_email, proven=False)
            email_service.cancel_email_change(user_id)
            logger.warning(
                "User %s changed their email address WITHOUT verification of the new one: "
                "this server does not require it.", user_id
            )
            log_audit_event(db, user_id, "email_change",
                             f"Email address changed for '{username}' without verification "
                             f"(from {_mask_email(old_email)} to {_mask_email(new_email)})",
                             entity_type="user", entity_id=user_id, ip_address=client_ip, user_agent=user_agent)
            if email_service.configured:
                run_in_background(email_service.send_email_changed_notice, old_email, _mask_email(new_email))
            return {
                "message": "Email address updated",
                "email": new_email,
                "changed": True,
                "verification_required": False,
            }

        # One code per minute per account, like verification codes.
        if not redis_client.acquire_cooldown(f"email_change:{user_id}", OTP_RESEND_COOLDOWN_SECONDS):
            raise RateLimitError(
                "A confirmation code was sent moments ago. Please wait before requesting another.",
                retry_after=redis_client.cooldown_remaining(f"email_change:{user_id}") or OTP_RESEND_COOLDOWN_SECONDS,
            )

        # Whether the address already belongs to an account is not something
        # this answer gives away: the response is the same, and only an address
        # that can be used is sent a code.
        flooded = bool(redis_client.hit_rate_limit(
            f"change_email:to:{new_email}", EMAIL_CHANGE_CODES_PER_ADDRESS, EMAIL_CHANGE_REQUEST_WINDOW_SECONDS
        ))
        if taken or flooded:
            email_service.cancel_email_change(user_id)
        else:
            run_in_background(email_service.issue_email_change_code, user_id, new_email)

        log_audit_event(db, user_id, "email_change_requested",
                         f"Email change requested for '{username}' (to {_mask_email(new_email)})",
                         entity_type="user", entity_id=user_id, ip_address=client_ip, user_agent=user_agent,
                         success=not (taken or flooded),
                         error_message="email_unavailable" if taken else "too_many_codes" if flooded else None)

        return {
            "message": "If that address can be used, a confirmation code has been sent to it. "
                       "Enter the code to finish the change.",
            "changed": False,
            "verification_required": True,
            "expires_in": OTP_LIFETIME_SECONDS,
        }

    except APIError:
        raise
    except Exception:
        db.rollback()
        logger.exception("Email change request failed for user %s", user_id)
        raise DatabaseError("Failed to change email address")

@router.post("/auth/confirm-email-change")
def confirm_email_change(
    confirmation: EmailChangeConfirmation,
    request: Request,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """
    Finish an email change with the code that was sent to the new address.
    """
    client_ip = get_client_ip(request)
    user_agent = request_user_agent(request)
    user_id = current_user.id
    try:
        enforce_rate_limit(
            "confirm_email_change", user_id, EMAIL_CHANGE_CONFIRM_ATTEMPTS, EMAIL_CHANGE_CONFIRM_WINDOW_SECONDS,
            "Too many confirmation attempts. Please try again later.",
        )

        new_email = email_service.redeem_email_change_code(user_id, confirmation.code)
        if not new_email:
            log_audit_event(db, user_id, "email_change", "Email change confirmation failed: invalid code",
                             entity_type="user", entity_id=user_id, ip_address=client_ip,
                             user_agent=user_agent, success=False, error_message="invalid_code")
            raise ValidationError(INVALID_EMAIL_CHANGE_CODE_MESSAGE)

        user = persistent_user(db, current_user)
        old_email = user.email
        username = user.username
        try:
            _apply_email_change(db, user, new_email, proven=True)
        except ValidationError:
            log_audit_event(db, user_id, "email_change", "Email change refused: address unavailable",
                             entity_type="user", entity_id=user_id, ip_address=client_ip,
                             user_agent=user_agent, success=False, error_message="email_unavailable")
            raise

        log_audit_event(db, user_id, "email_change",
                         f"Email address changed for '{username}' "
                         f"(from {_mask_email(old_email)} to {_mask_email(new_email)})",
                         entity_type="user", entity_id=user_id, ip_address=client_ip, user_agent=user_agent)

        # The address being left hears about it; whoever reads that mailbox
        # may be the only one who can tell that the change was not theirs.
        if email_service.can_deliver:
            run_in_background(email_service.send_email_changed_notice, old_email, _mask_email(new_email))

        return {
            "message": "Email address updated",
            "email": new_email,
            "changed": True,
            "is_verified": True,
        }

    except APIError:
        raise
    except Exception:
        db.rollback()
        logger.exception("Email change confirmation failed for user %s", user_id)
        raise DatabaseError("Failed to change email address")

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
