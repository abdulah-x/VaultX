#!/usr/bin/env python3
"""
Authentication utilities for JWT token management
"""

from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy import func
from sqlalchemy.orm import Session
import hashlib
import hmac
import logging
import secrets
import time

from core.config import settings
from core.errors import AuthenticationError
from core.validators import MAX_PASSWORD_BYTES, normalize_ip
from database.models import User, UserSession

logger = logging.getLogger(__name__)

# Password hashing context - simplified for compatibility
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# Hashed once at import so a failed lookup in authenticate_user costs the same
# bcrypt work as a real password check. The plaintext is irrelevant — nothing
# ever verifies against it successfully.
_DUMMY_PASSWORD_HASH = pwd_context.hash("vaultx-constant-time-placeholder")

# Claims every token minted here carries; verify_token refuses a token without them.
_REQUIRED_CLAIMS = {"require_exp": True, "require_iat": True, "require_sub": True}

class AuthManager:
    """Handles all authentication operations"""

    def __init__(self):
        self.secret_key = settings.secret_key
        self.algorithm = settings.algorithm
        self.access_token_expire_minutes = settings.access_token_expire_minutes

    def verify_password(self, plain_password: str, hashed_password: str) -> bool:
        """Verify a password against its hash"""
        try:
            if not isinstance(plain_password, str):
                plain_password = str(plain_password)

            # New passwords longer than bcrypt's 72 bytes are rejected at
            # validation, but hashes stored before that rule were made from the
            # truncated input, so verification has to truncate the same way.
            password_bytes = plain_password.encode('utf-8')
            if len(password_bytes) > MAX_PASSWORD_BYTES:
                plain_password = password_bytes[:MAX_PASSWORD_BYTES].decode('utf-8', errors='ignore')

            return pwd_context.verify(plain_password, hashed_password)
        except Exception:
            logger.exception("Password verification failed")
            return False

    def get_password_hash(self, password: str) -> str:
        """Hash a password. Raises ValueError for input bcrypt would truncate."""
        if not isinstance(password, str):
            password = str(password)
        if len(password.encode('utf-8')) > MAX_PASSWORD_BYTES:
            raise ValueError(f"Password must be at most {MAX_PASSWORD_BYTES} bytes long")
        return pwd_context.hash(password)

    def unusable_password_hash(self) -> str:
        """A hash of a random secret nobody knows, for accounts with no password login."""
        return pwd_context.hash(secrets.token_urlsafe(32))

    def password_fingerprint(self, hashed_password: str) -> str:
        """Short keyed digest of a stored password hash.

        Embedded in password-reset tokens so a token only works against the
        password it was issued for: any later change or reset alters the stored
        hash and with it this value, which retires every older link.
        """
        return hmac.new(
            self.secret_key.encode("utf-8"),
            (hashed_password or "").encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:32]

    def create_access_token(self, data: Dict[str, Any], expires_delta: Optional[timedelta] = None) -> str:
        """Create a signed JWT (an access token unless `data` sets another `type`)."""
        to_encode = data.copy()

        issued_us = time.time_ns() // 1000
        issued_at = datetime.fromtimestamp(issued_us // 1_000_000, tz=timezone.utc)
        expire = issued_at + (expires_delta or timedelta(minutes=self.access_token_expire_minutes))

        to_encode.setdefault("type", "access")
        # `jti` keeps two tokens with the same subject and second distinct, so
        # blacklisting one on logout cannot take the other with it.
        to_encode.setdefault("jti", secrets.token_urlsafe(16))
        # `iat_us` is the issue time in microseconds. The per-user revocation
        # epoch (core/redis_client.py) is compared against it, because the
        # whole-second `iat` cannot order a login and a password change that
        # land in the same second.
        to_encode.update({"exp": expire, "iat": issued_at, "iat_us": issued_us})
        encoded_jwt = jwt.encode(to_encode, self.secret_key, algorithm=self.algorithm)
        return encoded_jwt

    def verify_token(self, token: str) -> Dict[str, Any]:
        """Verify and decode a JWT token. Raises AuthenticationError if it is not valid."""
        try:
            payload = jwt.decode(
                token, self.secret_key, algorithms=[self.algorithm], options=_REQUIRED_CLAIMS
            )
            return payload
        except JWTError as e:
            # Log the reason, but never return it: the jose message distinguishes
            # "signature verification failed" from "expired" from "malformed",
            # which tells an attacker which part of a forged token to fix.
            logger.warning("JWT decode failed: %s", e)
            raise AuthenticationError("Invalid authentication token")

    def find_user_by_identifier(self, db: Session, identifier: str) -> Optional[User]:
        """Resolve a login identifier to at most one account, case-insensitively.

        An identifier containing `@` is an email address and is only ever looked
        up as one; anything else only as a username. Rows created before emails
        were normalized may differ only by case, so an exact match wins and the
        oldest account breaks any remaining tie.
        """
        identifier = (identifier or "").strip()
        if not identifier or "\x00" in identifier:
            return None
        column = User.email if "@" in identifier else User.username
        return (
            db.query(User)
            .filter(func.lower(column) == identifier.lower())
            .order_by((column == identifier).desc(), User.id)
            .first()
        )

    def authenticate_user(self, db: Session, username: str, password: str) -> Optional[User]:
        """Authenticate a user with username/email and password.

        When no user matches we still run a bcrypt verify against a throwaway
        hash. Returning early would make "no such user" measurably faster than
        "wrong password", which turns response time into a username/email
        oracle — the same enumeration leak we close in the response bodies.
        """
        user = self.find_user_by_identifier(db, username)
        return user if self.check_password(user, password) else None

    def check_password(self, user: Optional[User], password: str) -> bool:
        """Constant-work password check; `user` may be None (see authenticate_user)."""
        if not user:
            self.verify_password(password, _DUMMY_PASSWORD_HASH)
            return False
        return self.verify_password(password, user.hashed_password)

    def create_user_session(self, db: Session, user_id: int, device_info: str = None, ip_address: str = None) -> UserSession:
        """Create a new user session record"""
        session_token = secrets.token_urlsafe(32)
        expires_at = datetime.utcnow() + timedelta(minutes=self.access_token_expire_minutes)

        session = UserSession(
            user_id=user_id,
            session_token=session_token,
            device_info=(device_info or "")[:500].replace("\x00", "") or None,
            ip_address=normalize_ip(ip_address),
            expires_at=expires_at
        )

        db.add(session)
        db.commit()
        db.refresh(session)

        return session

    def invalidate_user_sessions(self, db: Session, user_id: int) -> None:
        """Invalidate all user sessions (for logout all devices)"""
        db.query(UserSession).filter(UserSession.user_id == user_id).delete()
        db.commit()

    def cleanup_expired_sessions(self, db: Session) -> int:
        """Clean up expired sessions from database"""
        expired_count = db.query(UserSession).filter(
            UserSession.expires_at < datetime.utcnow()
        ).delete(synchronize_session=False)
        db.commit()
        return expired_count

# Global auth manager instance
auth_manager = AuthManager()
