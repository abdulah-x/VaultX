"""Refuse to serve other people with development settings.

docker-compose.yml works out of the box because every setting has a default,
and the defaults for the database and Redis passwords are published in this
repository. That is fine while the stack is reachable from this computer only,
and it is not on a server. `check_deployment` is called once at start-up by the
API and by the worker: on a deployment other people can reach it stops the
process for a setting that gives the data away, and logs a warning for the
ones that merely weaken it. On a developer's machine it does nothing.
"""
import ipaddress
import logging
import os
from typing import List, Tuple
from urllib.parse import unquote, urlsplit

from core.config import settings

logger = logging.getLogger(__name__)

# The passwords in docker-compose.yml and the .env.example files.
PUBLISHED_PASSWORDS = frozenset({"crypto_password", "changeme_dev_redis_password"})


def _is_this_computer(host: str) -> bool:
    host = (host or "").strip().strip("[]").lower()
    if not host or host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _host_of(url: str) -> str:
    """The host in FRONTEND_URL, which people also write without a scheme."""
    url = (url or "").strip()
    try:
        return urlsplit(url if "://" in url else f"//{url}").hostname or ""
    except ValueError:
        return url


def is_reachable_by_others() -> bool:
    """True when the API port is published beyond this computer, or the site has a real address."""
    return not (_is_this_computer(os.getenv("API_BIND", "")) and _is_this_computer(_host_of(settings.frontend_url)))


def _password_of(url: str) -> str:
    try:
        return unquote(urlsplit(url or "").password or "")
    except ValueError:
        return ""


def deployment_problems() -> Tuple[List[str], List[str]]:
    """(what must be fixed before serving others, what should be)."""
    refuse: List[str] = []
    warn: List[str] = []

    if _password_of(os.getenv("DATABASE_URL", "")) in PUBLISHED_PASSWORDS:
        refuse.append(
            "The database password is the published default. Set POSTGRES_PASSWORD in the root .env. A database "
            "that already exists keeps its old password until you also run ALTER USER ... PASSWORD in it."
        )
    redis_password = _password_of(settings.redis_url)
    if redis_password in PUBLISHED_PASSWORDS:
        refuse.append("The Redis password is the published default. Set REDIS_PASSWORD in the root .env.")
    elif not redis_password:
        warn.append("Redis has no password.")
    if settings.debug:
        refuse.append("DEBUG is on: errors show source code and sign-in codes are written to the log. Set DEBUG=false.")
    if (os.getenv("BINANCE_SINGLE_USER_MODE") or "").strip().lower() == "true":
        refuse.append(
            "BINANCE_SINGLE_USER_MODE is on: everyone who signs up would see the server's own Binance account."
        )
    if "*" in settings.allowed_origins:
        refuse.append("ALLOWED_ORIGINS allows every website. List the address of the frontend instead.")

    if not (settings.frontend_url or "").strip().lower().startswith("https://"):
        warn.append("FRONTEND_URL is not https: passwords and tokens would travel unencrypted.")
    if settings.enable_docs:
        warn.append("The interactive API documentation is public. Set ENABLE_DOCS=false to hide it.")
    if not (settings.credential_encryption_key or "").strip():
        warn.append("CREDENTIAL_ENCRYPTION_KEY is not set: Binance keys cannot be stored.")
    return refuse, warn


def check_deployment() -> None:
    """Raise RuntimeError if this deployment must not serve other people as configured."""
    if not is_reachable_by_others():
        return
    refuse, warn = deployment_problems()
    for message in warn:
        logger.warning("Deployment: %s", message)
    if refuse:
        raise RuntimeError(
            "VaultX is set up to be reached from other computers (API_BIND or FRONTEND_URL), "
            "but not safely:\n  - " + "\n  - ".join(refuse)
        )


if __name__ == "__main__":  # entrypoint.sh, before the migrations
    if is_reachable_by_others():
        problems, _ = deployment_problems()
        if problems:
            raise SystemExit("✗ VaultX can be reached from other computers, but not safely:\n  - " + "\n  - ".join(problems))
