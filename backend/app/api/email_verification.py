#!/usr/bin/env python3
"""
Email Verification API endpoints
Send and verify OTP codes for email verification
"""

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func
from sqlalchemy.orm import Session
from pydantic import BaseModel, EmailStr, Field, field_validator
from datetime import datetime
from typing import Optional
import logging

from core.auth import auth_manager
from core.config import settings
from core.dependencies import get_db, get_current_user, get_optional_current_user
from core.errors import APIError, RateLimitError, ServiceUnavailableError, ValidationError
from core.redis_client import redis_client
from database.models import User
from services.email_service import (
    OTP_RESEND_COOLDOWN_SECONDS,
    email_service,
    email_verification_required,
    run_in_background,
)
from core.audit import log_audit_event
from core.validators import get_client_ip, network_of, normalize_email

logger = logging.getLogger(__name__)

router = APIRouter()

# Each send is a real email, so sends are limited: per client IP for the
# unauthenticated endpoint (mirrors guest-session throttling) and per user id
# for resend (already authenticated, so an IP limit would only let a NAT-shared
# attacker lock out an unrelated account).
VERIFICATION_SEND_WINDOW_SECONDS = 3600
VERIFICATION_SEND_MAX_PER_WINDOW = 5

# Code guesses per client IP, whoever's code they are aimed at. What a wrong
# guess costs the code itself depends on where it comes from: see
# core/one_time_codes.py.
VERIFICATION_ATTEMPT_WINDOW_SECONDS = 900
VERIFICATION_ATTEMPTS_PER_IP = 10

# Code guesses per account and day, from wherever and over however many codes:
# whoever registered somebody else's address must not get to guess for long.
VERIFICATION_ATTEMPTS_PER_ACCOUNT = 30
VERIFICATION_ACCOUNT_WINDOW_SECONDS = 86_400

# One wording for every failed verification — wrong code, expired code, no
# code, unknown address, address already verified — so the response reveals
# neither whether the address has an account nor what state it is in.
INVALID_CODE_MESSAGE = (
    "Invalid or expired verification code. If the code is right, sign in on this device and enter it again."
)

# What the two "send me a code" routes say when no code can be sent. Both
# depend only on how the server is configured, never on the address asked
# about, so they give away nothing about any account.
VERIFICATION_NOT_REQUIRED_MESSAGE = (
    "Email verification is not required on this server. If you have an account, "
    "it is ready to use: sign in to continue."
)
EMAIL_DELIVERY_UNAVAILABLE_MESSAGE = (
    "Email delivery is not configured on this server, so a verification code "
    "cannot be sent. Please contact the administrator."
)


# Pydantic models
class SendVerificationRequest(BaseModel):
    email: EmailStr

    _email = field_validator('email')(normalize_email)


class VerifyEmailRequest(BaseModel):
    email: EmailStr
    otp: str = Field(min_length=1, max_length=12)

    _email = field_validator('email')(normalize_email)

    @field_validator('otp')
    @classmethod
    def _otp(cls, v):
        return v.strip()


def _find_user_by_email(db: Session, email: str):
    return db.query(User).filter(func.lower(User.email) == email).order_by(User.id).first()


@router.post("/auth/send-verification")
def send_verification_email(
    request: SendVerificationRequest,
    http_request: Request,
    db: Session = Depends(get_db)
):
    """
    Send verification OTP to user's email
    """
    # Generic response regardless of whether the email exists, is already
    # verified, was sent a code moments ago, or the send fails - mirrors
    # forgot_password's anti-enumeration pattern.
    generic_response = {
        "message": "If an account with this email exists and isn't verified yet, a verification code has been sent."
    }

    client_ip = get_client_ip(http_request)

    # Keyed on the caller, not the address, so the 429 says nothing about any account.
    retry_after = redis_client.hit_rate_limit(
        f"send_verification:{network_of(client_ip)}",
        VERIFICATION_SEND_MAX_PER_WINDOW, VERIFICATION_SEND_WINDOW_SECONDS,
    )
    if retry_after:
        raise RateLimitError(
            "Too many verification emails requested. Please try again later.",
            retry_after=retry_after,
        )

    # "A code has been sent" must not be said where none can be. Both answers
    # below are the same for every address, decided before any lookup.
    if not email_verification_required():
        return {
            "message": VERIFICATION_NOT_REQUIRED_MESSAGE,
            "verification_required": False,
            "email_sent": False,
        }
    if not email_service.can_deliver:
        raise ServiceUnavailableError(EMAIL_DELIVERY_UNAVAILABLE_MESSAGE)

    try:
        user = _find_user_by_email(db, request.email)

        if user and not user.is_verified:
            # After the response: the SMTP round trip would otherwise make an
            # unverified account answer measurably slower than anything else.
            # issue_verification_code enforces the per-address cooldown, and a
            # stranger asking from elsewhere gets the live code re-sent rather
            # than replaced, so they cannot take over the code the owner holds.
            run_in_background(email_service.issue_verification_code, user.email.lower(), client_ip, False)

    except Exception:
        logger.exception("send-verification failed")

    return generic_response


@router.post("/auth/verify-email")
def verify_email(
    request: VerifyEmailRequest,
    http_request: Request,
    caller: Optional[User] = Depends(get_optional_current_user),
    db: Session = Depends(get_db)
):
    """
    Verify email with OTP code

    The code shows that the caller reads the mailbox, not that the account is
    theirs: anyone can register somebody else's address, and its owner, on
    entering the code that arrives, would activate an account whose password a
    stranger knows. So the caller must also be signed in to the account, or
    be on a network it was used from (the sign-up a moment ago).
    """
    client_ip = get_client_ip(http_request)

    retry_after = redis_client.hit_rate_limit(
        f"verify_email:{network_of(client_ip)}", VERIFICATION_ATTEMPTS_PER_IP, VERIFICATION_ATTEMPT_WINDOW_SECONDS
    )
    if retry_after:
        raise RateLimitError(
            "Too many verification attempts. Please try again later.",
            retry_after=retry_after,
        )

    try:
        user = _find_user_by_email(db, request.email)

        is_valid = False
        if user and not user.is_verified and (
            (caller is not None and caller.id == user.id)
            or auth_manager.has_signed_in_from(db, user.id, client_ip)
        ) and not redis_client.hit_rate_limit(
            f"verify_email:account:{user.id}", VERIFICATION_ATTEMPTS_PER_ACCOUNT, VERIFICATION_ACCOUNT_WINDOW_SECONDS
        ):
            is_valid, _ = email_service.verify_otp(user.email.lower(), request.otp, client_ip)

        if not is_valid:
            raise ValidationError(INVALID_CODE_MESSAGE)

        # Mark user as verified
        user.is_verified = True
        user.updated_at = datetime.utcnow()
        auth_manager.clear_email_unproven(db, user.id)
        db.commit()

        log_audit_event(db, user.id, "email_verified", f"Email verified for '{user.username}'",
                         entity_type="user", entity_id=user.id,
                         ip_address=client_ip,
                         user_agent=http_request.headers.get("user-agent", "unknown"))

        return {
            "message": "Email verified successfully",
            "verified": True
        }

    except APIError:
        raise
    except Exception:
        db.rollback()
        logger.exception("verify-email failed (ip=%s)", client_ip)
        raise ValidationError(INVALID_CODE_MESSAGE)


@router.post("/auth/resend-verification")
def resend_verification(
    http_request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Resend verification OTP to current user's email
    """
    if current_user.is_verified:
        return {
            "message": "Email is already verified",
            "already_verified": True
        }

    client_ip = get_client_ip(http_request)
    email = current_user.email.lower()

    if not email_verification_required():
        # Nothing to verify against: activate the account the way sign-up
        # would have (never an administrator address, see api/auth.py).
        if email in settings.admin_email_list:
            raise ServiceUnavailableError(EMAIL_DELIVERY_UNAVAILABLE_MESSAGE)
        user_id = current_user.id
        try:
            user = db.get(User, user_id)
            if user is not None and not user.is_verified:
                user.is_verified = True
                user.updated_at = datetime.utcnow()
                auth_manager.mark_email_unproven(db, user.id, "login")
                db.commit()
                logger.warning(
                    "User %s activated WITHOUT email verification (resend): this server "
                    "does not require it.", user_id
                )
                log_audit_event(db, user_id, "email_verification_waived",
                                 "Account activated without email verification (not required on this server)",
                                 entity_type="user", entity_id=user_id, ip_address=client_ip,
                                 user_agent=http_request.headers.get("user-agent", "unknown"))
        except Exception:
            db.rollback()
            logger.exception("Could not activate user %s without verification", user_id)
            raise ServiceUnavailableError("The account could not be activated. Please try again in a minute.")
        return {
            "message": "Email verification is not required on this server. Your account is ready to use.",
            "already_verified": True,
            "verification_required": False,
        }

    if not email_service.can_deliver:
        # The caller is the signed-in owner of the address, so this discloses
        # nothing; it is said before the cooldown and the hourly budget are spent.
        raise ServiceUnavailableError(EMAIL_DELIVERY_UNAVAILABLE_MESSAGE)

    cooldown = email_service.verification_cooldown_remaining(email)
    if cooldown:
        raise RateLimitError(
            "A verification code was sent moments ago. Please wait before requesting another.",
            retry_after=cooldown,
        )

    retry_after = redis_client.hit_rate_limit(
        f"resend_verification:{current_user.id}",
        VERIFICATION_SEND_MAX_PER_WINDOW, VERIFICATION_SEND_WINDOW_SECONDS,
    )
    if retry_after:
        raise RateLimitError(
            "Too many verification emails requested. Please try again later.",
            retry_after=retry_after,
        )

    user_id = current_user.id
    response_email = current_user.email
    # The SMTP round trip below can take seconds; the pooled connection the
    # auth lookup used is not held for it.
    db.close()

    try:
        email_sent = email_service.issue_verification_code(email, client_ip, True)
    except Exception:
        logger.exception("resend-verification failed for user %s", user_id)
        email_sent = False

    if not email_sent:
        remaining = email_service.verification_cooldown_remaining(email) or OTP_RESEND_COOLDOWN_SECONDS
        # The caller is the signed-in owner of the address, so saying the send
        # failed discloses nothing; 503 because the request itself was fine.
        raise ServiceUnavailableError(
            "The verification email could not be sent. Please try again in a minute.",
            details={"retry_after": remaining},
        )

    return {
        "message": "Verification code sent to your email",
        "email": response_email
    }
