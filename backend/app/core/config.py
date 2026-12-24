from pydantic_settings import BaseSettings
from typing import Optional, List
import os

# Sentinel: the insecure default secret shipped with the repo. If this value is
# still in use outside of DEBUG mode we refuse to start (see below).
DEFAULT_INSECURE_SECRET = "your-super-secret-key-change-this-in-production"

class Settings(BaseSettings):
    # App Configuration
    app_name: str = "VaultX API"
    version: str = "1.0.0"
    debug: bool = True
    
    # Server Configuration
    host: str = "127.0.0.1"
    port: int = 8000
    
    # Database Configuration
    database_url: str = "sqlite:///./crypto_portfolio.db"
    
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

    # Binance API Configuration
    binance_api_key: Optional[str] = None
    binance_secret_key: Optional[str] = None
    binance_testnet: bool = True

    # Encrypts per-user Binance API credentials at rest (core/crypto.py).
    # Separate from secret_key on purpose: rotating the JWT key only ends live
    # sessions, but rotating this one makes stored credentials unreadable.
    credential_encryption_key: Optional[str] = None
    
    # Redis Configuration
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

    # Google OAuth
    google_client_id: Optional[str] = None
    google_client_secret: Optional[str] = None
    google_redirect_uri: Optional[str] = None

    # Google Gemini (LLM Portfolio Advisor) - server-side only, never exposed to the frontend
    gemini_api_key: Optional[str] = None

    # Security Settings
    enable_api_encryption: bool = True
    allowed_ips: str = "localhost,127.0.0.1"
    
    # Rate Limiting
    api_rate_limit_per_minute: int = 60
    binance_rate_limit_per_minute: int = 1000
    
    # Emergency Controls
    emergency_disable_binance: bool = False
    maintenance_mode: bool = False
    
    # CORS Configuration
    allowed_origins: list = ["http://localhost:3100", "http://127.0.0.1:3100"]

    @property
    def admin_email_list(self) -> List[str]:
        """Normalized, lower-cased list of admin emails."""
        return [e.strip().lower() for e in self.admin_emails.split(",") if e.strip()]

    class Config:
        env_file = ".env"
        case_sensitive = False
        # backend/.env is shared with the entrypoint and compose, so it holds
        # keys that are not settings here (ALLOW_INSECURE_SECRET,
        # WEB_CONCURRENCY, FORWARDED_ALLOW_IPS, ...). The default for a dotenv
        # file is "forbid", which turns any such key into an import-time crash.
        extra = "ignore"

settings = Settings()

# Fail fast on the shipped insecure secret, regardless of DEBUG. DEBUG defaults to
# true in docker-compose.yml/.env.example, so gating this on DEBUG=false would make
# it dead code in the exact configuration this repo ships — JWTs would be silently
# signed with a public, repo-visible constant. An explicit opt-in is required to
# run with the default secret at all (e.g. quick local experimentation).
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