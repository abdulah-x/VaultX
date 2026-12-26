"""Shared fixtures for the VaultX backend suite.

What this file guarantees, in the order it happens:

1. The suite only ever talks to a throwaway database and a non-zero Redis DB.
   Both come from TEST_DATABASE_URL / TEST_REDIS_URL; the application's own
   DATABASE_URL / REDIS_URL are overwritten from them before any application
   module is imported, and the run is refused when they look like the
   development ones.
2. Nothing from a developer's backend/.env reaches the tests: every setting
   that matters is set here, and credentials for outside services are blanked.
3. No test can reach the network. Sockets may only connect to the test
   database host, the test Redis host and loopback; anything else is refused
   and fails the test that tried.
4. The schema is built once per session by the real Alembic migrations.
5. Every test starts from empty tables, an empty Redis DB and clean in-process
   caches, so tests do not depend on each other or on their order.
"""
import os
import random
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
APP_DIR = BACKEND_DIR / "app"


# ── 1. Where the tests may run ──────────────────────────────────────────────

def _required_url(name: str) -> str:
    value = (os.environ.get(name) or "").strip()
    if not value:
        raise pytest.UsageError(
            f"{name} is not set. The suite needs its own PostgreSQL database and Redis DB; "
            "run it with backend/run_tests.sh, or set TEST_DATABASE_URL and TEST_REDIS_URL."
        )
    return value


TEST_DATABASE_URL = _required_url("TEST_DATABASE_URL")
TEST_REDIS_URL = _required_url("TEST_REDIS_URL")

_db_url = urlparse(TEST_DATABASE_URL)
TEST_DATABASE_NAME = _db_url.path.lstrip("/")
if not _db_url.scheme.startswith("postgresql") or "test" not in TEST_DATABASE_NAME.lower():
    raise pytest.UsageError(
        f"TEST_DATABASE_URL must name a PostgreSQL database with 'test' in its name "
        f"(got database '{TEST_DATABASE_NAME}'). Every table in it is emptied before each test."
    )

_redis_url = urlparse(TEST_REDIS_URL)
try:
    TEST_REDIS_DB = int(_redis_url.path.lstrip("/") or "0")
except ValueError:
    raise pytest.UsageError("TEST_REDIS_URL must end in a numeric DB index, e.g. redis://host:6379/15")
if TEST_REDIS_DB == 0:
    raise pytest.UsageError(
        "TEST_REDIS_URL must not use Redis DB 0 (the application's own). The test DB is "
        "flushed before each test; use another index, e.g. /15."
    )


# ── 2. Settings, fixed before the application is imported ───────────────────

ADMIN_EMAIL = "admin@example.com"
DEMO_EMAIL = "demo@vaultx.local"

_TEST_ENV = {
    "DATABASE_URL": TEST_DATABASE_URL,
    "REDIS_URL": TEST_REDIS_URL,
    # Throwaway values, meaningless outside this process.
    "SECRET_KEY": "tests-only-signing-key-0123456789abcdef0123456789abcdef",
    "ALLOW_INSECURE_SECRET": "false",
    "ALGORITHM": "HS256",
    "ACCESS_TOKEN_EXPIRE_MINUTES": "30",
    "REFRESH_TOKEN_EXPIRE_DAYS": "14",
    "SESSION_MAX_LIFETIME_DAYS": "90",
    "DEBUG": "false",
    "ENABLE_DOCS": "true",
    "HSTS_ENABLED": "false",
    "ADMIN_EMAILS": ADMIN_EMAIL,
    "GUEST_MODE_ENABLED": "true",
    "DEMO_USER_EMAIL": DEMO_EMAIL,
    "FRONTEND_URL": "http://localhost:3100",
    "ALLOWED_ORIGINS": '["http://localhost:3100"]',
    # No outside service is configured, so none can be called by accident.
    "SMTP_HOST": "",
    "SMTP_USERNAME": "",
    "SMTP_PASSWORD": "",
    "SMTP_FROM_EMAIL": "",
    "REQUIRE_EMAIL_VERIFICATION": "auto",
    "GEMINI_API_KEY": "",
    "GOOGLE_CLIENT_ID": "",
    "GOOGLE_CLIENT_SECRET": "",
    "BINANCE_API_KEY": "",
    "BINANCE_SECRET_KEY": "",
    "BINANCE_TESTNET": "true",
    "BINANCE_SINGLE_USER_MODE": "false",
    "EMERGENCY_DISABLE_BINANCE": "false",
    "MAINTENANCE_MODE": "false",
    "RUN_PRICE_INGESTION_IN_API": "false",
    # Rate limiting stays ON with the shipped budgets: each test starts with
    # empty counters, which is what keeps it from making tests flaky.
    "RATE_LIMIT_ENABLED": "true",
    "RATE_LIMIT_DEFAULT_PER_MINUTE": "600",
    "RATE_LIMIT_ANALYTICS_PER_MINUTE": "120",
    "RATE_LIMIT_HEAVY_PER_MINUTE": "30",
    "RATE_LIMIT_GUEST_PERCENT": "50",
    "RATE_LIMIT_MAX_CONCURRENT": "16",
    "RATE_LIMIT_ANALYTICS_MAX_CONCURRENT": "2",
    "RATE_LIMIT_HEAVY_MAX_CONCURRENT": "2",
    "RATE_LIMIT_QUEUE_SECONDS": "10",
    "MAX_REQUEST_BODY_BYTES": "1048576",
    "MAX_UPLOAD_BODY_BYTES": "10485760",
    # A small pool: the test database usually shares a server with others.
    "WEB_CONCURRENCY": "1",
    "DB_POOL_SIZE": "5",
    "DB_MAX_OVERFLOW": "5",
    "DB_POOL_TIMEOUT": "10",
    "DB_REQUEST_SLOTS": "",
    "DB_SLOT_TIMEOUT": "30",
}
os.environ.update(_TEST_ENV)
# Tuning knobs that modules read straight from the environment at import: the
# tests assume the shipped defaults, whatever the container was started with.
for _name in [n for n in os.environ if n.startswith(("AUTO_SYNC_", "LEDGER_", "TRANSFERS_SYNC_", "TRADE_IMPORT_"))]:
    del os.environ[_name]

# Encrypts stored exchange credentials. Generated per run: nothing to leak.
from cryptography.fernet import Fernet  # noqa: E402

os.environ["CREDENTIAL_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ.pop("CREDENTIAL_ENCRYPTION_KEY_PREVIOUS", None)

# The application calls load_dotenv() at import to pull backend/.env into the
# environment. In a test run that file is somebody's development configuration
# (real keys included), so the call is made a no-op here, before the import.
import dotenv  # noqa: E402

dotenv.load_dotenv = lambda *args, **kwargs: False

if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


# ── 3. No network ───────────────────────────────────────────────────────────

class NetworkBlocked(OSError):
    """A test (or the code under test) tried to open a connection it may not."""


_real_getaddrinfo = socket.getaddrinfo
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex

_ALLOWED_NAMES = {"localhost", _db_url.hostname, _redis_url.hostname} - {None}
_ALLOWED_ADDRESSES = {"127.0.0.1", "::1"}
for _name in list(_ALLOWED_NAMES):
    try:
        for _info in _real_getaddrinfo(_name, None):
            _ALLOWED_ADDRESSES.add(_info[4][0])
    except OSError:
        pass

blocked_network_attempts = []


def _is_allowed(host) -> bool:
    return str(host) in _ALLOWED_ADDRESSES or str(host) in _ALLOWED_NAMES


def _guarded_getaddrinfo(host, *args, **kwargs):
    if host is not None and not _is_allowed(host.decode() if isinstance(host, bytes) else host):
        blocked_network_attempts.append(f"DNS lookup of {host!r}")
        raise socket.gaierror(socket.EAI_NONAME, f"network access is blocked in tests ({host!r})")
    return _real_getaddrinfo(host, *args, **kwargs)


def _check_address(sock, address) -> None:
    if sock.family in (socket.AF_INET, socket.AF_INET6) and not _is_allowed(address[0]):
        blocked_network_attempts.append(f"connection to {address[0]}:{address[1]}")
        raise NetworkBlocked(f"network access is blocked in tests ({address[0]}:{address[1]})")


def _guarded_connect(self, address):
    _check_address(self, address)
    return _real_connect(self, address)


def _guarded_connect_ex(self, address):
    _check_address(self, address)
    return _real_connect_ex(self, address)


socket.getaddrinfo = _guarded_getaddrinfo
socket.socket.connect = _guarded_connect
socket.socket.connect_ex = _guarded_connect_ex


# ── The application, imported only now ──────────────────────────────────────

from sqlalchemy import text  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

import main as app_main  # noqa: E402
from core import auth as core_auth  # noqa: E402
from core import cache as core_cache  # noqa: E402
from core import dependencies as core_dependencies  # noqa: E402
from core.config import settings  # noqa: E402
from core.redis_client import redis_client  # noqa: E402
from database.connection import Base, SessionLocal, engine, health_engine  # noqa: E402
from services import email_service as email_module  # noqa: E402

from tests import support  # noqa: E402

# bcrypt at its production cost is ~0.25 s per hash, and nearly every test
# signs someone in. Four rounds is the library minimum; the algorithm and every
# code path stay the same.
core_auth.pwd_context.update(bcrypt__rounds=4)


class _InlineExecutor:
    """Runs "background" email work at once, in the calling thread.

    Tests then see its effects (a code stored, a message handed to the fake
    mailer) as soon as the request returns, and nothing is still holding a
    database connection when the next test empties the tables.
    """

    def submit(self, fn, *args, **kwargs):
        fn(*args, **kwargs)


email_module._background = _InlineExecutor()


# ── Test order ──────────────────────────────────────────────────────────────
# Tests must not depend on each other. `--order reverse` and `--order random`
# (optionally `--order-seed N` to repeat a run) are there to prove it.

def pytest_addoption(parser):
    parser.addoption("--order", choices=("reverse", "random"), default=None,
                     help="run the collected tests in reverse or in random order")
    parser.addoption("--order-seed", type=int, default=None,
                     help="seed for --order random (printed in the header)")


def pytest_configure(config):
    if config.getoption("--order") == "random" and config.getoption("--order-seed") is None:
        config.option.order_seed = random.SystemRandom().randrange(1_000_000)


def pytest_terminal_summary(terminalreporter, config):
    # At the end, so that it is there with -q and right next to any failure.
    if config.getoption("--order") == "random":
        terminalreporter.write_line(f"test order: random, repeat with --order random --order-seed {config.getoption('--order-seed')}")
    elif config.getoption("--order") == "reverse":
        terminalreporter.write_line("test order: reversed")


def pytest_collection_modifyitems(config, items):
    order = config.getoption("--order")
    if order == "reverse":
        items.reverse()
    elif order == "random":
        random.Random(config.getoption("--order-seed")).shuffle(items)


# ── 4. Schema ───────────────────────────────────────────────────────────────

def run_alembic(*args: str, database_url: str = TEST_DATABASE_URL) -> subprocess.CompletedProcess:
    """Run the project's Alembic exactly as the entrypoint and CI do."""
    env = dict(os.environ, DATABASE_URL=database_url, PYTHONPATH=str(APP_DIR))
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(BACKEND_DIR), env=env, capture_output=True, text=True, timeout=300,
    )


@pytest.fixture(scope="session", autouse=True)
def _schema():
    """Bring the test database to head with the real migrations, once."""
    result = run_alembic("upgrade", "head")
    if result.returncode != 0:
        pytest.exit(
            "alembic upgrade head failed on the test database:\n" + result.stdout + result.stderr,
            returncode=3,
        )
    with engine.connect() as connection:
        database = connection.execute(text("SELECT current_database()")).scalar()
    assert database == TEST_DATABASE_NAME, f"connected to {database!r}, not the test database"
    yield
    engine.dispose()
    health_engine.dispose()


_TABLES = ", ".join(f'"{table.name}"' for table in Base.metadata.sorted_tables)


def _empty_database() -> None:
    with engine.begin() as connection:
        # A leftover open transaction from a test would otherwise hang the run.
        connection.execute(text("SET LOCAL lock_timeout = '15s'"))
        connection.execute(text(f"TRUNCATE TABLE {_TABLES} RESTART IDENTITY CASCADE"))


def _empty_redis() -> None:
    client = redis_client._client()
    db_index = client.connection_pool.connection_kwargs.get("db")
    assert db_index == TEST_REDIS_DB and db_index != 0, "refusing to flush: not the test Redis DB"
    client.flushdb()


def _reset_process_state() -> None:
    """In-process state that outlives a request."""
    core_dependencies._caller_cache.clear()
    core_dependencies._in_flight._in_use.clear()
    core_dependencies._in_flight._waiting.clear()
    for limiter in core_dependencies._policy_in_flight.values():
        limiter._in_use.clear()
        limiter._waiting.clear()
    core_cache._pending_bumps.clear()
    core_cache._guard.update(checked=float("-inf"), writable=True, fraction=None)
    redis_client._memory_counters.clear()
    app_main._health_cache.update(expires=0.0, value=None)
    try:
        from services.binance import client as binance_client
        binance_client._client_cache.clear()
        binance_client._connect_locks.clear()
        binance_client.set_connection_wrapper(None)
        binance_client._public_clients.clear()
        binance_client._exchange_info.clear()
        binance_client._exchange_info_raw.clear()
    except Exception:
        pass
    try:
        from api import market_data
        market_data._market_cache.clear()
    except Exception:
        pass


# ── 5. Per-test isolation ───────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolation(_schema):
    _empty_database()
    _empty_redis()
    _reset_process_state()
    support.reset_counter()
    blocked_network_attempts.clear()
    yield
    if blocked_network_attempts:
        attempts = ", ".join(blocked_network_attempts)
        blocked_network_attempts.clear()
        pytest.fail(f"the test tried to use the network: {attempts}")


@pytest.fixture(scope="session")
def _client(_schema):
    # One client (one event loop, one lifespan) for the whole session.
    with TestClient(app_main.app, base_url="http://testserver") as test_client:
        yield test_client


@pytest.fixture
def client(_client, _isolation):
    _client.cookies.clear()
    return _client


@pytest.fixture
def db(_isolation):
    """A plain session for arranging data and checking what a request wrote."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


@pytest.fixture
def redis(_isolation):
    """The raw client on the test Redis DB."""
    return redis_client._client()


# ── Users ───────────────────────────────────────────────────────────────────

@pytest.fixture(scope="session")
def _password_hash():
    return core_auth.auth_manager.get_password_hash(support.PASSWORD)


@pytest.fixture
def make_user(db, _password_hash):
    """Insert a verified user directly (no HTTP, no bcrypt per call).

    Returns a `support.Account` with `.headers` for an access token that
    belongs to no session. Use `support.register` / `support.login` when the
    test is about the sign-in flow itself.
    """
    def _make(**overrides) -> support.Account:
        return support.insert_user(db, _password_hash, **overrides)

    return _make


@pytest.fixture
def user(make_user):
    return make_user()


@pytest.fixture
def other_user(make_user):
    return make_user()


@pytest.fixture
def admin(make_user):
    return make_user(email=ADMIN_EMAIL, username="admin")


@pytest.fixture
def demo_user(make_user):
    """The shared account every guest token points at."""
    return make_user(email=DEMO_EMAIL, username="demo")


@pytest.fixture
def guest_headers(client, demo_user):
    response = client.post("/api/auth/guest")
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


# ── Binance ─────────────────────────────────────────────────────────────────

class _Exchange:
    """The fake Binance behind the `exchange` fixture: API key -> account."""

    def __init__(self, db):
        self._db = db
        self.accounts = {}

    def connect(self, account, fake=None, *, testnet=False, auto_sync=True, **user_columns):
        """Store Binance credentials for `account` (as POST /api/binance/connect
        would) that open `fake`. Returns the fake.

        Automatic sync is opt-in, and most tests that connect an account are
        about a user who opted in, so this also switches it on; pass
        `auto_sync=False` for an account exactly as the connect route leaves it."""
        from core.crypto import encrypt_secret
        from database.models import User
        from tests.fake_binance import FakeBinance

        fake = fake if fake is not None else FakeBinance()
        api_key = f"test-api-key-of-user-{account.id}"
        self.accounts[api_key] = fake
        self._db.query(User).filter(User.id == account.id).update({
            "encrypted_api_key": encrypt_secret(api_key),
            "encrypted_api_secret": encrypt_secret(f"test-api-secret-of-user-{account.id}"),
            "binance_testnet": testnet, "auto_sync_enabled": auto_sync, **user_columns,
        })
        self._db.commit()
        return fake


@pytest.fixture
def exchange(monkeypatch, db):
    """Binance, faked at the one place the application opens a client.

    `exchange.connect(account, FakeBinance(...))` gives an account stored
    credentials; `exchange.accounts[api_key] = FakeBinance(...)` makes a key
    exist for a test that connects through the API. Any other key is refused
    the way Binance refuses an unknown key.
    """
    from services.binance.client import BinanceClientManager
    from tests.fake_binance import binance_error

    fake_exchange = _Exchange(db)

    def open_client(manager):
        fake = fake_exchange.accounts.get(manager.api_key)
        if fake is None:
            raise binance_error(-2015, "Invalid API-key, IP, or permissions for action.", status=401)
        fake.ping()  # constructing the real client pings
        return fake, fake.get_account()

    monkeypatch.setattr(BinanceClientManager, "_open", open_client)
    return fake_exchange


# ── Email ───────────────────────────────────────────────────────────────────

@pytest.fixture
def outbox(monkeypatch):
    """Capture every message the email service would hand to SMTP.

    Each entry is a dict: to, kind, secret (the code or link), subject.
    """
    sent = []

    def deliver(message, recipient_email, secret_label, secret):
        sent.append({
            "to": recipient_email, "kind": secret_label, "secret": secret,
            "subject": str(message["Subject"]),
        })
        return True

    monkeypatch.setattr(email_module.email_service, "_deliver", deliver)
    return sent


@pytest.fixture
def smtp_configured(monkeypatch, outbox):
    """Make the server believe it can send email (so it verifies addresses).

    Delivery itself is the `outbox` fake: nothing is sent anywhere.
    """
    service = email_module.email_service
    monkeypatch.setattr(service, "smtp_server", "smtp.invalid")
    monkeypatch.setattr(service, "smtp_username", "mailer")
    monkeypatch.setattr(service, "sender_password", "not-a-real-password")
    monkeypatch.setattr(service, "sender_email", "no-reply@example.com")
    assert service.configured
    return outbox


@pytest.fixture
def app_settings(monkeypatch):
    """Change application settings for one test: `app_settings(name=value, ...)`."""
    def _set(**values):
        for name, value in values.items():
            assert hasattr(settings, name), f"unknown setting {name}"
            monkeypatch.setattr(settings, name, value)

    return _set


# ── Binance public candles ──────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def candles(_isolation):
    """Binance's public daily candles, faked for every test.

    Writes and imports fetch the daily closing prices a history needs through
    the keyless market-data client (services/binance/daily_closes.py). This
    puts a `FakeCandles` in its place, with no pairs at all unless a test adds
    some (`candles.add("BNBUSDT", day, ["300", "310"])`): by default every
    asset is "not listed", nothing is stored and nothing reaches the network.
    """
    from services.binance import client as binance_client
    from tests.fake_binance import FakeCandles

    fake = FakeCandles()
    binance_client._public_clients[False] = fake
    yield fake
    binance_client._public_clients.pop(False, None)
