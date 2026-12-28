#!/usr/bin/env python3
"""
Authentication utilities for JWT token management
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any, List, Tuple
from passlib.context import CryptContext
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
import hashlib
import hmac
import logging
import os
import secrets
import threading
import time

from core.config import settings
from core.errors import AuthenticationError
from core.jwt_codec import TokenError, decode_token, encode_token
from core.redis_client import redis_client
from core.validators import MAX_PASSWORD_BYTES, UNKNOWN_IP, network_of, normalize_ip
from database.models import EmailVerificationWaiver, User, UserSession

logger = logging.getLogger(__name__)

# Password hashing context - simplified for compatibility
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# A failed lookup in authenticate_user verifies the password against this hash,
# so that it costs the same bcrypt work as a real password check. The plaintext
# is irrelevant: nothing ever verifies against it successfully.
#
# Made on first use rather than at import (it is a quarter of a second of
# bcrypt), once per process. The API asks for it in the background right after
# start-up (main.py), so that no login has to pay for making it as well, which
# would set the first unknown username of a process apart by its timing.
_dummy_password_hash: Optional[str] = None
_dummy_password_lock = threading.Lock()


def dummy_password_hash() -> str:
    global _dummy_password_hash
    if _dummy_password_hash is None:
        with _dummy_password_lock:
            if _dummy_password_hash is None:
                _dummy_password_hash = pwd_context.hash("vaultx-constant-time-placeholder")
    return _dummy_password_hash

# Claims every token minted here carries; verify_token refuses a token without them.
_REQUIRED_CLAIMS = ("exp", "iat", "sub")

# ---- Sessions and refresh tokens -------------------------------------------
#
# A sign-in creates one `user_sessions` row and returns, next to the short
# access JWT, an opaque refresh token `<sid>.<secret>`:
#
#   sid     random and unguessable, stored as `session_token`. It finds the row
#           and is the `sid` claim of every access token issued for the
#           session. Knowing it grants nothing.
#   secret  256 random bits. Only its SHA-256 is stored, so a copy of the
#           table cannot be turned back into usable tokens.
#
# POST /auth/refresh swaps the token for a new one (rotation); the row keeps
# the hash of the token it just replaced. Presenting any other secret for a
# live session means a token that was already rotated away is in someone's
# hands, and the whole session is revoked: whoever holds the newer token is
# signed out too, which is the point. The one exception is the token replaced
# within the last few seconds, which is what two tabs refreshing at the same
# moment look like; that request is refused but revokes nothing.
#
# REFRESH_TOKEN_EXPIRE_DAYS  a session ends after this long without a refresh
# SESSION_MAX_LIFETIME_DAYS  and at this age however often it was refreshed
ACCESS_SESSION_CLAIM = "sid"
REFRESH_TOKEN_EXPIRE_DAYS_DEFAULT = 14
SESSION_MAX_LIFETIME_DAYS_DEFAULT = 90
REFRESH_REUSE_GRACE_SECONDS = 10

# Outcomes of AuthManager.rotate_session.
REFRESH_OK = "ok"
REFRESH_INVALID = "invalid"      # malformed, unknown session, or expired
REFRESH_REVOKED = "revoked"      # the session was ended earlier
REFRESH_SUPERSEDED = "superseded"  # just-rotated token (concurrent refresh)
REFRESH_REUSED = "reused"        # replayed token: the session has been revoked

_MAX_DEVICE_INFO_LENGTH = 500


def _days_setting(name: str, default: int) -> int:
    """A whole number of days from settings or the environment, at least 1.

    core/config.py may not declare the field yet, so the environment (which
    also carries backend/.env, loaded by core/redis_client.py) is the fallback.
    """
    raw = getattr(settings, name.lower(), None)
    if raw is None:
        raw = os.getenv(name)
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value >= 1 else default


def _utcnow() -> datetime:
    """Naive UTC, the convention of every timestamp column in user_sessions."""
    return datetime.utcnow()


def _hash_refresh_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8", "surrogatepass")).hexdigest()


def _clean_device_info(device_info: Optional[str]) -> Optional[str]:
    return (device_info or "")[:_MAX_DEVICE_INFO_LENGTH].replace("\x00", "") or None


@contextmanager
def keep_loaded_on_commit(db: Session):
    """Commit inside this block without expiring the session's loaded objects.

    The session factory expires everything on commit, so the next attribute
    read on e.g. the user that just signed in would cost a fresh SELECT. Use
    it only where nothing the commit writes is needed back from the database.
    """
    previous = db.expire_on_commit
    db.expire_on_commit = False
    try:
        yield
    finally:
        db.expire_on_commit = previous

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

    def password_fingerprint(self, hashed_password: str, email: Optional[str] = None) -> str:
        """Short keyed digest of a stored password hash (and the account's address).

        Embedded in password-reset tokens so a token only works against the
        password it was issued for: any later change or reset alters the stored
        hash and with it this value, which retires every older link. With
        `email` the link is tied to the address it was sent to as well, so one
        mailed to an address the account has since moved away from is dead.
        """
        material = hashed_password or ""
        if email is not None:
            material += "\x00" + email.strip().lower()
        return hmac.new(
            self.secret_key.encode("utf-8"),
            material.encode("utf-8"),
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
        return encode_token(to_encode, self.secret_key, self.algorithm)

    def verify_token(self, token: str) -> Dict[str, Any]:
        """Verify and decode a JWT token. Raises AuthenticationError if it is not valid.

        What makes a token valid is in core/jwt_codec.py.
        """
        try:
            return decode_token(token, self.secret_key, self.algorithm, require=_REQUIRED_CLAIMS)
        except TokenError as e:
            # Log the reason, but never return it: the library's message distinguishes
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
            self.verify_password(password, dummy_password_hash())
            return False
        return self.verify_password(password, user.hashed_password)

    def lock_user(self, db: Session, user_id: int) -> Optional[User]:
        """The user's row as it is now, locked until the transaction ends. None if gone.

        A sign-in and a password change (or reset, or hand-over) both take
        this lock around what they write. Without it a sign-in that checked
        the old password just before the change could record its session just
        after, and that session would outlive the password. Unwritten changes
        to the object are overwritten, so call it before making any.

        FOR NO KEY UPDATE: rows that merely refer to the user can still be added.
        """
        return (
            db.query(User).filter(User.id == user_id)
            .populate_existing().with_for_update(key_share=True).first()
        )

    def has_signed_in_from(self, db: Session, user_id: int, ip_address: Optional[str]) -> bool:
        """Whether a recorded session of this user was used from the caller's network."""
        network = network_of(ip_address)
        if network == UNKNOWN_IP:
            return False
        rows = db.query(UserSession.ip_address, UserSession.last_ip_address).filter(
            UserSession.user_id == user_id
        ).all()
        return any(network_of(seen) == network for row in rows for seen in row if seen)

    # ---- Sessions and refresh tokens ----

    @property
    def refresh_token_expire_days(self) -> int:
        return _days_setting("REFRESH_TOKEN_EXPIRE_DAYS", REFRESH_TOKEN_EXPIRE_DAYS_DEFAULT)

    @property
    def session_max_lifetime_days(self) -> int:
        return max(
            self.refresh_token_expire_days,
            _days_setting("SESSION_MAX_LIFETIME_DAYS", SESSION_MAX_LIFETIME_DAYS_DEFAULT),
        )

    def _session_expiry(self, created_at: datetime, now: datetime) -> datetime:
        return min(
            now + timedelta(days=self.refresh_token_expire_days),
            created_at + timedelta(days=self.session_max_lifetime_days),
        )

    def start_session(
        self, db: Session, user_id: int, device_info: Optional[str] = None, ip_address: Optional[str] = None
    ) -> Tuple[UserSession, str]:
        """Add a session row and return it with its first refresh token.

        Flushes but does not commit: the caller commits it together with
        whatever else the sign-in writes. The token is returned here and never
        again; only the hash of its secret half is kept.
        """
        sid = secrets.token_urlsafe(24)
        secret = secrets.token_urlsafe(32)
        now = _utcnow()
        ip = normalize_ip(ip_address)
        session = UserSession(
            user_id=user_id,
            session_token=sid,
            refresh_token_hash=_hash_refresh_secret(secret),
            device_info=_clean_device_info(device_info),
            ip_address=ip,
            last_ip_address=ip,
            created_at=now,
            last_used_at=now,
            expires_at=self._session_expiry(now, now),
        )
        db.add(session)
        db.flush()
        return session, f"{sid}.{secret}"

    def rotate_session(
        self, db: Session, refresh_token: str, device_info: Optional[str] = None, ip_address: Optional[str] = None
    ) -> Tuple[str, Optional[UserSession], Optional[str]]:
        """Exchange a refresh token for the next one.

        Returns ``(outcome, session, new_refresh_token)``. The token is only
        set for REFRESH_OK; the session is set whenever the token named an
        existing one. The row is locked for the duration, so two requests
        with the same token cannot both rotate it. Flushes; the caller commits
        (also for REFRESH_REUSED, which has revoked the session).
        """
        sid, separator, secret = (refresh_token or "").partition(".")
        if not separator or not sid or not secret or "\x00" in refresh_token:
            return REFRESH_INVALID, None, None

        session = (
            db.query(UserSession)
            .filter(UserSession.session_token == sid)
            .with_for_update()
            .first()
        )
        if session is None or not session.refresh_token_hash:
            return REFRESH_INVALID, None, None
        if session.revoked_at is not None:
            return REFRESH_REVOKED, session, None

        now = _utcnow()
        if session.expires_at is None or session.expires_at <= now:
            return REFRESH_INVALID, session, None

        presented = _hash_refresh_secret(secret)
        if hmac.compare_digest(presented, session.refresh_token_hash):
            new_secret = secrets.token_urlsafe(32)
            session.previous_token_hash = session.refresh_token_hash
            session.refresh_token_hash = _hash_refresh_secret(new_secret)
            session.rotated_at = now
            session.last_used_at = now
            session.last_ip_address = normalize_ip(ip_address)
            if device_info:
                session.device_info = _clean_device_info(device_info)
            session.expires_at = self._session_expiry(session.created_at or now, now)
            db.flush()
            return REFRESH_OK, session, f"{sid}.{new_secret}"

        if (
            session.previous_token_hash
            and hmac.compare_digest(presented, session.previous_token_hash)
            and session.rotated_at is not None
            and (now - session.rotated_at).total_seconds() <= REFRESH_REUSE_GRACE_SECONDS
        ):
            return REFRESH_SUPERSEDED, session, None

        self.revoke_session(db, session, "refresh_token_reuse")
        db.flush()
        return REFRESH_REUSED, session, None

    def revoke_session(self, db: Session, session: UserSession, reason: str) -> bool:
        """End one session. False if it had already been ended. Does not commit."""
        if session.revoked_at is not None:
            return False
        session.revoked_at = _utcnow()
        session.revoked_reason = (reason or "revoked")[:40]
        return True

    def revoke_user_sessions(
        self, db: Session, user_id: int, reason: str, except_session_id: Optional[int] = None
    ) -> int:
        """End every live session of a user (log out everywhere, password change).

        One UPDATE; does not commit, so it lands in the same transaction as
        the change that made it necessary. Returns the number of sessions ended.
        """
        query = db.query(UserSession).filter(
            UserSession.user_id == user_id, UserSession.revoked_at.is_(None)
        )
        if except_session_id is not None:
            query = query.filter(UserSession.id != except_session_id)
        return query.update(
            {
                UserSession.revoked_at: _utcnow(),
                UserSession.revoked_reason: (reason or "revoked")[:40],
            },
            synchronize_session=False,
        )

    def find_session(self, db: Session, user_id: int, sid: Optional[str]) -> Optional[UserSession]:
        """The user's session behind an access token's `sid` claim, if any."""
        if not sid or not isinstance(sid, str):
            return None
        return (
            db.query(UserSession)
            .filter(UserSession.session_token == sid, UserSession.user_id == user_id)
            .first()
        )

    def active_sessions(self, db: Session, user_id: int) -> List[UserSession]:
        """Sessions that can still be refreshed, most recently used first."""
        return (
            db.query(UserSession)
            .filter(
                UserSession.user_id == user_id,
                UserSession.revoked_at.is_(None),
                UserSession.refresh_token_hash.isnot(None),
                UserSession.expires_at > _utcnow(),
            )
            .order_by(func.coalesce(UserSession.last_used_at, UserSession.created_at).desc(), UserSession.id.desc())
            .all()
        )

    def purge_expired_sessions(self, db: Session) -> int:
        """Delete sessions past their expiry (revoked ones go the same way). Does not commit."""
        return db.query(UserSession).filter(
            UserSession.expires_at < _utcnow()
        ).delete(synchronize_session=False)

    # A revoked session's refresh token is dead the moment the row says so.
    # Its access token is a signed JWT that would otherwise stay valid until it
    # expires, so the revocation is also noted in Redis for that long, keyed by
    # the session id the token carries. `is_session_revoked` is the read side,
    # called where the token blacklist is checked (core/dependencies.py).

    @staticmethod
    def _session_revocation_key(sid: str) -> str:
        return f"session:{sid}"

    def mark_session_revoked(self, sid: Optional[str]) -> bool:
        """Make access tokens of this session stop working now. False if not recorded."""
        if not sid or not isinstance(sid, str):
            return False
        # No access token of the session can outlive this.
        ttl = max(self.access_token_expire_minutes * 60, 60) + 60
        return redis_client.blacklist_token(self._session_revocation_key(sid), ttl)

    def is_session_revoked(self, payload: Dict[str, Any]) -> bool:
        """True if the access token with this payload belongs to a revoked session.

        Tokens without a session (guest tokens, tokens issued before sessions
        existed) are never revoked this way. Fails closed like the blacklist:
        if Redis cannot answer, the token is treated as revoked.
        """
        sid = payload.get(ACCESS_SESSION_CLAIM) if isinstance(payload, dict) else None
        if not sid or not isinstance(sid, str):
            return False
        return redis_client.is_token_blacklisted(self._session_revocation_key(sid))

    # ---- Addresses accepted without proof of ownership ----

    def mark_email_unproven(self, db: Session, user_id: int, reason: str) -> bool:
        """Record that this account's address was accepted without verification.

        Runs in a SAVEPOINT so a database that has not had the migration yet
        cannot take the surrounding sign-up down with it; the caller commits.
        """
        try:
            with db.begin_nested():
                waiver = db.get(EmailVerificationWaiver, user_id)
                if waiver is None:
                    db.add(EmailVerificationWaiver(user_id=user_id, reason=reason[:30], created_at=_utcnow()))
                else:
                    waiver.reason = reason[:30]
                db.flush()
            return True
        except SQLAlchemyError as e:
            logger.error(
                "Could not record that user %s was not email-verified (%s). "
                "Has the database been migrated?", user_id, type(e).__name__
            )
            return False

    def clear_email_unproven(self, db: Session, user_id: int) -> None:
        """Ownership of the address has now been shown. Does not commit."""
        try:
            with db.begin_nested():
                db.query(EmailVerificationWaiver).filter(
                    EmailVerificationWaiver.user_id == user_id
                ).delete(synchronize_session=False)
        except SQLAlchemyError as e:
            logger.error("Could not clear the unverified-address marker of user %s (%s)", user_id, type(e).__name__)

    def email_is_unproven(self, db: Session, user_id: int, if_unreadable: bool = False) -> bool:
        """True if the account was activated without anyone proving they own its address.

        `if_unreadable` is the answer when the database cannot say.
        """
        try:
            with db.begin_nested():
                return db.query(EmailVerificationWaiver.user_id).filter(
                    EmailVerificationWaiver.user_id == user_id
                ).first() is not None
        except SQLAlchemyError as e:
            logger.error("Could not read the unverified-address marker of user %s (%s)", user_id, type(e).__name__)
            return if_unreadable

# Global auth manager instance
auth_manager = AuthManager()
