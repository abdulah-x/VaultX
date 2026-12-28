#!/usr/bin/env python3
"""
Password Reset API endpoints
Forgot password and reset password functionality
"""

from fastapi import APIRouter, Depends, Request as FastAPIRequest
from sqlalchemy import func
from sqlalchemy.orm import Session
from pydantic import BaseModel, EmailStr, Field, field_validator
from datetime import datetime, timedelta
import hmac
import logging
import math
import time

from core.dependencies import get_db
from core.auth import auth_manager
from core.config import settings
from core.errors import (
    APIError,
    AuthenticationError,
    DatabaseError,
    RateLimitError,
    ServiceUnavailableError,
)
from core.redis_client import redis_client
from database.connection import SessionLocal
from database.models import User
from services.email_service import email_service, run_in_background
from core.audit import log_audit_event
from core.validators import get_client_ip, network_of, normalize_email, validate_password_strength

logger = logging.getLogger(__name__)

router = APIRouter()

RESET_TOKEN_TYPE = "password_reset"
RESET_TOKEN_HOURS = 1

# Reset emails per window. Per target address so one inbox cannot be flooded,
# per client IP so one caller cannot sweep many addresses.
RESET_REQUEST_WINDOW_SECONDS = 3600
RESET_REQUESTS_PER_EMAIL = 3
RESET_REQUESTS_PER_IP = 10

# Attempts to redeem a token, per client IP.
RESET_ATTEMPT_WINDOW_SECONDS = 900
RESET_ATTEMPTS_PER_IP = 20

# One wording for every way a reset token can be unusable (bad signature,
# expired, already used, superseded, unknown or disabled account), so the
# response says nothing about which it was.
INVALID_RESET_MESSAGE = "This password reset link is invalid or has expired. Please request a new one."

# Said for every address alike when the server has no way to send email, so it
# reveals how the server is set up and nothing about any account.
RESET_EMAIL_UNAVAILABLE_MESSAGE = (
    "Password reset by email is not available on this server because email "
    "delivery is not configured. Please contact the administrator."
)


# Pydantic models
class ForgotPasswordRequest(BaseModel):
    email: EmailStr

    _email = field_validator('email')(normalize_email)


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=1, max_length=4096)
    new_password: str

    _new_password = field_validator('new_password')(validate_password_strength)


def _send_reset_email(user_id: int, ip_address: str, user_agent: str) -> None:
    """Mint a reset token, email it and write the audit row.

    Runs detached from the request with its own DB session: everything that only
    happens for an existing account lives here, so the request itself takes the
    same time whether or not the address is registered.
    """
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.id == user_id).first()
        if not user or not user.is_active:
            return

        reset_token = auth_manager.create_access_token(
            data={
                "sub": str(user.id),
                "type": RESET_TOKEN_TYPE,
                "pwd": auth_manager.password_fingerprint(user.hashed_password, user.email),
            },
            expires_delta=timedelta(hours=RESET_TOKEN_HOURS)
        )

        email_sent = email_service.send_password_reset_email(
            recipient_email=user.email,
            reset_token=reset_token,
            reset_url=f"{settings.frontend_url}/reset-password"
        )

        log_audit_event(db, user.id, "password_reset_requested",
                         f"Password reset requested for '{user.username}'",
                         entity_type="user", entity_id=user.id,
                         ip_address=ip_address, user_agent=user_agent,
                         success=email_sent, error_message=None if email_sent else "email_send_failed")
    except Exception:
        logger.exception("Password reset email task failed for user %s", user_id)
    finally:
        db.close()


@router.post("/auth/forgot-password")
def forgot_password(
    request: ForgotPasswordRequest,
    http_request: FastAPIRequest,
    db: Session = Depends(get_db)
):
    """
    Request a password reset email
    """
    # The same body for every outcome — unknown address, demo account, disabled
    # account, rate limited, send failure — so this endpoint cannot be used to
    # tell which emails are registered.
    generic_response = {
        "message": "If an account with this email exists, a password reset link has been sent.",
        "email": request.email
    }

    ip_address = get_client_ip(http_request)
    user_agent = http_request.headers.get("user-agent", "unknown")

    # Promising a link that cannot be sent leaves the user waiting for nothing.
    # Decided from configuration alone, before the address is looked at.
    if not email_service.can_deliver:
        raise ServiceUnavailableError(RESET_EMAIL_UNAVAILABLE_MESSAGE)

    try:
        # Both counters are touched on every call, whatever the address, so the
        # work done here does not depend on whether the account exists.
        ip_limited = redis_client.hit_rate_limit(
            f"forgot_password:ip:{network_of(ip_address)}", RESET_REQUESTS_PER_IP, RESET_REQUEST_WINDOW_SECONDS
        )
        email_limited = redis_client.hit_rate_limit(
            f"forgot_password:email:{request.email}", RESET_REQUESTS_PER_EMAIL, RESET_REQUEST_WINDOW_SECONDS
        )

        user = db.query(User).filter(
            func.lower(User.email) == request.email
        ).order_by(User.id).first()

        # The demo account is excluded on purpose: it has only a random,
        # discarded password, and resetting it would let anyone log in as it
        # via the normal /auth/login flow.
        eligible = (
            user is not None
            and user.is_active
            and user.email.lower() != settings.demo_user_email.strip().lower()
        )

        if eligible and not ip_limited and not email_limited:
            run_in_background(_send_reset_email, user.id, ip_address, user_agent)

    except Exception:
        logger.exception("Password reset request failed (ip=%s)", ip_address)

    return generic_response


@router.post("/auth/reset-password")
def reset_password(
    request: ResetPasswordRequest,
    http_request: FastAPIRequest,
    db: Session = Depends(get_db)
):
    """
    Reset password using the token from email
    """
    ip_address = get_client_ip(http_request)
    user_agent = http_request.headers.get("user-agent", "unknown")
    try:
        retry_after = redis_client.hit_rate_limit(
            f"reset_password:ip:{network_of(ip_address)}", RESET_ATTEMPTS_PER_IP, RESET_ATTEMPT_WINDOW_SECONDS
        )
        if retry_after:
            raise RateLimitError(
                "Too many password reset attempts. Please try again later.",
                retry_after=retry_after,
            )

        try:
            payload = auth_manager.verify_token(request.token)
        except AuthenticationError:
            raise AuthenticationError(INVALID_RESET_MESSAGE)

        if payload.get("type") != RESET_TOKEN_TYPE:
            raise AuthenticationError(INVALID_RESET_MESSAGE)

        # Fails closed: a token that cannot be shown to be unused is refused.
        if redis_client.is_token_blacklisted(request.token):
            raise AuthenticationError(INVALID_RESET_MESSAGE)

        try:
            user_id = int(payload.get("sub"))
        except (TypeError, ValueError):
            raise AuthenticationError(INVALID_RESET_MESSAGE)

        user = db.query(User).filter(User.id == user_id).first()
        if (
            not user
            or not user.is_active
            or user.email.lower() == settings.demo_user_email.strip().lower()
        ):
            raise AuthenticationError(INVALID_RESET_MESSAGE)

        # The token is bound to the password it was issued for and the address
        # it was sent to. Using it, or changing the password any other way,
        # changes the stored hash, which retires this token and every other
        # reset link still outstanding; so does moving the account to another
        # address, for links mailed to the old one.
        fingerprint = payload.get("pwd")
        if not isinstance(fingerprint, str) or not hmac.compare_digest(
            fingerprint, auth_manager.password_fingerprint(user.hashed_password, user.email)
        ):
            raise AuthenticationError(INVALID_RESET_MESSAGE)

        new_hashed_password = auth_manager.get_password_hash(request.new_password)

        # Locked from here to the commit, and looked at again: the password or
        # the address may have changed while the new one was being hashed.
        user = auth_manager.lock_user(db, user_id)
        if user is None or not user.is_active or not hmac.compare_digest(
            fingerprint, auth_manager.password_fingerprint(user.hashed_password, user.email)
        ):
            raise AuthenticationError(INVALID_RESET_MESSAGE)

        # Revoke every outstanding access token before the password changes;
        # if that cannot be recorded, nothing is changed.
        if not redis_client.invalidate_tokens_before_now(user.id):
            raise ServiceUnavailableError(
                "Password reset is temporarily unavailable. Please try again shortly."
            )

        # Every session ends in the same transaction as the password, so no
        # refresh token issued under the old password outlives it.
        username = user.username
        user.hashed_password = new_hashed_password
        user.updated_at = datetime.utcnow()
        auth_manager.revoke_user_sessions(db, user_id, "password_reset")
        db.commit()

        # Belt and braces next to the fingerprint check above.
        redis_client.blacklist_token(
            request.token, max(1, math.ceil(payload["exp"] - time.time()))
        )

        log_audit_event(db, user_id, "password_reset_completed",
                         f"Password reset completed for '{username}'",
                         entity_type="user", entity_id=user_id,
                         ip_address=ip_address, user_agent=user_agent)

        return {
            "message": "Password has been reset successfully. Please log in with your new password."
        }

    except APIError:
        raise
    except Exception:
        db.rollback()
        logger.exception("Password reset failed (ip=%s)", ip_address)
        raise DatabaseError("Failed to reset password")
