#!/usr/bin/env python3
"""
Account API endpoints: export everything stored about the signed-in user, and
delete the account.

Both work from the schema, not from a list of tables: every table with a
foreign key to `users.id` is exported and emptied, so a table added later is
covered without anyone having to remember this file.
"""

from datetime import date, datetime, time as time_of_day, timedelta
from decimal import Decimal
import hmac
import json
import logging
import math
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Column, Table, delete, func, inspect, select, update
from sqlalchemy.orm import Session

from api.auth import (
    is_demo_email,
    token_session_id,
    request_user_agent,
    check_current_password,
    get_current_account_user,
    get_current_token,
    persistent_user,
)
from core.audit import build_audit_entry, log_audit_event
from core.auth import auth_manager
from core.cache import bump_user_version
from core.dependencies import enforce_rate_limit, get_db
from core.errors import (
    APIError,
    AuthorizationError,
    DatabaseError,
    ServiceUnavailableError,
    ValidationError,
)
from core.redis_client import redis_client
from core.validators import MAX_IDENTIFIER_LENGTH, MAX_LOGIN_PASSWORD_LENGTH, get_client_ip
from database.connection import Base, SessionLocal
from database.models import User
from services.email_service import email_service, run_in_background

logger = logging.getLogger(__name__)

router = APIRouter()

EXPORT_FORMAT_VERSION = 1

# An export reads every row the user has; a handful an hour is plenty.
EXPORTS_PER_USER = 5
EXPORT_WINDOW_SECONDS = 3600
_EXPORT_BATCH_ROWS = 1000

# Profile fields that go into an export. An allowlist: a column added to
# `users` later stays out until someone decides it belongs here.
_PROFILE_FIELDS = (
    "id", "username", "email", "first_name", "last_name", "timezone",
    "preferred_currency", "oauth_provider", "is_active", "is_verified",
    "binance_testnet", "auto_sync_enabled", "sync_interval_minutes",
    "last_sync_at", "last_sync_status", "sync_error_message",
    "created_at", "updated_at", "last_login",
)

# For every other table all columns are exported except credentials. Matching
# on the name is deliberately broad: leaving a harmless column out of an
# export is a nuisance, putting a secret into one is a leak.
_SECRET_COLUMN_MARKERS = ("password", "secret", "token", "encrypted", "hash", "api_key", "credential")

# Names used in the export where the table name would read oddly.
_EXPORT_NAMES = {"user_sessions": "sessions", "audit_logs": "audit_log"}

# Rows that outlive the account, de-linked from it instead of deleted. The
# audit trail is the record of what happened on the server, including this
# deletion, and has to survive the account it is about.
_KEPT_ON_DELETE = frozenset({"audit_logs"})

# How long after signing in a Google account (no password to ask for) may
# delete itself by typing its address. A session older than this has to sign
# in again first, so a token found on an unattended device is not enough.
RECENT_SIGN_IN_SECONDS = 15 * 60

DEMO_ACCOUNT_MESSAGE = "The demo account cannot be exported or deleted."


class AccountDeletion(BaseModel):
    # Accounts with a password confirm with it. Accounts that sign in with
    # Google and never set one confirm by typing their email address, within
    # RECENT_SIGN_IN_SECONDS of signing in.
    password: Optional[str] = Field(default=None, max_length=MAX_LOGIN_PASSWORD_LENGTH)
    confirm_email: Optional[str] = Field(default=None, max_length=MAX_IDENTIFIER_LENGTH)

    @field_validator('confirm_email')
    @classmethod
    def _confirm_email(cls, v):
        return v.strip().lower() if isinstance(v, str) else v


def _user_tables() -> List[Tuple[Table, Column]]:
    """Every mapped table that points at users.id, with the column that does,
    parents before children (the order they can be inserted in)."""
    found = []
    for table in Base.metadata.sorted_tables:
        if table.name == User.__tablename__:
            continue
        for column in table.columns:
            if any(
                fk.column.table.name == User.__tablename__ and fk.column.name == "id"
                for fk in column.foreign_keys
            ):
                found.append((table, column))
                break
    return found


def _existing_tables(db: Session) -> frozenset:
    """Tables actually present, so a model whose migration has not been applied
    to this database is skipped instead of failing the whole request."""
    return frozenset(inspect(db.connection()).get_table_names())


def _exportable_columns(table: Table) -> List[Column]:
    return [
        column for column in table.columns
        if not any(marker in column.name.lower() for marker in _SECRET_COLUMN_MARKERS)
    ]


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")  # money leaves as an exact decimal string
    if isinstance(value, (datetime, date, time_of_day)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return None
    return str(value)


def _dumps(value: Any) -> str:
    return json.dumps(value, default=_json_default, separators=(",", ":"), ensure_ascii=False)


def _profile(db: Session, user: User) -> Dict[str, Any]:
    columns = {column.name for column in User.__table__.columns}
    profile = {name: getattr(user, name, None) for name in _PROFILE_FIELDS if name in columns}
    # Facts about the secrets, never the secrets.
    profile["binance_connected"] = bool(getattr(user, "encrypted_api_key", None))
    profile["email_ownership_verified"] = bool(user.is_verified) and not auth_manager.email_is_unproven(db, user.id)
    return profile


def _export_plan(db: Session, user_id: int) -> Tuple[List[Tuple[Table, Column, List[Column]]], Dict[str, int], List[str]]:
    """Which tables will be exported, with their row counts, checked up front.

    Each table is probed with the exact column list the export will read, in
    a SAVEPOINT, so a schema problem shows up here (and is reported in the
    file) rather than as a response that breaks off halfway.
    """
    present = _existing_tables(db)
    plan, counts, skipped = [], {}, []
    for table, user_column in _user_tables():
        name = _EXPORT_NAMES.get(table.name, table.name)
        columns = _exportable_columns(table)
        if table.name not in present:
            skipped.append(name)
            continue
        try:
            with db.begin_nested():
                db.execute(select(*columns).where(user_column == user_id).limit(1)).all()
                counts[name] = db.execute(
                    select(func.count()).select_from(table).where(user_column == user_id)
                ).scalar() or 0
        except Exception as e:
            logger.error("Export skips table %s: %s", table.name, type(e).__name__)
            skipped.append(name)
            continue
        plan.append((table, user_column, columns))
    return plan, counts, skipped


def _export_stream(user_id: int, header: Dict[str, Any], plan: List[Tuple[Table, Column, List[Column]]]) -> Iterator[str]:
    """The export as JSON text, a batch of rows at a time.

    Uses a session of its own: the request's session is closed by the time
    the response body is being produced. Rows are read through a server-side
    cursor, so an account with a very long trade history is never held in
    memory in one piece.
    """
    db = SessionLocal()
    try:
        asset_ids = set()
        yield _dumps(header)[:-1] + ',"data":{'
        for index, (table, user_column, columns) in enumerate(plan):
            name = _EXPORT_NAMES.get(table.name, table.name)
            yield ("," if index else "") + _dumps(name) + ":["
            order_by = list(table.primary_key.columns) or [user_column]
            asset_columns = [c.name for c in columns if c.name.endswith("asset_id")]
            result = db.execute(
                select(*columns).where(user_column == user_id).order_by(*order_by)
                .execution_options(yield_per=_EXPORT_BATCH_ROWS)
            )
            first = True
            for batch in result.mappings().partitions():
                rows = []
                for row in batch:
                    record = dict(row)
                    for asset_column in asset_columns:
                        if record.get(asset_column) is not None:
                            asset_ids.add(record[asset_column])
                    rows.append(_dumps(record))
                if rows:
                    yield ("" if first else ",") + ",".join(rows)
                    first = False
            yield "]"
        yield "}"

        # What the asset ids in the rows above stand for.
        assets: List[Dict[str, Any]] = []
        asset_table = Base.metadata.tables.get("assets")
        if asset_ids and asset_table is not None:
            wanted = [asset_table.c[c] for c in ("id", "symbol", "name") if c in asset_table.c]
            for row in db.execute(
                select(*wanted).where(asset_table.c.id.in_(sorted(asset_ids))).order_by(asset_table.c.id)
            ).mappings():
                assets.append(dict(row))
        yield ',"assets":' + _dumps(assets) + "}"
    except Exception:
        # The status line has already gone out; all that can be done is to stop,
        # which leaves the client with invalid JSON instead of a silent gap.
        logger.exception("Account export broke off for user %s", user_id)
        raise
    finally:
        db.close()


@router.get("/account/export")
def export_account(
    request: Request,
    current_user: User = Depends(get_current_account_user),
    db: Session = Depends(get_db),
):
    """
    Everything stored about the signed-in user, as one JSON file: profile,
    trades, holdings, sessions, audit log and any other per-user table.

    Never included: the password hash, the stored (encrypted) Binance API
    credentials, session and refresh tokens.
    """
    client_ip = get_client_ip(request)
    user_agent = request_user_agent(request)
    user_id = current_user.id

    enforce_rate_limit(
        "account_export", user_id, EXPORTS_PER_USER, EXPORT_WINDOW_SECONDS,
        "Too many data exports requested. Please try again later.",
    )

    try:
        user = persistent_user(db, current_user)
        if is_demo_email(user.email):
            raise AuthorizationError(DEMO_ACCOUNT_MESSAGE)

        # Written first so the export contains the record of its own making
        # and the row counts in its header match what follows.
        log_audit_event(db, user_id, "account_export", f"Account data exported by '{user.username}'",
                         entity_type="user", entity_id=user_id, ip_address=client_ip, user_agent=user_agent)

        plan, counts, skipped = _export_plan(db, user_id)
        header = {
            "export_version": EXPORT_FORMAT_VERSION,
            "exported_at": datetime.utcnow().isoformat() + "Z",
            "notes": [
                "Amounts are exact decimal strings. Timestamps are UTC.",
                "Not included: your password hash, stored exchange API credentials, and session or refresh tokens.",
            ],
            "profile": _profile(db, user),
            "counts": counts,
            "skipped": skipped,
        }
    except APIError:
        raise
    except Exception:
        db.rollback()
        logger.exception("Account export failed for user %s", user_id)
        raise DatabaseError("Failed to export account data")

    # The rest is read by the stream's own session; give this connection back.
    db.close()

    filename = f"vaultx-export-{user_id}-{datetime.utcnow():%Y%m%d}.json"
    return StreamingResponse(
        _export_stream(user_id, header, plan),
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
        },
    )


def _confirm_deletion(
    db: Session, user: User, confirmation: AccountDeletion, current_token: str, client_ip: str, user_agent: str
) -> str:
    """Check that the caller may delete this account. Returns how it was confirmed."""
    if confirmation.password is not None:
        check_current_password(
            db, user, confirmation.password, "account_deletion", "Account deletion", client_ip, user_agent
        )
        return "password"

    if not user.oauth_provider:
        raise ValidationError("Enter your current password to delete your account")

    # A Google account has no password its owner knows. What stands in for it:
    # the address typed out (a deliberate act, not a stray click) on a session
    # that was signed in moments ago (so Google has just vouched for them).
    typed = (confirmation.confirm_email or "").encode("utf-8", "surrogatepass")
    actual = (user.email or "").strip().lower().encode("utf-8", "surrogatepass")
    if not typed or not hmac.compare_digest(typed, actual):
        raise ValidationError("Type your account's email address to confirm the deletion")

    session = auth_manager.find_session(db, user.id, token_session_id(current_token))
    recent = (
        session is not None
        and session.revoked_at is None
        and session.created_at is not None
        and (datetime.utcnow() - session.created_at).total_seconds() <= RECENT_SIGN_IN_SECONDS
    )
    if not recent:
        raise AuthorizationError(
            "Please sign in again, then delete your account within 15 minutes of signing in.",
            details={"reauthentication_required": True},
        )
    return "email_and_recent_sign_in"


@router.delete("/account")
def delete_account(
    confirmation: AccountDeletion,
    request: Request,
    current_user: User = Depends(get_current_account_user),
    current_token: str = Depends(get_current_token),
    db: Session = Depends(get_db),
):
    """
    Delete the signed-in account and everything stored for it. Not reversible.

    Body: `{"password": "..."}`, or for an account that signs in with Google
    `{"confirm_email": "<the account's address>"}` shortly after signing in.
    """
    client_ip = get_client_ip(request)
    user_agent = request_user_agent(request)
    user_id = current_user.id
    try:
        user = persistent_user(db, current_user)

        # Every guest shares this account; guest tokens are already refused
        # above and by the middleware, this covers any other route to it.
        if is_demo_email(user.email):
            raise AuthorizationError(DEMO_ACCOUNT_MESSAGE)

        confirmed_by = _confirm_deletion(db, user, confirmation, current_token, client_ip, user_agent)
        username, email = user.username, user.email

        # Tokens first, as for a password change: if they cannot be revoked the
        # account is left as it is rather than deleted with live tokens that
        # would still pass the signature check.
        if not redis_client.invalidate_tokens_before_now(user_id):
            raise ServiceUnavailableError(
                "The account cannot be deleted right now. Nothing was changed; please try again shortly."
            )

        # Nothing loaded through this session may be written back from here on.
        db.rollback()
        db.expunge_all()

        present = _existing_tables(db)
        removed: Dict[str, int] = {}
        # Children before parents. The database cascades most of these by
        # itself; doing it explicitly means a table whose foreign key was
        # declared without ON DELETE CASCADE cannot block the deletion.
        for table, user_column in reversed(_user_tables()):
            if table.name not in present:
                continue
            if table.name in _KEPT_ON_DELETE:
                db.execute(update(table).where(user_column == user_id).values({user_column.name: None}))
            else:
                removed[table.name] = db.execute(delete(table).where(user_column == user_id)).rowcount or 0
        deleted = db.execute(delete(User.__table__).where(User.__table__.c.id == user_id)).rowcount
        if not deleted:
            db.rollback()
            raise DatabaseError("Failed to delete account")

        # In the same transaction, so the record exists exactly when the
        # account does not. It carries no user_id: there is no such user now.
        db.add(build_audit_entry(
            None, "account_deleted",
            f"Account '{username}' (user id {user_id}) deleted at its owner's request, confirmed by {confirmed_by}",
            entity_type="user", entity_id=user_id, ip_address=client_ip, user_agent=user_agent,
        ))
        db.commit()

    except APIError:
        raise
    except Exception:
        db.rollback()
        logger.exception("Account deletion failed for user %s", user_id)
        raise DatabaseError("Failed to delete account")

    # The account is gone. What follows is tidying that must not turn the
    # answer into an error.
    logger.info("User %s deleted their account (%s)", user_id, ", ".join(f"{k}={v}" for k, v in sorted(removed.items())))
    try:
        payload = auth_manager.verify_token(current_token)
        redis_client.blacklist_token(current_token, max(1, math.ceil(payload["exp"] - time.time())))
    except Exception:
        pass
    try:
        bump_user_version(user_id)  # cached portfolio/P&L results become unreachable
        email_service.cancel_email_change(user_id)
    except Exception:
        logger.exception("Post-deletion cache cleanup failed for user %s", user_id)
    try:
        from services.binance.client import invalidate_user_clients
        invalidate_user_clients(user_id)
    except Exception:
        pass
    if email_service.configured:
        run_in_background(email_service.send_account_deleted_notice, email)

    return {"message": "Your account and its data have been deleted.", "deleted": True}
