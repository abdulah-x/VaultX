"""
Google OAuth Authentication Endpoints
"""
from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from typing import Dict, Any, Optional
from datetime import datetime
import logging
import re

from google.auth import exceptions as google_exceptions
from google.oauth2 import id_token
from google.auth.transport import requests as google_requests
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.auth import refresh_expires_in, sign_in
from core.dependencies import ACCOUNT_DISABLED_MESSAGE, get_db
from database.models import User
from core.auth import auth_manager
from core.config import settings
from core.audit import log_audit_event
from core.errors import (
    APIError,
    AuthenticationError,
    AuthorizationError,
    DatabaseError,
    ServiceUnavailableError,
)
from core.redis_client import redis_client
from core.validators import (
    MAX_EMAIL_LENGTH,
    MAX_NAME_LENGTH,
    get_client_ip,
    strip_control_chars,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["Google OAuth"])

INVALID_GOOGLE_TOKEN_MESSAGE = "Google sign-in failed. Please try again."

_USERNAME_STRIP_RE = re.compile(r'[^A-Za-z0-9._]')


# Pydantic models
class GoogleLoginRequest(BaseModel):
    token: str = Field(min_length=1, max_length=8192)
    context: str = Field(default="signup", max_length=20)  # "signup" or "login"

class GoogleAuthResponse(BaseModel):
    success: bool
    message: str
    data: Optional[Dict[str, Any]] = None


def _google_client_id() -> Optional[str]:
    return (settings.google_client_id or "").strip() or None


def _verify_google_token(token: str, client_id: str) -> Dict[str, Any]:
    """Blocking: fetches Google's signing certificates over HTTPS."""
    return id_token.verify_oauth2_token(
        token,
        google_requests.Request(),
        client_id,
        clock_skew_in_seconds=60
    )


def _clean_name(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    return strip_control_chars(value).strip()[:MAX_NAME_LENGTH] or None


def _available_username(db: Session, email: str) -> str:
    """A username derived from the email's local part that no account holds, in any case."""
    base = _USERNAME_STRIP_RE.sub("", email.split("@")[0])[:40]
    if len(base) < 3 or not any(ch.isalnum() for ch in base):
        base = "user"
    username = base
    counter = 1
    while db.query(User).filter(func.lower(User.username) == username.lower()).first():
        username = f"{base}{counter}"
        counter += 1
    return username


def _user_payload(user: User) -> Dict[str, Any]:
    return {
        "id": user.id,
        "email": user.email,
        "username": user.username,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "is_verified": bool(user.is_verified),
        "created_at": user.created_at.isoformat() if user.created_at else None
    }


@router.post("/google/login", response_model=GoogleAuthResponse)
def google_login(
    request: GoogleLoginRequest,
    http_request: Request,
    response: Response,
    db: Session = Depends(get_db)
):
    """
    Login or Signup with Google
    Accepts an ID token from the frontend
    """
    # google-auth skips the audience check entirely when the audience is None,
    # which would accept an ID token issued to any other Google OAuth client.
    client_id = _google_client_id()
    if not client_id:
        raise ServiceUnavailableError("Google sign-in is not configured")

    client_ip = get_client_ip(http_request)
    user_agent = http_request.headers.get("user-agent", "unknown")

    try:
        try:
            id_info = _verify_google_token(request.token, client_id)
        except google_exceptions.TransportError as e:
            logger.error("Could not reach Google to verify an ID token: %s", type(e).__name__)
            raise ServiceUnavailableError("Google sign-in is temporarily unavailable")
        except (ValueError, google_exceptions.GoogleAuthError) as e:
            # The library message names what was wrong with the token and can
            # echo the token itself; neither goes back to the caller.
            logger.warning("Google ID token rejected: %s", type(e).__name__)
            raise AuthenticationError(INVALID_GOOGLE_TOKEN_MESSAGE)

        email = id_info.get("email")
        google_id = id_info.get("sub")

        if (
            not isinstance(email, str)
            or not google_id
            or id_info.get("email_verified") is not True
            or len(email) > MAX_EMAIL_LENGTH
        ):
            raise AuthenticationError(INVALID_GOOGLE_TOKEN_MESSAGE)

        email = email.strip().lower()
        google_id = str(google_id)

        if email == settings.demo_user_email.strip().lower():
            raise AuthenticationError(INVALID_GOOGLE_TOKEN_MESSAGE)

        existing_user = db.query(User).filter(
            func.lower(User.email) == email
        ).order_by((User.email == email).desc(), User.id).first()

        if existing_user:
            # Held until the hand-over below is committed (see lock_user).
            existing_user = auth_manager.lock_user(db, existing_user.id)
            if existing_user is None or (existing_user.email or "").lower() != email:
                # Deleted, or moved to another address, a moment ago.
                raise ServiceUnavailableError("Google sign-in is temporarily unavailable", retry_after=1)
            if not existing_user.is_active:
                raise AuthorizationError(ACCOUNT_DISABLED_MESSAGE)

            # Google's id for a person never changes; an address can be given to
            # someone else (a company mailbox). The same address with another id
            # is another person.
            if existing_user.oauth_id and existing_user.oauth_id != google_id:
                user_id = existing_user.id
                log_audit_event(db, user_id, "login", "Google sign-in refused: a different Google account",
                                 entity_type="user", entity_id=user_id, ip_address=client_ip,
                                 user_agent=user_agent, success=False, error_message="google_account_mismatch")
                raise AuthenticationError(
                    "This VaultX account is linked to a different Google account. Sign in with your password, "
                    "or reset it."
                )

            # "Unverified" includes an account that was activated without a
            # verification code because this server could not send one: its
            # is_verified flag is set, but the address was taken on trust.
            claimed = not existing_user.is_verified or auth_manager.email_is_unproven(db, existing_user.id)
            if claimed:
                # Nobody has ever proven they own this address to us, so whoever
                # registered the account may not be the person Google has just
                # vouched for. Their password and sessions must not survive the
                # hand-over, or they would keep access to the real owner's account.
                if not redis_client.invalidate_tokens_before_now(existing_user.id):
                    raise ServiceUnavailableError("Google sign-in is temporarily unavailable")
                existing_user.hashed_password = auth_manager.unusable_password_hash()
                existing_user.is_verified = True
                auth_manager.revoke_user_sessions(db, existing_user.id, "claimed_via_google")
                # Google has now vouched for the address.
                auth_manager.clear_email_unproven(db, existing_user.id)

            if not existing_user.oauth_id:
                existing_user.oauth_id = google_id
                existing_user.oauth_provider = "google"

            # Committed before the sign-in below, which is written never to
            # fail: a hand-over that could not be saved must stop here, not
            # let Google's user into an account whose old password still works.
            db.commit()
            db.refresh(existing_user)

            access_token, refresh_token, session = sign_in(db, existing_user, user_agent, client_ip)

            if claimed:
                log_audit_event(db, existing_user.id, "password_invalidated",
                                 "Unverified account claimed via Google sign-in; password and sessions revoked",
                                 entity_type="user", entity_id=existing_user.id,
                                 ip_address=client_ip, user_agent=user_agent)
            log_audit_event(db, existing_user.id, "login", f"User '{existing_user.username}' logged in via Google",
                             entity_type="user", entity_id=existing_user.id,
                             ip_address=client_ip, user_agent=user_agent)

            message = "Login successful"
            user = existing_user
        else:
            new_user = User(
                email=email,
                username=_available_username(db, email),
                first_name=_clean_name(id_info.get("given_name")),
                last_name=_clean_name(id_info.get("family_name")),
                hashed_password=auth_manager.unusable_password_hash(),
                is_active=True,
                is_verified=True,
                oauth_provider="google",
                oauth_id=google_id,
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow()
            )

            db.add(new_user)
            try:
                db.commit()
            except IntegrityError:
                # Lost a race for the username or the address (two sign-ins
                # for the same new Google account at once). Trying again finds
                # the account the other request created.
                db.rollback()
                raise ServiceUnavailableError("Google sign-in is temporarily unavailable", retry_after=1)
            db.refresh(new_user)

            access_token, refresh_token, session = sign_in(db, new_user, user_agent, client_ip)

            log_audit_event(db, new_user.id, "register", f"User '{new_user.username}' registered via Google",
                             entity_type="user", entity_id=new_user.id,
                             ip_address=client_ip, user_agent=user_agent)

            message = "Account created successfully"
            user = new_user

        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return GoogleAuthResponse(
            success=True,
            message=message,
            data={
                "access_token": access_token,
                "token_type": "bearer",
                "expires_in": auth_manager.access_token_expire_minutes * 60,
                # See TokenResponse in api/auth.py: exchange at POST /api/auth/refresh.
                "refresh_token": refresh_token,
                "refresh_expires_in": refresh_expires_in(session),
                "session_id": session.id if session is not None else None,
                "user": _user_payload(user)
            }
        )

    except APIError:
        raise
    except Exception:
        db.rollback()
        logger.exception("Google login failed (ip=%s)", client_ip)
        raise DatabaseError("Internal authentication error")
