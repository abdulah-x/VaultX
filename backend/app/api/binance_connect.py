#!/usr/bin/env python3
"""
Connect a Binance account — per-user API credentials.

Binance has no public OAuth for third-party sign-in (their OAuth 2.0 is gated to
approved business partners), so "Connect Binance" is a post-login step where the
user supplies their own API key pair rather than a login provider.

Credentials are validated against Binance before being stored, encrypted at rest
via `core.crypto`, and never returned to the client — only a masked preview.

VaultX is non-custodial: a key that can withdraw is always refused, with no
override, because a stored key that can move funds turns a database leak into a
theft. On mainnet the key's own permissions are read; if they cannot be
determined the key is refused. A key that can trade or transfer is accepted with
a warning (`warnings` in the response): VaultX only reads, so it needs neither.
"""
import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from core.audit import log_audit_event
from core.cache import bump_user_version
from core.crypto import (
    EncryptionKeyMissingError,
    decrypt_secret,
    encrypt_secret,
    encryption_configured,
    mask_key,
)
from core.dependencies import enforce_rate_limit, get_current_active_user, get_db, require_not_guest
from core.errors import APIError, AuthenticationError, ValidationError
from database.models import User
from services.scheduler import state as auto_sync_state
from services.binance import budget
from services.binance.client import (
    BinanceClientManager,
    BinanceCredentialsRejectedError,
    BinanceKeyPermissionError,
    CredentialStoreUnavailableError,
    assert_binance_enabled,
    cache_connection,
    invalidate_user_clients,
    key_warnings,
    release_db,
    run_sync,
)

router = APIRouter()
logger = logging.getLogger(__name__)


def withdrawal_check_source(testnet: bool) -> str:
    """How the no-withdrawal rule is verified for a key of this environment."""
    return "account_flag_testnet" if testnet else "api_key_permissions"


def _user_for_update(db: Session, user_id: int) -> User:
    """The caller's row, read again and locked, for a change to it.

    Routes do not write through the object the auth dependency resolved: by the
    time a route writes, that object may be detached from any session (it is
    after `release_db`), in which case a change to it would simply not be
    saved, and whatever it holds was read at the start of the request. Reading
    the row again works either way and only the columns set here are written.
    """
    user = (
        db.query(User).filter(User.id == user_id)
        .populate_existing().with_for_update().first()
    )
    if user is None:
        db.rollback()
        raise AuthenticationError("User not found")
    return user


class BinanceConnectRequest(BaseModel):
    api_key: str = Field(..., min_length=16, max_length=256, description="Binance API key")
    api_secret: str = Field(..., min_length=16, max_length=256, description="Binance API secret")
    testnet: bool = Field(True, description="Whether these are testnet keys")


@router.post("/binance/connect", response_model=Dict[str, Any])
async def connect_binance(
    payload: BinanceConnectRequest,
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Validate and store the caller's own Binance API credentials."""
    user_id = current_user.id

    # Checked before anything else: validating a key we then cannot store
    # would only tell the user their key works and lose it.
    if not encryption_configured():
        logger.error(
            "Binance connect refused for user %s: CREDENTIAL_ENCRYPTION_KEY is not set", user_id
        )
        raise CredentialStoreUnavailableError()

    # Validating the key means several Binance calls; the auth lookup's pooled
    # connection is not held across them.
    release_db(db)
    await run_sync(assert_binance_enabled)
    # Each attempt is several signed calls from this server's address, with a key
    # that may be anybody's.
    await run_in_threadpool(enforce_rate_limit, "binance_connect", user_id, 10, 600)
    await run_sync(budget.charge, str(user_id), budget.CONNECT_WEIGHT)

    manager = BinanceClientManager(
        api_key=payload.api_key.strip(), secret_key=payload.api_secret.strip(), testnet=payload.testnet
    )

    # Prove the keys work, and that they cannot withdraw, before persisting them.
    try:
        connection = await run_sync(manager.connect)
    except BinanceCredentialsRejectedError as e:
        await run_in_threadpool(
            log_audit_event,
            db, user_id, "binance_connect", "Binance connect failed: credentials rejected",
            entity_type="user", entity_id=user_id, success=False,
            error_message=f"binance_code={e.details.get('binance_code')}",
        )
        raise ValidationError(
            "Binance rejected those credentials. Check the key, the secret, and "
            "whether the testnet setting matches where the key was created.",
            {"reason": e.error_code},
        )
    except BinanceKeyPermissionError as e:
        await run_in_threadpool(
            log_audit_event,
            db, user_id, "binance_connect", "Binance connect refused: key permissions",
            entity_type="user", entity_id=user_id, success=False, error_message=e.error_code,
        )
        raise ValidationError(e.message, {"reason": e.error_code})
    except APIError as e:
        await run_in_threadpool(
            log_audit_event,
            db, user_id, "binance_connect", "Binance connect failed",
            entity_type="user", entity_id=user_id, success=False, error_message=e.error_code,
        )
        raise

    permissions = connection.permissions
    warnings = key_warnings(permissions)

    def store_credentials() -> bool:
        try:
            encrypted_key = encrypt_secret(manager.api_key)
            encrypted_secret = encrypt_secret(manager.secret_key)
        except EncryptionKeyMissingError:
            db.rollback()
            raise CredentialStoreUnavailableError()
        # What the scheduler recorded about the previous key (failures, backoff,
        # how far its trades were imported) says nothing about this one.
        switched_off_for_old_key = (
            auto_sync_state.read_state(user_id).disabled_reason == auto_sync_state.DISABLED_AUTH_FAILURES
        )
        user = _user_for_update(db, user_id)
        user.encrypted_api_key = encrypted_key
        user.encrypted_api_secret = encrypted_secret
        user.binance_testnet = payload.testnet
        # Automatic sync is opt-in: connecting an account does not switch it
        # on (PUT /api/sync/auto does). The one exception is a user who had
        # opted in and was switched off because the old key kept being
        # refused: it comes back with a key that works.
        if switched_off_for_old_key and user.auto_sync_enabled is not True:
            user.auto_sync_enabled = True
        auto_sync_enabled = user.auto_sync_enabled is True
        db.commit()
        auto_sync_state.clear_state(user_id)
        return auto_sync_enabled

    def record_connected():
        bump_user_version(user_id)
        log_audit_event(
            db, user_id, "binance_connect",
            f"Binance account connected ({'testnet' if payload.testnet else 'mainnet'}, "
            f"withdrawal check: {permissions['source']}"
            f"{''.join(', ' + w['code'] for w in warnings)})",
            entity_type="user", entity_id=user_id,
        )

    auto_sync_enabled = await run_in_threadpool(store_credentials)
    # The client cache belongs to the event loop thread; it is not touched from workers.
    invalidate_user_clients(user_id)
    cache_connection(user_id, manager, connection)
    await run_in_threadpool(record_connected)

    return {
        "success": True,
        "connected": True,
        "testnet": payload.testnet,
        "api_key_preview": mask_key(manager.api_key),
        "account_type": connection.account_type,
        "can_trade": permissions["can_trade"],
        "can_withdraw": False,
        "withdrawal_check": permissions["source"],
        "warnings": warnings,
        "auto_sync_enabled": auto_sync_enabled,
    }


@router.get("/binance/connection", response_model=Dict[str, Any])
async def get_binance_connection(
    current_user: User = Depends(get_current_active_user),
):
    """Whether the caller has connected an account, and a masked key preview.

    Never returns the key or secret themselves — only enough to let the user
    recognise which key is stored.

    `testnet` says which environment the stored key belongs to, so it is null
    while nothing is connected (as in `/binance/status`), not the column's
    default.
    """
    if (
        getattr(current_user, "is_guest", False)
        or not current_user.encrypted_api_key
        or not current_user.encrypted_api_secret
    ):
        return {"success": True, "connected": False, "testnet": None}
    testnet = bool(current_user.binance_testnet)

    try:
        api_key = decrypt_secret(current_user.encrypted_api_key)
    except EncryptionKeyMissingError:
        raise CredentialStoreUnavailableError()
    if api_key is None:
        # Stored under a previous encryption key — treat as disconnected so the
        # user is prompted to reconnect rather than shown a broken state.
        return {
            "success": True,
            "connected": False,
            "testnet": None,
            "note": "Stored credentials could not be read; please reconnect.",
        }

    return {
        "success": True,
        "connected": True,
        "testnet": testnet,
        "api_key_preview": mask_key(api_key),
        "withdrawal_check": withdrawal_check_source(testnet),
        "last_sync_at": current_user.last_sync_at.isoformat() if current_user.last_sync_at else None,
        "last_sync_status": current_user.last_sync_status,
    }


@router.delete("/binance/connection", response_model=Dict[str, Any])
async def disconnect_binance(
    current_user: User = Depends(require_not_guest),
    db: Session = Depends(get_db),
):
    """Remove the caller's stored Binance credentials.

    Clears the stored keys and switches automatic sync off — imported trades
    and holdings are the user's own historical records and are left intact.
    """
    user_id = current_user.id

    def clear_credentials() -> bool:
        user = _user_for_update(db, user_id)
        was_connected = bool(user.encrypted_api_key)
        user.encrypted_api_key = None
        user.encrypted_api_secret = None
        # Opting in was for this account: one connected later is not synced
        # in the background until the user asks for it again.
        user.auto_sync_enabled = False
        db.commit()
        auto_sync_state.clear_state(user_id)
        return was_connected

    def record_disconnected():
        bump_user_version(user_id)
        log_audit_event(
            db, user_id, "binance_disconnect", "Binance account disconnected",
            entity_type="user", entity_id=user_id,
        )

    was_connected = await run_in_threadpool(clear_credentials)
    # The client cache belongs to the event loop thread; it is not touched from workers.
    invalidate_user_clients(user_id)
    await run_in_threadpool(record_disconnected)

    return {"success": True, "connected": False, "was_connected": was_connected}
