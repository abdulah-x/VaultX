#!/usr/bin/env python3
"""
Shared field validators and request-input normalizers, reused across
auth/registration/password-reset request models so the rules can't drift
between endpoints.
"""
import ipaddress
import re
import unicodedata
from typing import Optional

try:
    from zoneinfo import available_timezones
    _TIMEZONES = frozenset(available_timezones())
except Exception:  # no tz database on this host
    _TIMEZONES = frozenset()

# bcrypt only reads the first 72 bytes of its input. Accepting a longer
# password would silently make every character past that point meaningless.
MAX_PASSWORD_BYTES = 72

# Column widths in database/models.py (users table).
MAX_USERNAME_LENGTH = 50
MAX_EMAIL_LENGTH = 100
MAX_NAME_LENGTH = 50
MAX_TIMEZONE_LENGTH = 50

# What a caller may send in a login/identifier field before any lookup: long
# enough for any stored email, short enough to be safe in logs and audit rows.
MAX_IDENTIFIER_LENGTH = 254
MAX_LOGIN_PASSWORD_LENGTH = 1024

UNKNOWN_IP = "unknown"
_MAX_IP_LENGTH = 45  # audit_logs.ip_address / user_sessions.ip_address

_USERNAME_RE = re.compile(r'[A-Za-z0-9._]+')
_CURRENCY_RE = re.compile(r'[A-Z]{3,10}')


def has_control_chars(value: str) -> bool:
    """True if the string holds a NUL or any other control character.

    PostgreSQL rejects NUL in text outright, and the rest (newlines, escapes)
    have no business in a name, username or password.
    """
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def strip_control_chars(value: str) -> str:
    """Replace control characters with spaces (for text we log, not validate)."""
    return "".join(" " if unicodedata.category(ch) == "Cc" else ch for ch in value)


# Passwords that satisfy the policy below and are on every attacker's first
# page. Compared without regard to case.
COMMON_PASSWORDS = frozenset("""
    password1 password12 password123 password1234 password01 password2 passw0rd passw0rd1 p@ssw0rd p@ssw0rd1
    p@ssword1 p@ssword123 pa55word pa55w0rd password1! password123! qwerty12 qwerty123 qwerty1234 qwertyuiop1
    1q2w3e4r 1q2w3e4r5t 1qaz2wsx zaq12wsx q1w2e3r4 q1w2e3r4t5 abc12345 abcd1234 abcd12345 a1b2c3d4 aa123456
    aa12345678 a1234567 a12345678 abc123456 asdf1234 welcome1 welcome12 welcome123 welcome1! admin123 admin1234
    admin12345 administrator1 letmein1 letmein123 iloveyou1 iloveyou2 iloveyou123 sunshine1 princess1 football1
    baseball1 superman1 batman123 dragon123 monkey123 master123 shadow123 michael1 charlie1 jordan23 trustno1
    changeme1 changeme123 secret123 test1234 test12345 testing123 temp1234 hello123 hello1234 summer2024
    summer2025 summer2026 winter2024 winter2025 winter2026 spring2025 spring2026 autumn2025 autumn2026
    bitcoin1 bitcoin123 ethereum1 crypto123 binance1 binance123 vaultx123 vaultx1234
""".split())


def validate_password_strength(v: str) -> str:
    """Password policy: 8+ chars, at most 72 bytes, one upper/lower/digit, not a well-known one."""
    if len(v) < 8:
        raise ValueError('Password must be at least 8 characters long')
    if len(v.encode('utf-8')) > MAX_PASSWORD_BYTES:
        raise ValueError(f'Password must be at most {MAX_PASSWORD_BYTES} bytes long')
    if has_control_chars(v):
        raise ValueError('Password must not contain control characters')
    if not re.search(r'[A-Z]', v):
        raise ValueError('Password must contain at least one uppercase letter')
    if not re.search(r'[a-z]', v):
        raise ValueError('Password must contain at least one lowercase letter')
    if not re.search(r'\d', v):
        raise ValueError('Password must contain at least one digit')
    if v.lower() in COMMON_PASSWORDS:
        raise ValueError('This password is too common. Please choose another one')
    return v


def validate_username(v: str) -> str:
    """Usernames: 3-50 of letters, digits, dot, underscore; at least one alphanumeric.

    `@` is excluded on purpose: login treats an identifier containing `@` as an
    email address, so a username shaped like one could shadow its owner's login.
    """
    if len(v) < 3 or len(v) > MAX_USERNAME_LENGTH:
        raise ValueError('Username must be between 3 and 50 characters')
    if not _USERNAME_RE.fullmatch(v):
        raise ValueError('Username can only contain letters, numbers, underscores and dots')
    if not any(ch.isalnum() for ch in v):
        raise ValueError('Username must contain at least one letter or number')
    return v


def normalize_email(v: str) -> str:
    """Canonical form used for every email write and lookup: trimmed, lower-case."""
    v = str(v).strip().lower()
    if has_control_chars(v):
        raise ValueError('Email must not contain control characters')
    if len(v) > MAX_EMAIL_LENGTH:
        raise ValueError(f'Email must be at most {MAX_EMAIL_LENGTH} characters')
    return v


def validate_login_identifier(v: str) -> str:
    """A username or email typed into a login form."""
    v = v.strip()
    if not v or len(v) > MAX_IDENTIFIER_LENGTH:
        raise ValueError('Username or email must be between 1 and 254 characters')
    if has_control_chars(v):
        raise ValueError('Username or email must not contain control characters')
    return v


def validate_person_name(v: Optional[str]) -> Optional[str]:
    """First/last name: trimmed, no control characters, fits the column."""
    if v is None:
        return None
    v = v.strip()
    if has_control_chars(v):
        raise ValueError('Name must not contain control characters')
    if len(v) > MAX_NAME_LENGTH:
        raise ValueError(f'Name must be at most {MAX_NAME_LENGTH} characters')
    return v or None


def validate_timezone(v: Optional[str]) -> Optional[str]:
    """An IANA timezone name known to this host's tz database."""
    if v is None:
        return None
    v = v.strip()
    if not v or len(v) > MAX_TIMEZONE_LENGTH or has_control_chars(v):
        raise ValueError('Invalid timezone')
    if _TIMEZONES and v not in _TIMEZONES:
        raise ValueError('Unknown timezone. Use an IANA name such as "UTC" or "Europe/London"')
    return v


def validate_currency(v: Optional[str]) -> Optional[str]:
    """A currency/asset code: 3-10 letters, stored upper-case."""
    if v is None:
        return None
    v = v.strip().upper()
    if not _CURRENCY_RE.fullmatch(v):
        raise ValueError('Currency must be 3 to 10 letters, e.g. "USD"')
    return v


def normalize_ip(value: Optional[str]) -> str:
    """A canonical IP address, or "unknown" for anything that is not one.

    The peer address can be whatever a forwarding proxy was told (it comes from
    X-Forwarded-For when proxy headers are trusted), so it is parsed before it
    is used in a Redis key or stored in a String(45) column. IPv4-mapped IPv6
    is folded to IPv4 and zone ids are dropped, so one client cannot present
    itself under several spellings to multiply a per-IP limit.
    """
    if not value or not isinstance(value, str) or len(value) > _MAX_IP_LENGTH:
        return UNKNOWN_IP
    try:
        ip = ipaddress.ip_address(value.strip().split("%", 1)[0])
    except ValueError:
        return UNKNOWN_IP
    mapped = getattr(ip, "ipv4_mapped", None)
    return str(mapped or ip)


def network_of(ip: Optional[str]) -> str:
    """The unit per-IP limits count: what one client cannot step out of by itself.

    An IPv4 address is itself. An IPv6 client is handed a whole /64 and changes
    the low 64 bits freely, so its /64 stands for it. Takes the result of
    normalize_ip; audit rows keep the full address.
    """
    ip = normalize_ip(ip)
    if ":" not in ip:
        return ip
    return str(ipaddress.ip_network(f"{ip}/64", strict=False))


def get_client_ip(request) -> str:
    """Validated client IP for a Starlette/FastAPI request (see normalize_ip)."""
    client = getattr(request, "client", None)
    return normalize_ip(client.host if client else None)
