"""
Binance client access.

Which credentials are used for what:

- Private account data (balances, orders, trade history, deposits,
  withdrawals) is only read, never acted on (no order is ever placed), and
  always with the calling user's own stored credentials, obtained through
  `get_user_connection(user)`. A user who has not connected an account
  gets `BinanceNotConnectedError`; guest (demo) sessions are refused outright.
- Public market data (tickers, order book, klines, exchange info) needs no
  account and uses a keyless client from `get_public_client()`.
- The env keys (BINANCE_API_KEY / BINANCE_SECRET_KEY) are never used for private
  data unless BINANCE_SINGLE_USER_MODE=true, the opt-in for a deployment where
  the operator is the only user. In that mode a user without stored credentials
  acts on the env account.

python-binance is synchronous, so nothing here may run on the event loop:
connecting goes through `run_sync`, and so must every call made on the returned
client.
"""
from binance.client import Client
from binance.exceptions import BinanceAPIException, BinanceRequestException
import os
import time
import asyncio
import functools
import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Optional, Dict, Any, Callable, List, Tuple
from dotenv import load_dotenv
import logging
from requests.exceptions import RequestException
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

from core.errors import APIError, AuthorizationError, safe_binance_text
from core.guest import GUEST_READONLY_MESSAGE, is_guest_user
from core.redis_client import redis_client

load_dotenv()

logger = logging.getLogger(__name__)

PLACEHOLDER_API_KEY = "your_testnet_api_key_here"

EMERGENCY_FLAG_KEY = "binance:emergency_disabled"
MAINTENANCE_FLAG_KEY = "binance:maintenance_mode"

# A connected client is reused for this long before the key is re-validated
# (signed account read + permission check), so a key whose permissions change
# on Binance is noticed within this window.
CLIENT_CACHE_TTL_SECONDS = 300
EXCHANGE_INFO_TTL_SECONDS = 3600

# Binance error codes meaning "this key/secret/IP is not accepted".
_CREDENTIAL_ERROR_CODES = {-2008, -2014, -2015, -1022, -1099}
CREDENTIAL_ERROR_CODES = frozenset(_CREDENTIAL_ERROR_CODES)


# python-binance calls block for as long as Binance takes to answer (10 s
# timeout each). They get their own pool rather than asyncio's default executor
# (about ten threads on a small host, shared with everything else that uses
# run_in_executor), so a burst of slow Binance calls cannot starve unrelated
# work, and the number in flight is bounded here.
BINANCE_EXECUTOR_THREADS = max(4, int(os.getenv("BINANCE_EXECUTOR_THREADS", "32")))
_executor = ThreadPoolExecutor(max_workers=BINANCE_EXECUTOR_THREADS, thread_name_prefix="binance")


async def run_sync(func: Callable, *args, **kwargs):
    """Run a blocking (synchronous) call on the dedicated Binance thread pool.

    python-binance is fully synchronous (requests-based). Calling it directly
    from an async handler blocks the whole event loop; running it here keeps the
    loop responsive.
    """
    # get_running_loop(), not get_event_loop(): this is always called from inside
    # a coroutine, and get_event_loop() is deprecated in that position.
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_executor, functools.partial(func, *args, **kwargs))


def release_db(db) -> None:
    """Give the request session's connection back to the pool.

    The auth dependency's SELECT opens a transaction on the request session, and
    a handler that then awaits Binance would hold that connection idle in
    transaction for the whole call; a handful of slow calls would exhaust the
    pool. Call this once everything needed from the ORM objects has been loaded
    and before the first external await.

    Loaded objects (the current user) become detached but keep their loaded
    attributes. The session itself stays usable: the next statement on it takes
    a fresh connection, and `db.add(obj)` re-attaches an object that is to be
    modified.
    """
    if db is not None:
        db.close()


# ---------------------------------------------------------------------------
# Time helpers. The database stores naive UTC; Binance speaks epoch milliseconds.
# ---------------------------------------------------------------------------

def utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc_from_ms(ms) -> datetime:
    """Epoch milliseconds -> naive UTC datetime, independent of the host timezone."""
    return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).replace(tzinfo=None)


def ms_from_utc(dt: datetime) -> int:
    """Datetime -> epoch milliseconds. A naive datetime is taken to be UTC."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class BinanceNotConnectedError(APIError):
    """The caller has no usable stored Binance credentials."""
    def __init__(self, message: str = "Connect your Binance account first.", details: Optional[Dict[str, Any]] = None):
        super().__init__(message=message, status_code=409, error_code="BINANCE_NOT_CONNECTED", details=details)


class BinanceCredentialsRejectedError(APIError):
    """Binance refused the stored key (revoked, wrong environment, IP restricted)."""
    def __init__(self, message: str = "Binance rejected the stored API key. Reconnect your Binance account.", details: Optional[Dict[str, Any]] = None):
        super().__init__(message=message, status_code=409, error_code="BINANCE_CREDENTIALS_REJECTED", details=details)


class BinanceKeyPermissionError(APIError):
    """The key's permissions are unacceptable (can withdraw) or cannot be established."""
    def __init__(self, message: str, error_code: str = "BINANCE_KEY_CAN_WITHDRAW", details: Optional[Dict[str, Any]] = None):
        super().__init__(message=message, status_code=409, error_code=error_code, details=details)


class BinanceUnavailableError(APIError):
    """Binance access is switched off, or Binance could not be reached."""
    def __init__(self, message: str = "Binance is currently unavailable.", error_code: str = "BINANCE_UNAVAILABLE", details: Optional[Dict[str, Any]] = None):
        super().__init__(message=message, status_code=503, error_code=error_code, details=details)


class CredentialStoreUnavailableError(APIError):
    """The deployment cannot encrypt/decrypt credentials (operator misconfiguration)."""
    def __init__(self):
        super().__init__(
            message="Binance account linking is not configured on this server. Contact the administrator.",
            status_code=503,
            error_code="CREDENTIAL_STORE_UNAVAILABLE",
        )


def single_user_mode() -> bool:
    return os.getenv("BINANCE_SINGLE_USER_MODE", "false").strip().lower() == "true"


def _env_flag(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() == "true"


# ---------------------------------------------------------------------------
# Emergency / maintenance switches (Redis, so every worker sees them)
# ---------------------------------------------------------------------------

def raw_redis():
    """The shared redis connection, or None when Redis cannot be used right now.

    Goes through the shared client's own accessor when it has one, so a dropped
    connection is re-established the same way it is for auth.
    """
    accessor = getattr(redis_client, "_client", None)
    if callable(accessor):
        try:
            return accessor()
        except Exception:
            return None
    if not getattr(redis_client, "connected", False):
        return None
    return getattr(redis_client, "redis_client", None)


def read_control_flags() -> Dict[str, Any]:
    """Current kill-switch state. Blocking (Redis I/O): call via run_sync.

    `known` is False when Redis could not be read; the env flags still apply,
    and callers that must fail closed check `known`.
    """
    flags = {
        "emergency_disabled": _env_flag("EMERGENCY_DISABLE_BINANCE"),
        "maintenance_mode": _env_flag("MAINTENANCE_MODE"),
        "known": False,
    }
    conn = raw_redis()
    if conn is None:
        return flags
    try:
        emergency, maintenance = conn.mget(EMERGENCY_FLAG_KEY, MAINTENANCE_FLAG_KEY)
    except Exception as e:
        logger.error("Binance control flags unreadable (Redis): %s", e)
        return flags
    flags["emergency_disabled"] = flags["emergency_disabled"] or emergency == "1"
    flags["maintenance_mode"] = flags["maintenance_mode"] or maintenance == "1"
    flags["known"] = True
    return flags


def set_emergency_disabled(disabled: bool) -> None:
    """Flip the kill switch for every worker. Blocking: call via run_sync.

    Raises BinanceUnavailableError when Redis is unreachable, since a switch
    that only reached this process would silently not be in force elsewhere.
    The EMERGENCY_DISABLE_BINANCE env var cannot be cleared from here.
    """
    conn = raw_redis()
    if conn is None:
        raise BinanceUnavailableError(
            "Redis is unavailable, so the emergency switch cannot be changed. "
            "Set EMERGENCY_DISABLE_BINANCE=true and restart to disable Binance access.",
            error_code="CONTROL_STORE_UNAVAILABLE",
        )
    try:
        if disabled:
            conn.set(EMERGENCY_FLAG_KEY, "1")
        else:
            conn.delete(EMERGENCY_FLAG_KEY)
    except Exception as e:
        logger.error("Could not write Binance emergency flag: %s", e)
        raise BinanceUnavailableError(
            "Redis is unavailable, so the emergency switch cannot be changed.",
            error_code="CONTROL_STORE_UNAVAILABLE",
        )
    if disabled:
        logger.critical("EMERGENCY: Binance API access DISABLED")
    else:
        logger.warning("Binance API access RE-ENABLED")


def assert_binance_enabled() -> None:
    """Raise if Binance access is switched off. Blocking: call via run_sync."""
    flags = read_control_flags()
    if flags["emergency_disabled"]:
        raise BinanceUnavailableError(
            "Binance access is disabled by the administrator.", error_code="BINANCE_EMERGENCY_DISABLED"
        )
    if flags["maintenance_mode"]:
        raise BinanceUnavailableError(
            "Binance access is paused for maintenance.", error_code="BINANCE_MAINTENANCE"
        )


# ---------------------------------------------------------------------------
# Key permissions
# ---------------------------------------------------------------------------

# Rights in Binance's answer about a key (GET /sapi/v1/account/apiRestrictions).
# VaultX only reads, so a key needs none of these.
_TRADING_RIGHTS = (
    "enableSpotAndMarginTrading", "enableMargin", "enableFutures", "enableVanillaOptions",
    "enableFixApiTrade", "enablePortfolioMarginTrading",
)
_TRANSFER_RIGHTS = ("enableInternalTransfer", "permitsUniversalTransfer")


def key_warnings(permissions: Dict[str, Any]) -> List[Dict[str, str]]:
    """What the owner of an accepted key should tighten, as {code, message}.

    A key that can trade is accepted, so that existing connections keep
    working, but whoever steals it could trade the account away: the user is
    told to make a read-only one. Testnet keys get no warning: their rights
    cannot be read (only the account's flags can) and no money is behind them.
    """
    if permissions["source"] != "api_key_permissions":
        return []
    warnings = []
    if permissions["can_trade"]:
        warnings.append({
            "code": "BINANCE_KEY_CAN_TRADE",
            "message": (
                "This API key is allowed to trade. VaultX only reads your account and never trades, "
                "so use a read-only key: in Binance, turn off every permission except "
                "'Enable Reading', or create a new key with only that one."
            ),
        })
    if permissions["can_transfer"]:
        warnings.append({
            "code": "BINANCE_KEY_CAN_TRANSFER",
            "message": (
                "This API key is allowed to move funds between your Binance accounts. VaultX does not "
                "need that: turn off the transfer permissions on the key in Binance."
            ),
        })
    return warnings


def check_key_permissions(client, testnet: bool, account: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Establish what this API key may do, refusing keys that can withdraw.

    Mainnet reads the key's own restrictions. The account-level `canWithdraw`
    flag from get_account() describes the account, not the key, and is true for
    ordinary accounts whatever the key allows.

    The key-restrictions endpoint does not exist on the spot testnet, where no
    withdrawal API exists either, so there the account flag is the only signal;
    `source` records which check was applied.

    Blocking. Raises BinanceKeyPermissionError when the key can withdraw, cannot
    read, or (mainnet) its permissions cannot be determined.
    """
    if testnet:
        if account is None:
            account = client.get_account()
        permissions = {
            "can_read": True,
            "can_trade": bool(account.get("canTrade", False)),
            "can_transfer": False,
            "can_withdraw": bool(account.get("canWithdraw", False)),
            "source": "account_flag_testnet",
        }
    else:
        try:
            restrictions = client.get_account_api_permissions()
        except BinanceAPIException as e:
            if e.code in _CREDENTIAL_ERROR_CODES:
                raise
            raise BinanceKeyPermissionError(
                "Could not verify that this API key cannot withdraw, so it was refused.",
                error_code="BINANCE_KEY_PERMISSIONS_UNKNOWN",
                details={"binance_code": e.code},
            )
        if not isinstance(restrictions, dict) or "enableWithdrawals" not in restrictions:
            raise BinanceKeyPermissionError(
                "Could not verify that this API key cannot withdraw, so it was refused.",
                error_code="BINANCE_KEY_PERMISSIONS_UNKNOWN",
            )
        permissions = {
            "can_read": bool(restrictions.get("enableReading", False)),
            "can_trade": any(bool(restrictions.get(right)) for right in _TRADING_RIGHTS),
            "can_transfer": any(bool(restrictions.get(right)) for right in _TRANSFER_RIGHTS),
            "can_withdraw": bool(restrictions.get("enableWithdrawals")),
            "source": "api_key_permissions",
        }

    if permissions["can_withdraw"]:
        raise BinanceKeyPermissionError(
            "This API key has withdrawal permission enabled. VaultX is non-custodial "
            "and only accepts keys that cannot withdraw: disable withdrawals on the key "
            "in Binance (or create a new key) and connect again."
        )
    if not permissions["can_read"]:
        raise BinanceKeyPermissionError(
            "This API key does not have read permission enabled.",
            error_code="BINANCE_KEY_CANNOT_READ",
        )
    return permissions


@dataclass
class BinanceConnection:
    """A validated, connected client plus what is known about its key."""
    client: Any
    testnet: bool
    permissions: Dict[str, Any]
    account_type: Optional[str] = None
    source: str = "user"  # "user" (stored credentials) or "env" (single-user mode)
    connected_at: float = field(default_factory=time.time)


class BinanceClientManager:
    """Holds one set of credentials and knows how to connect with them."""

    def __init__(self, api_key: str = None, secret_key: str = None, testnet: bool = None, source: str = "env"):
        self.api_key = api_key if api_key is not None else os.getenv('BINANCE_API_KEY')
        self.secret_key = secret_key if secret_key is not None else os.getenv('BINANCE_SECRET_KEY')
        if testnet is not None:
            self.testnet = testnet
        else:
            self.testnet = os.getenv('BINANCE_TESTNET', 'true').lower() == 'true'
        self.source = source if (api_key is None and secret_key is None) else "user"
        self.client = None

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.secret_key and self.api_key != PLACEHOLDER_API_KEY)

    @property
    def fingerprint(self) -> str:
        """Identifies this exact credential set without revealing it."""
        material = f"{self.api_key}\x00{self.secret_key}\x00{int(bool(self.testnet))}"
        return hashlib.sha256(material.encode()).hexdigest()[:24]

    @classmethod
    def for_user(cls, user) -> "BinanceClientManager":
        """Build a manager from a user's own stored credentials.

        Reads ORM attributes, so call it on the request thread, not inside
        run_sync. Raises instead of falling back to the env keys; the only
        exception is BINANCE_SINGLE_USER_MODE (see module docstring).
        """
        from core.crypto import decrypt_secret, EncryptionKeyMissingError

        if is_guest_user(user):
            raise AuthorizationError(GUEST_READONLY_MESSAGE)

        encrypted_key = getattr(user, "encrypted_api_key", None)
        encrypted_secret = getattr(user, "encrypted_api_secret", None)
        if not encrypted_key or not encrypted_secret:
            if single_user_mode():
                manager = cls()
                if manager.configured:
                    return manager
                raise BinanceNotConnectedError(
                    "No Binance account is connected and the server's Binance keys are not configured."
                )
            raise BinanceNotConnectedError()

        try:
            api_key = decrypt_secret(encrypted_key)
            secret_key = decrypt_secret(encrypted_secret)
        except EncryptionKeyMissingError:
            raise CredentialStoreUnavailableError()
        if not api_key or not secret_key:
            logger.warning("User %s has unreadable Binance credentials", getattr(user, "id", "?"))
            raise BinanceNotConnectedError(
                "Your stored Binance credentials can no longer be read. Connect your Binance account again."
            )

        testnet = getattr(user, "binance_testnet", True)
        return cls(api_key=api_key, secret_key=secret_key, testnet=bool(testnet))

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=6),
        # Network/transient failures only. A rejected key is a BinanceAPIException
        # and is not retried.
        retry=retry_if_exception_type((BinanceRequestException, RequestException, ConnectionError, TimeoutError)),
        reraise=True,
    )
    def _open(self):
        """Construct the client (this pings Binance) and read the account once."""
        client = Client(self.api_key, self.secret_key, testnet=self.testnet)
        return client, client.get_account()

    def connect(self) -> BinanceConnection:
        """Connect and validate the key. Blocking: call via run_sync.

        Raises an APIError subclass describing why the key cannot be used.
        """
        if not self.configured:
            raise BinanceNotConnectedError()

        try:
            client, account = self._open()
            permissions = check_key_permissions(client, self.testnet, account)
        except BinanceAPIException as e:
            from services.binance.budget import note_refusal

            note_refusal(e)
            if e.code in _CREDENTIAL_ERROR_CODES or e.status_code in (401, 403):
                raise BinanceCredentialsRejectedError(details={"binance_code": e.code})
            raise BinanceUnavailableError(
                f"Binance returned an error while connecting: {safe_binance_text(e.message)}",
                details={"binance_code": e.code},
            )
        except (BinanceRequestException, RequestException, ConnectionError, TimeoutError) as e:
            logger.warning("Binance connection failed: %s", type(e).__name__)
            raise BinanceUnavailableError("Could not reach Binance. Try again shortly.")

        self.client = client
        logger.info(
            "Connected to Binance %s (%s credentials)",
            "testnet" if self.testnet else "mainnet", self.source,
        )
        return BinanceConnection(
            client=client,
            testnet=self.testnet,
            permissions=permissions,
            account_type=account.get("accountType"),
            source=self.source,
        )


# ---------------------------------------------------------------------------
# Connected-client cache
# ---------------------------------------------------------------------------
#
# Keyed by (user id, credential fingerprint). The fingerprint makes stale
# entries unreachable without cross-process invalidation: after a reconnect the
# stored key differs so the old entry is never looked up again, and after a
# disconnect `for_user` raises before the cache is consulted.

_client_cache: Dict[Tuple[Any, str], Tuple[float, BinanceConnection]] = {}
_connect_locks: Dict[Tuple[Any, str], asyncio.Lock] = {}

# Optional per-process hook applied to every connection `get_user_connection`
# opens, before it is cached: (user_id, connection) -> connection. The API
# leaves it unset. The auto-sync scheduler (services/scheduler) installs one
# that swaps the client for a proxy charging each call against a global
# request-weight budget, so the sync and import code it calls is throttled
# without knowing about it.
_connection_wrapper: Optional[Callable[[Any, "BinanceConnection"], "BinanceConnection"]] = None


def set_connection_wrapper(wrapper: Optional[Callable[[Any, "BinanceConnection"], "BinanceConnection"]]) -> None:
    """Install (or, with None, remove) this process's connection hook."""
    global _connection_wrapper
    _connection_wrapper = wrapper


def invalidate_user_clients(user_id) -> None:
    """Drop this process's cached connections for a user."""
    for key in [k for k in _client_cache if k[0] == user_id]:
        _client_cache.pop(key, None)
        _connect_locks.pop(key, None)


def cache_connection(user_id, manager: BinanceClientManager, connection: BinanceConnection) -> None:
    now = time.monotonic()
    for key in [k for k, (expires, _) in _client_cache.items() if expires <= now]:
        _client_cache.pop(key, None)
        _connect_locks.pop(key, None)
    _client_cache[(user_id, manager.fingerprint)] = (now + CLIENT_CACHE_TTL_SECONDS, connection)


def cached_connection(user_id, manager: BinanceClientManager) -> Optional[BinanceConnection]:
    entry = _client_cache.get((user_id, manager.fingerprint))
    if entry and entry[0] > time.monotonic():
        return entry[1]
    return None


def _for_caller(user_id, connection: BinanceConnection, patient: bool) -> BinanceConnection:
    """The connection as a caller gets it: every call on its client is charged
    to the user's share of the request allowance (services/binance/budget.py).
    The scheduler's own hook does that job in its process."""
    if _connection_wrapper is not None:
        return connection
    from services.binance.budget import guarded

    return replace(connection, client=guarded(connection.client, user_id, patient))


def _forget_credentials(user_id, encrypted_key: str) -> bool:
    """Delete a stored key that turned out to be able to withdraw. Blocking.

    Only if it is still the stored one: the user may have connected another in
    the meantime. Automatic sync goes off with it, as on a disconnect.
    """
    from core.audit import log_audit_event
    from core.cache import bump_user_version
    from database.connection import SessionLocal
    from database.models import User
    from services.scheduler import state as auto_sync_state

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.id == user_id).with_for_update(key_share=True).first()
        if user is None or user.encrypted_api_key != encrypted_key:
            db.rollback()
            return False
        user.encrypted_api_key = None
        user.encrypted_api_secret = None
        user.auto_sync_enabled = False
        db.commit()
        auto_sync_state.clear_state(user_id)
        bump_user_version(user_id)
        log_audit_event(
            db, user_id, "binance_disconnect",
            "Stored Binance key deleted: it is now allowed to withdraw",
            entity_type="user", entity_id=user_id, error_message="BINANCE_KEY_CAN_WITHDRAW",
        )
        return True
    except Exception:
        db.rollback()
        logger.exception("Could not delete the withdrawal-enabled Binance key of user %s", user_id)
        return False
    finally:
        db.close()


async def get_user_connection(user, *, force_refresh: bool = False, patient: bool = False) -> BinanceConnection:
    """The calling user's own connected Binance client.

    `patient` is for a long run of calls (sync, import, export): over the
    user's share of the request allowance they wait for the next minute, where
    a single request is refused with 429.

    Checks the kill switch on every call, then reuses a cached connection
    or validates the stored key in a worker thread. Raises
    BinanceNotConnectedError when the user has no credentials.
    """
    manager = BinanceClientManager.for_user(user)
    await run_sync(assert_binance_enabled)

    user_id = getattr(user, "id", None)
    key = (user_id, manager.fingerprint)
    if not force_refresh:
        cached = cached_connection(user_id, manager)
        if cached is not None:
            return _for_caller(user_id, cached, patient)

    lock = _connect_locks.setdefault(key, asyncio.Lock())
    async with lock:
        if not force_refresh:
            cached = cached_connection(user_id, manager)
            if cached is not None:
                return _for_caller(user_id, cached, patient)
        try:
            if _connection_wrapper is None:
                from services.binance import budget

                await run_sync(budget.charge, str(user_id), budget.CONNECT_WEIGHT, patient)
            connection = await run_sync(manager.connect)
        except BinanceKeyPermissionError as e:
            _client_cache.pop(key, None)
            if (
                e.error_code == "BINANCE_KEY_CAN_WITHDRAW" and manager.source == "user"
                and await run_sync(_forget_credentials, user_id, user.encrypted_api_key)
            ):
                raise BinanceKeyPermissionError(
                    "Your Binance API key is now allowed to withdraw, so VaultX has deleted its copy. "
                    "Create a read-only key in Binance and connect again."
                )
            raise
        except APIError:
            _client_cache.pop(key, None)
            raise
        if _connection_wrapper is not None:
            connection = _connection_wrapper(user_id, connection)
        cache_connection(user_id, manager, connection)
        return _for_caller(user_id, connection, patient)


async def get_user_client(user, *, patient: bool = False):
    return (await get_user_connection(user, patient=patient)).client


def user_connection_state(user) -> Dict[str, Any]:
    """Whether the caller has credentials and a live validated connection in
    this process, without contacting Binance."""
    state = {"credentials_stored": False, "connected": False, "testnet": None, "source": None}
    try:
        manager = BinanceClientManager.for_user(user)
    except APIError as e:
        state["reason"] = e.error_code
        return state
    state["credentials_stored"] = True
    state["testnet"] = manager.testnet
    state["source"] = manager.source
    state["connected"] = cached_connection(getattr(user, "id", None), manager) is not None
    return state


# ---------------------------------------------------------------------------
# Public (keyless) client
# ---------------------------------------------------------------------------

_public_clients: Dict[bool, Any] = {}
_public_lock = threading.Lock()


def public_testnet() -> bool:
    """Which environment public market data is read from."""
    return os.getenv('BINANCE_TESTNET', 'true').lower() == 'true'


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=6),
    retry=retry_if_exception_type((BinanceRequestException, RequestException, ConnectionError, TimeoutError)),
    reraise=True,
)
def _open_public(testnet: bool):
    return Client(testnet=testnet)


def _public_client_blocking(testnet: bool):
    assert_binance_enabled()
    client = _public_clients.get(testnet)
    if client is not None:
        return client
    with _public_lock:
        client = _public_clients.get(testnet)
        if client is None:
            try:
                client = _open_public(testnet)
            except (BinanceAPIException, BinanceRequestException, RequestException, ConnectionError, TimeoutError) as e:
                logger.warning("Public Binance client unavailable: %s", type(e).__name__)
                raise BinanceUnavailableError("Could not reach Binance. Try again shortly.")
            _public_clients[testnet] = client
    return client


def public_client_blocking(testnet: Optional[bool] = None):
    """`get_public_client` for code that is already on a worker thread."""
    return _public_client_blocking(public_testnet() if testnet is None else bool(testnet))


async def get_public_client(testnet: Optional[bool] = None):
    """A keyless client for public market data. Sends no API key and cannot
    reach any account."""
    return await run_sync(_public_client_blocking, public_testnet() if testnet is None else bool(testnet))


# ---------------------------------------------------------------------------
# Exchange info (symbol -> base/quote/filters)
# ---------------------------------------------------------------------------

_exchange_info: Dict[bool, Tuple[float, Dict[str, Dict[str, Any]]]] = {}
# The same download, kept as Binance sent it (what client.get_symbol_info returns).
_exchange_info_raw: Dict[bool, Dict[str, Dict[str, Any]]] = {}
# One download at a time per environment: exchangeInfo is several megabytes.
_exchange_info_locks: Dict[bool, threading.Lock] = {False: threading.Lock(), True: threading.Lock()}


def _index_exchange_info(info: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {
        s["symbol"]: {
            "symbol": s["symbol"],
            "base": s.get("baseAsset"),
            "quote": s.get("quoteAsset"),
            "status": s.get("status"),
            "filters": {
                f["filterType"]: {k: v for k, v in f.items() if k != "filterType"}
                for f in s.get("filters", [])
            },
        }
        for s in info.get("symbols", [])
    }


def load_exchange_symbols(client, testnet: bool, max_age: int = EXCHANGE_INFO_TTL_SECONDS) -> Dict[str, Dict[str, Any]]:
    """Symbol table for an environment, cached in-process. Blocking: call via run_sync."""
    testnet = bool(testnet)
    entry = _exchange_info.get(testnet)
    if entry and entry[0] > time.monotonic():
        return entry[1]
    with _exchange_info_locks[testnet]:
        entry = _exchange_info.get(testnet)
        if entry and entry[0] > time.monotonic():
            return entry[1]
        info = client.get_exchange_info()
        symbols = _index_exchange_info(info)
        _exchange_info_raw[testnet] = {s["symbol"]: s for s in info.get("symbols", [])}
        _exchange_info[testnet] = (time.monotonic() + max_age, symbols)
        return symbols


def cached_symbol_info(symbol: str) -> Optional[Dict[str, Any]]:
    """Look a symbol up in whatever exchange info is already cached (mainnet
    first). Never does I/O; returns None when nothing is cached for it."""
    for testnet in (False, True):
        entry = _exchange_info.get(testnet)
        if entry and symbol in entry[1]:
            return entry[1][symbol]
    return None


def get_symbol_info_cached(client, symbol: str, testnet: Optional[bool] = None) -> Optional[Dict[str, Any]]:
    """Drop-in for `client.get_symbol_info(symbol)` backed by the cached exchange info.

    python-binance's get_symbol_info downloads the whole exchangeInfo document
    on every call and picks one entry out of it; this returns that same entry
    (Binance's own dict, unmodified) from the table `load_exchange_symbols`
    keeps for an hour, or None for an unknown symbol. `testnet` says which
    environment `client` talks to (default: the public-data environment).
    Blocking on a cache miss: call via run_sync.
    """
    testnet = public_testnet() if testnet is None else bool(testnet)
    load_exchange_symbols(client, testnet)
    return _exchange_info_raw.get(testnet, {}).get((symbol or "").upper())
