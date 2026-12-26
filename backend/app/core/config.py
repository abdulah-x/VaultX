from pydantic_settings import BaseSettings
from typing import Optional, List
import os

# Sentinel: the insecure default secret shipped with the repo. If this value is
# still in use we refuse to start (see below).
DEFAULT_INSECURE_SECRET = "your-super-secret-key-change-this-in-production"

class Settings(BaseSettings):
    """Settings read from the environment, then from backend/.env.

    Not everything configurable lives here. A few values are read straight
    from the environment by the module that uses them, because that module is
    also imported by processes that must not need the rest of this file
    (Alembic, the pipeline services): DATABASE_URL and the DB_POOL_* numbers
    (database/connection.py), CREDENTIAL_ENCRYPTION_KEY (core/crypto.py),
    BINANCE_* (services/binance/client.py), PRICE_TICKS_* / PIPELINE_*
    (core/redis_streams.py), STREAM_WRITER_* (data_pipeline/stream_writer.py).
    backend/.env.example lists all of them.
    """

    # App Configuration
    app_name: str = "VaultX API"
    version: str = "1.0.0"
    # DEBUG=true makes unhandled errors return a traceback page (and the
    # exception class name in JSON errors), turns on uvicorn's reloader when
    # the app is started with `python app/main.py`, and is reported by
    # /api/info. Never enable it on a deployment other people can reach.
    debug: bool = False

    # Server Configuration (used only by `python app/main.py`; under Docker the
    # entrypoint passes host and port to uvicorn itself)
    host: str = "127.0.0.1"
    port: int = 8000

    # Security Configuration
    secret_key: str = DEFAULT_INSECURE_SECRET
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 30

    # Comma-separated list of emails allowed to hit privileged (admin) routes,
    # e.g. database backup/restore. Empty by default = nobody has access.
    admin_emails: str = ""

    # Guest ("try it out") mode. Every guest shares the single seeded demo
    # account below and gets a short-lived, read-only token. Set
    # GUEST_MODE_ENABLED=false to turn the landing-page demo off entirely.
    guest_mode_enabled: bool = True
    demo_user_email: str = "demo@vaultx.local"

    # Binance API Configuration (public market data; read from the environment
    # by services/binance/client.py)
    binance_api_key: Optional[str] = None
    binance_secret_key: Optional[str] = None
    binance_testnet: bool = True

    # Encrypts per-user Binance API credentials at rest (core/crypto.py).
    # Separate from secret_key on purpose: rotating the JWT key only ends live
    # sessions, but rotating this one makes stored credentials unreadable.
    credential_encryption_key: Optional[str] = None

    # Redis: token revocation, OTP codes, rate limits, caches, the price stream.
    redis_url: str = "redis://localhost:6379/0"

    # Email Configuration (for OTP)
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_username: Optional[str] = None
    smtp_password: Optional[str] = None  # Use App Password for Gmail
    smtp_from_email: Optional[str] = None
    smtp_from_name: str = "VaultX Crypto Portfolio"

    # Public URL of the frontend, used to build links in emails
    # (password reset, verification, etc.). Keep in sync with the port the
    # frontend is actually served on (3100 under Docker Compose).
    frontend_url: str = "http://localhost:3100"

    # Google sign-in. The frontend obtains an ID token and posts it to
    # /auth/google/login; there is no server-side redirect step.
    google_client_id: Optional[str] = None
    google_client_secret: Optional[str] = None

    # Google Gemini (LLM Portfolio Advisor) - server-side only, never exposed to the frontend
    gemini_api_key: Optional[str] = None

    # Emergency Controls. services/binance/client.py reads these from the
    # environment (true forces the switch on); the switches that can be
    # flipped at runtime live in Redis.
    emergency_disable_binance: bool = False
    maintenance_mode: bool = False

    # CORS Configuration
    allowed_origins: list = ["http://localhost:3100", "http://127.0.0.1:3100"]

    # ---- Interactive API docs -------------------------------------------
    # /docs, /redoc and /openapi.json. On by default (the README points at
    # /docs); set ENABLE_DOCS=false on a public deployment to stop publishing
    # the full route list and schemas.
    enable_docs: bool = True

    # ---- Request hardening ----------------------------------------------
    # Largest request body accepted (413 above it). Every body the API takes
    # today is a small JSON document.
    max_request_body_bytes: int = 1_048_576
    # The same cap for the paths listed in LARGE_BODY_PREFIXES (main.py), for
    # routes that take a file.
    max_upload_body_bytes: int = 10_485_760
    # Send Strict-Transport-Security. Only when every client reaches the API
    # over HTTPS (a TLS-terminating proxy in front): the header tells browsers
    # to refuse plain HTTP for this host for HSTS_MAX_AGE_SECONDS.
    hsts_enabled: bool = False
    hsts_max_age_seconds: int = 31_536_000

    # ---- Rate limiting (core/dependencies.py, applied in main.py) --------
    # Requests per minute for one signed-in user (or one client IP when there
    # is no valid token), per class of route:
    #   default    everything not named below
    #   analytics  P&L and trade analytics (CPU-bound on a cache miss)
    #   heavy      exports, portfolio optimisation, DCA backtests
    # A dashboard (a burst of about ten parallel calls every few seconds plus
    # price polling) stays far below these.
    rate_limit_enabled: bool = True
    rate_limit_default_per_minute: int = 600
    rate_limit_analytics_per_minute: int = 120
    rate_limit_heavy_per_minute: int = 30
    # Guests all share the demo user, so they are counted per client IP, at
    # this percentage of the budgets above.
    rate_limit_guest_percent: int = 50
    # Requests one user (or guest IP) may have in flight at once, per worker
    # process. Across all limited routes the extras are refused at once. On
    # the analytics and heavy classes (CPU-bound work, which slows every other
    # request while it runs) the extras wait their turn on the event loop for
    # up to RATE_LIMIT_QUEUE_SECONDS, so a page that fires several such calls
    # together still loads; at most four times the cap may wait. The caps are
    # low because this work holds the interpreter lock: running more of one
    # caller's requests at once does not finish them sooner, it only delays
    # everyone else's.
    rate_limit_max_concurrent: int = 16
    rate_limit_analytics_max_concurrent: int = 2
    rate_limit_heavy_max_concurrent: int = 2
    rate_limit_queue_seconds: float = 10.0

    # ---- Cache guard (core/cache.py) --------------------------------------
    # Caches share Redis with token revocation, OTP codes and rate limits, and
    # that Redis refuses writes when full. Caching stops while Redis is above
    # this fraction of its maxmemory, so caches can never be what fills it.
    cache_max_memory_fraction: float = 0.8
    # How often (seconds, per process) Redis memory use is looked up.
    cache_memory_check_seconds: float = 5.0
    # A single cached value larger than this is not stored.
    cache_max_value_bytes: int = 1_048_576
    # No cache entry may live longer than this.
    cache_max_ttl_seconds: int = 86_400

    # ---- Threads ------------------------------------------------------------
    # Worker threads per process for blocking handlers and dependencies. The
    # database pool does not have to match it: requests are admitted to the
    # database by slot (DB_REQUEST_SLOTS, database/connection.py), so a thread
    # never waits for a connection.
    api_threadpool_size: int = 40

    @property
    def admin_email_list(self) -> List[str]:
        """Normalized, lower-cased list of admin emails."""
        return [e.strip().lower() for e in self.admin_emails.split(",") if e.strip()]

    class Config:
        env_file = ".env"
        case_sensitive = False
        # backend/.env is shared with the entrypoint and compose, so it holds
        # keys that are not settings here (ALLOW_INSECURE_SECRET,
        # WEB_CONCURRENCY, FORWARDED_ALLOW_IPS, DATABASE_URL, ...). The default
        # for a dotenv file is "forbid", which turns any such key into an
        # import-time crash.
        extra = "ignore"

settings = Settings()

# Fail fast on the shipped insecure secret, regardless of DEBUG: gating this on
# DEBUG would let a debug deployment sign JWTs with a public, repo-visible
# constant. An explicit opt-in is required to run with the default secret at
# all (e.g. quick local experimentation).
_MIN_SECRET_LENGTH = 32

if os.getenv("ALLOW_INSECURE_SECRET", "").lower() != "true":
    if settings.secret_key == DEFAULT_INSECURE_SECRET:
        raise RuntimeError(
            "SECRET_KEY is still set to the insecure default. Set a strong SECRET_KEY "
            "environment variable, or set ALLOW_INSECURE_SECRET=true to explicitly opt "
            "into running with it (not recommended outside throwaway local testing)."
        )
    # An empty or short key used to slip straight through: the check above only
    # compared against the shipped constant, so `SECRET_KEY=` (which is what an
    # unset variable referenced in docker-compose substitutes to) was accepted
    # and every JWT was signed with an empty string.
    if len(settings.secret_key.strip()) < _MIN_SECRET_LENGTH:
        raise RuntimeError(
            f"SECRET_KEY must be at least {_MIN_SECRET_LENGTH} characters "
            f"(got {len(settings.secret_key.strip())}). An empty value usually means an "
            "environment variable was referenced but never defined. Generate one with: "
            "python -c \"import secrets; print(secrets.token_urlsafe(48))\""
        )
