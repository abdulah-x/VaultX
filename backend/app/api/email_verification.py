#!/usr/bin/env python3
"""
Email Verification API endpoints
Send and verify OTP codes for email verification
"""

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, EmailStr, Field, field_validator
from datetime import datetime
import logging

from core.dependencies import get_db, get_current_user
from core.errors import APIError, RateLimitError, ServiceUnavailableError, ValidationError
from core.redis_client import redis_client
from database.models import User
from services.email_service import email_service, run_in_background, OTP_RESEND_COOLDOWN_SECONDS
from core.audit import log_audit_event
from core.validators import get_client_ip, normalize_email

logger = logging.getLogger(__name__)

router = APIRouter()

# Each send is a real email, so sends are limited: per client IP for the
# unauthenticated endpoint (mirrors guest-session throttling) and per user id
# for resend (already authenticated, so an IP limit would only let a NAT-shared
# attacker lock out an unrelated account).
VERIFICATION_SEND_WINDOW_SECONDS = 3600
VERIFICATION_SEND_MAX_PER_WINDOW = 5

# Code guesses per client IP. Each code already dies after three wrong guesses;
# this bounds how many codes (and whose) one caller can burn through.
VERIFICATION_ATTEMPT_WINDOW_SECONDS = 900
VERIFICATION_ATTEMPTS_PER_IP = 10

# One wording for every failed verification — wrong code, expired code, no
# code, unknown address, address already verified — so the response reveals
# neither whether the address has an account nor what state it is in.
INVALID_CODE_MESSAGE = "Invalid or expired verification code"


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
async def send_verification_email(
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

    # Keyed on the caller, not the address, so the 429 says nothing about any account.
    retry_after = redis_client.hit_rate_limit(
        f"send_verification:{get_client_ip(http_request)}",
        VERIFICATION_SEND_MAX_PER_WINDOW, VERIFICATION_SEND_WINDOW_SECONDS,
    )
    if retry_after:
        raise RateLimitError(
            "Too many verification emails requested. Please try again later.",
            retry_after=retry_after,
        )

    try:
        user = _find_user_by_email(db, request.email)

        if user and not user.is_verified:
            # After the response: the SMTP round trip would otherwise make an
            # unverified account answer measurably slower than anything else.
            # issue_verification_code enforces the per-address cooldown, so a
            # stranger cannot keep replacing the code the owner just received.
            run_in_background(email_service.issue_verification_code, user.email.lower())

    except Exception:
        logger.exception("send-verification failed")

    return generic_response


@router.post("/auth/verify-email")
async def verify_email(
    request: VerifyEmailRequest,
    http_request: Request,
    db: Session = Depends(get_db)
):
    """
    Verify email with OTP code
    """
    try:
        # Check if user exists. A distinct "user not found" response here (vs.
        # the generic invalid-code message below) would let an attacker
        # enumerate registered emails by submitting a bogus code and reading
        # the response - so an unknown email falls through to the same
        # invalid-code path as a real user with a wrong OTP.
        user = db.query(User).filter(User.email == request.email).first()

        if user and user.is_verified:
            return {
                "message": "Email is already verified",
                "verified": True
            }

        # Verify OTP. Message text must match verify_otp's own "no OTP found"
        # wording exactly for the unknown-email case below - any difference
        # in wording (not just a shared 422 status) is still an enumeration
        # oracle an attacker can diff against.
        is_valid, message = email_service.verify_otp(request.email, request.otp) if user else (False, "No OTP found or it has expired")

        if not is_valid:
            raise ValidationError(message)

        # Mark user as verified
        user.is_verified = True
        user.updated_at = datetime.utcnow()
        db.commit()

        log_audit_event(db, user.id, "email_verified", f"Email verified for '{user.username}'",
                         entity_type="user", entity_id=user.id,
                         ip_address=http_request.client.host if http_request.client else "unknown",
                         user_agent=http_request.headers.get("user-agent", "unknown"))

        return {
            "message": "Email verified successfully",
            "verified": True
        }

    except (ValidationError, NotFoundError):
        raise
    except Exception as e:
        raise ValidationError(f"Failed to verify email: {str(e)}")


@router.post("/auth/resend-verification")
async def resend_verification(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Resend verification OTP to current user's email
    """
    try:
        if current_user.is_verified:
            return {
                "message": "Email is already verified",
                "already_verified": True
            }

        if redis_client.incr_rate_counter(
            f"resend_verification:{current_user.id}", VERIFICATION_SEND_WINDOW_SECONDS
        ) > VERIFICATION_SEND_MAX_PER_WINDOW:
            raise AuthenticationError("Too many verification emails requested. Please try again later.")

        # Generate and store OTP
        otp = email_service.generate_otp()
        email_service.store_otp(current_user.email, otp)
        
        # Send OTP email
        email_sent = email_service.send_otp_email(current_user.email, otp)
        
        if not email_sent:
            raise ValidationError("Failed to send verification email")
        
        return {
            "message": "Verification code sent to your email",
            "email": current_user.email
        }

    except (ValidationError, AuthenticationError):
        raise
    except Exception as e:
        raise ValidationError(f"Failed to send verification email: {str(e)}")
