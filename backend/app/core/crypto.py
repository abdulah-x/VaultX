"""
Symmetric encryption for per-user secrets at rest — currently Binance API keys.

Uses Fernet (AES-128-CBC + HMAC) from `cryptography`, which is pinned in
requirements.txt for this module.

The key comes from CREDENTIAL_ENCRYPTION_KEY. It is deliberately *not* derived
from SECRET_KEY: rotating the JWT signing key is a routine operation (it only
invalidates live sessions), whereas losing this one makes every stored API
credential permanently unreadable. Tying them together would turn a cheap
rotation into a destructive one.

What CREDENTIAL_ENCRYPTION_KEY may hold
---------------------------------------
* A real Fernet key (32 random bytes, urlsafe-base64; generate one with the
  command in `KEY_GENERATION_HINT`). This is what a deployment should use.
* Anything else is treated as a passphrase. Earlier versions turned a
  passphrase into the key with a single SHA-256, which makes a guessable
  passphrase cheap to brute-force from a leaked database. A passphrase is now
  stretched with PBKDF2-HMAC-SHA256 before use, and that key encrypts
  everything new. The old single-hash key is kept for DECRYPTION ONLY, so
  credentials stored by an earlier version keep working. Refusing to start
  instead would have locked the users of such a deployment out of their
  stored credentials, which is the one outcome this module must never cause.
  A passphrase is reported loudly in the log when DEBUG is off.

Moving to a new key without losing stored credentials
-----------------------------------------------------
Set the new key as CREDENTIAL_ENCRYPTION_KEY and the old value (key or
passphrase) as CREDENTIAL_ENCRYPTION_KEY_PREVIOUS. The previous value only
decrypts. `python -m core.crypto status` shows how many stored credentials
still depend on it, `python -m core.crypto reencrypt` rewrites those under the
current key, and after that the PREVIOUS variable can be removed.
"""
import base64
import hashlib
import logging
import os
import threading
from typing import List, Optional, Tuple

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from dotenv import load_dotenv

# The key lives in backend/.env, which docker-compose does not inject (listing it
# there would shadow the real value with an empty one). Load it the same way
# core/redis_client.py does rather than relying on import order elsewhere.
load_dotenv()

logger = logging.getLogger(__name__)

KEY_ENV = "CREDENTIAL_ENCRYPTION_KEY"
PREVIOUS_KEY_ENV = "CREDENTIAL_ENCRYPTION_KEY_PREVIOUS"
KEY_GENERATION_HINT = (
    "python -c \"from cryptography.fernet import Fernet; "
    "print(Fernet.generate_key().decode())\""
)

# Passphrase stretching. The salt is a fixed application constant: there is one
# key per deployment, not one per record, so there is nowhere to keep a random
# salt that would not be lost together with the key itself. Its job here is
# domain separation; the work factor is what slows a guessing attack down.
# Changing either value changes the derived key, i.e. it is a key rotation.
_PBKDF2_SALT = b"vaultx:credential-encryption:pbkdf2-sha256:v1"
_PBKDF2_ITERATIONS = 600_000

_lock = threading.Lock()
# (cipher for everything, primary cipher alone, key form)
_cipher: Optional[Tuple[MultiFernet, MultiFernet, str]] = None


class EncryptionKeyMissingError(RuntimeError):
    """CREDENTIAL_ENCRYPTION_KEY is not configured on this deployment."""


def _configured_value(name: str) -> str:
    return (os.getenv(name) or "").strip()


def encryption_configured() -> bool:
    """Whether a credential encryption key is set, without building the cipher."""
    return bool(_configured_value(KEY_ENV))


def _is_fernet_key(raw: str) -> bool:
    try:
        Fernet(raw.encode())
    except (ValueError, TypeError):
        return False
    return True


def _legacy_passphrase_cipher(passphrase: str) -> Fernet:
    """The key earlier versions derived from a passphrase (one SHA-256).
    Decryption of existing data only; nothing is encrypted with it any more."""
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(passphrase.encode()).digest()))


def _stretched_passphrase_cipher(passphrase: str) -> Fernet:
    derived = hashlib.pbkdf2_hmac(
        "sha256", passphrase.encode(), _PBKDF2_SALT, _PBKDF2_ITERATIONS, dklen=32
    )
    return Fernet(base64.urlsafe_b64encode(derived))


def _ciphers_for(raw: str) -> Tuple[List[Fernet], str]:
    """Ciphers for one configured value, the one to encrypt with first."""
    if _is_fernet_key(raw):
        return [Fernet(raw.encode())], "fernet"
    return [_stretched_passphrase_cipher(raw), _legacy_passphrase_cipher(raw)], "passphrase"


def _debug_enabled() -> bool:
    # Same default as core.config.Settings.debug, read the same way the key is.
    return (os.getenv("DEBUG") or "true").strip().lower() in ("1", "true", "yes", "on")


def _build() -> Tuple[MultiFernet, MultiFernet, str]:
    raw = _configured_value(KEY_ENV)
    if not raw:
        logger.error(
            "%s is not set: per-user Binance credentials cannot be stored or "
            "read until an operator configures it in backend/.env", KEY_ENV,
        )
        raise EncryptionKeyMissingError(
            f"{KEY_ENV} is not set. Generate one with: {KEY_GENERATION_HINT}"
        )

    ciphers, form = _ciphers_for(raw)
    primary = ciphers[0]
    if form == "passphrase":
        message = (
            "%s is a passphrase, not a Fernet key. Stored credentials stay readable "
            "and new ones are encrypted with a PBKDF2-stretched key, but a deployment "
            "should use a generated key: create one with `%s`, set it as %s, move the "
            "passphrase to %s, then run `python -m core.crypto reencrypt`."
        )
        log = logger.warning if _debug_enabled() else logger.error
        log(message, KEY_ENV, KEY_GENERATION_HINT, KEY_ENV, PREVIOUS_KEY_ENV)

    previous = _configured_value(PREVIOUS_KEY_ENV)
    if previous and previous != raw:
        ciphers = ciphers + _ciphers_for(previous)[0]

    return MultiFernet(ciphers), MultiFernet([primary]), form


def _get_cipher() -> Tuple[MultiFernet, MultiFernet, str]:
    """Lazily build the ciphers from the configured key (once per process)."""
    global _cipher
    if _cipher is not None:
        return _cipher
    with _lock:
        if _cipher is None:
            _cipher = _build()
        return _cipher


def reset_cipher_cache() -> None:
    """Forget the built ciphers so the environment is read again (tests, and
    tools that change the key variables within one process)."""
    global _cipher
    with _lock:
        _cipher = None


def key_form() -> Optional[str]:
    """"fernet" or "passphrase" for the configured key, None when none is set."""
    raw = _configured_value(KEY_ENV)
    if not raw:
        return None
    return "fernet" if _is_fernet_key(raw) else "passphrase"


def encrypt_secret(plaintext: str) -> str:
    """Encrypt a secret for storage. Returns urlsafe-base64 ciphertext."""
    if not plaintext:
        raise ValueError("Cannot encrypt an empty secret")
    return _get_cipher()[0].encrypt(plaintext.encode()).decode()


def decrypt_secret(ciphertext: str) -> Optional[str]:
    """Decrypt a stored secret, or None if it can't be read.

    Returns None rather than raising when the ciphertext doesn't match any
    configured key — that happens after a key was replaced without keeping the
    old one as CREDENTIAL_ENCRYPTION_KEY_PREVIOUS, and callers should treat it
    as "no credentials configured" and prompt the user to reconnect, not crash.

    A missing encryption key is different: nothing is wrong with the user's
    stored credentials, the deployment is misconfigured. That raises
    EncryptionKeyMissingError so callers can say so instead of telling the user
    to reconnect (which would fail the same way).
    """
    if not ciphertext:
        return None
    try:
        return _get_cipher()[0].decrypt(ciphertext.encode()).decode()
    except (InvalidToken, ValueError, TypeError):
        logger.warning("Stored credential could not be decrypted (key replaced?)")
        return None


def needs_reencryption(ciphertext: str) -> bool:
    """True when a stored secret is readable but not under the current key
    (it was written with the old passphrase derivation or the previous key)."""
    if not ciphertext:
        return False
    everything, primary, _form = _get_cipher()
    try:
        primary.decrypt(ciphertext.encode())
        return False
    except (InvalidToken, ValueError, TypeError):
        pass
    try:
        everything.decrypt(ciphertext.encode())
    except (InvalidToken, ValueError, TypeError):
        return False
    return True


def reencrypt_secret(ciphertext: str) -> Optional[str]:
    """The same secret encrypted under the current key, or None if unreadable."""
    if not ciphertext:
        return None
    try:
        return _get_cipher()[0].rotate(ciphertext.encode()).decode()
    except (InvalidToken, ValueError, TypeError):
        return None


def mask_key(value: str, visible: int = 4) -> str:
    """Render an API key for display without exposing it: 'W5ga…9Xb2'."""
    if not value:
        return ""
    if len(value) <= visible * 2:
        return "…"
    return f"{value[:visible]}…{value[-visible:]}"


# ---------------------------------------------------------------------------
# Operator tool: python -m core.crypto status | reencrypt
# ---------------------------------------------------------------------------

def stored_credential_report(db, rewrite: bool = False) -> dict:
    """Classify every stored Binance credential by the key it depends on, and
    with `rewrite` re-encrypt the ones not under the current key.

    Counts users, never prints a secret. A user is rewritten only when both the
    key and the secret could be read, in one transaction per user.
    """
    from database.models import User

    report = {"current_key": 0, "older_key": 0, "unreadable": 0, "rewritten": 0}
    user_ids = [
        user_id for (user_id,) in db.query(User.id)
        .filter(User.encrypted_api_key.isnot(None), User.encrypted_api_secret.isnot(None))
        .order_by(User.id).all()
    ]
    for user_id in user_ids:
        user = db.query(User).filter(User.id == user_id).with_for_update().first()
        stored = (user.encrypted_api_key, user.encrypted_api_secret) if user else (None, None)
        if not stored[0] or not stored[1]:
            db.rollback()
            continue
        if decrypt_secret(stored[0]) is None or decrypt_secret(stored[1]) is None:
            report["unreadable"] += 1
            db.rollback()
            continue
        if not (needs_reencryption(stored[0]) or needs_reencryption(stored[1])):
            report["current_key"] += 1
            db.rollback()
            continue
        report["older_key"] += 1
        if not rewrite:
            db.rollback()
            continue
        user.encrypted_api_key = reencrypt_secret(stored[0])
        user.encrypted_api_secret = reencrypt_secret(stored[1])
        db.commit()
        report["rewritten"] += 1
    return report


def _main(argv: List[str]) -> int:
    if len(argv) != 1 or argv[0] not in ("status", "reencrypt"):
        print("usage: python -m core.crypto status|reencrypt")
        return 2
    from database.connection import SessionLocal

    form = key_form()
    if form is None:
        print(f"{KEY_ENV} is not set.")
        return 1
    db = SessionLocal()
    try:
        report = stored_credential_report(db, rewrite=argv[0] == "reencrypt")
    finally:
        db.close()
    print(f"key form: {form}; previous key configured: {bool(_configured_value(PREVIOUS_KEY_ENV))}")
    print(
        "stored credentials: {current_key} under the current key, {older_key} under an "
        "older key, {unreadable} unreadable; rewritten now: {rewritten}".format(**report)
    )
    return 0


if __name__ == "__main__":
    import sys

    raise SystemExit(_main(sys.argv[1:]))
