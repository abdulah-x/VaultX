"""
Short-lived numeric codes sent by email (address verification, email change).

A code is a guessable secret (six digits), so what protects it is how many
guesses anyone gets. The store in core/redis_client.py counted guesses per
address: three wrong ones and the code was gone. That also meant anyone who
knew an address could throw away its owner's code with three requests.

Here a code remembers the IP address that asked for it, and guesses are
counted by where they come from:

* From the IP that requested the code: at most OWNER_ATTEMPTS guesses are
  compared, then the code is deleted. This is the old rule, unchanged, for
  the person who is actually waiting for the email.
* From any other IP: a guess never deletes the code and never uses up the
  requester's attempts. It is compared only while the address still has
  "other IP" attempts left (OTHER_IP_ATTEMPTS per OTHER_IP_WINDOW_SECONDS for
  the address, all other IPs together); after that such guesses are refused
  without being compared, and the code stays valid for its requester.

What this costs: a code can be tried from two places, so the number of
compared guesses per address per hour rises from "3 per code" to "3 per code
plus OTHER_IP_ATTEMPTS per hour". With a new code at most once a minute that
is 186 instead of 180 in the worst case, against a million possibilities.
What it buys: wrong codes sent from elsewhere no longer cost the owner
anything. Someone whose IP changed between asking and typing still gets in
while the allowance lasts, and otherwise asks for a new code from where they
are now.

Redis failures follow core/redis_client.py: a code that cannot be stored is
reported as not issued, and a code that cannot be read does not verify.
"""
import hmac
import json
import logging
import secrets
from typing import Any, Dict, Optional, Tuple

from core.redis_client import redis_client, bounded_key_part, _RedisUnavailable

logger = logging.getLogger(__name__)

OWNER_ATTEMPTS = 3
OTHER_IP_ATTEMPTS = 6
OTHER_IP_WINDOW_SECONDS = 3600

_PREFIX = "otc"


def _base_key(purpose: str, subject: Any) -> str:
    return f"{_PREFIX}:{purpose}:{bounded_key_part(subject)}"


def _same_origin(requester_ip: Optional[str], client_ip: Optional[str]) -> bool:
    """A guess counts as the requester's own when either side has no usable
    address to compare (the stricter, delete-after-three rule then applies)."""
    if not requester_ip or not client_ip:
        return True
    return requester_ip == client_ip


def issue(
    purpose: str,
    subject: Any,
    code: str,
    ttl_seconds: int,
    requester_ip: Optional[str] = None,
    data: Optional[Dict[str, Any]] = None,
) -> bool:
    """Store a code, replacing any earlier one for the same subject.

    The new code starts with a full set of attempts: its counters are keyed by
    a fresh generation id, so nothing counted against the old code carries over.
    """
    record = json.dumps({
        "code": str(code),
        "ip": requester_ip or None,
        "gen": secrets.token_hex(8),
        "data": data or None,
    })
    try:
        return bool(redis_client._run(
            lambda r: r.set(_base_key(purpose, subject), record, ex=max(1, int(ttl_seconds)))
        ))
    except _RedisUnavailable:
        return False


def peek(purpose: str, subject: Any) -> Optional[Dict[str, Any]]:
    """The live code record for a subject with its remaining lifetime, or None.

    For the issuing side only (deciding whether to send the same code again);
    never return its contents to a client.
    """
    key = _base_key(purpose, subject)

    def op(r):
        pipe = r.pipeline(transaction=False)
        pipe.get(key)
        pipe.ttl(key)
        return pipe.execute()

    try:
        raw, ttl = redis_client._run(op)
    except _RedisUnavailable:
        return None
    if not raw:
        return None
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return None
    record["ttl"] = ttl if isinstance(ttl, int) and ttl > 0 else 0
    return record


def redeem(
    purpose: str, subject: Any, code: str, client_ip: Optional[str] = None
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Check a code. Returns (valid, data stored with the code).

    A valid code is deleted, so it works once. Every attempt is counted before
    the comparison, so parallel guesses cannot share one attempt.
    """
    key = _base_key(purpose, subject)

    def op(r) -> Tuple[bool, Optional[Dict[str, Any]]]:
        raw = r.get(key)
        if not raw:
            return False, None
        try:
            record = json.loads(raw)
            stored = str(record["code"])
            generation = str(record["gen"])
        except (TypeError, ValueError, KeyError):
            r.delete(key)
            return False, None

        if _same_origin(record.get("ip"), client_ip):
            attempts_key = f"{key}:{generation}:attempts"
            attempts = r.incr(attempts_key)
            if attempts == 1:
                ttl = r.ttl(key)
                r.expire(attempts_key, ttl if ttl and ttl > 0 else 600)
            if attempts > OWNER_ATTEMPTS:
                r.delete(key, attempts_key)
                return False, None
            if hmac.compare_digest(stored, str(code)):
                r.delete(key, attempts_key)
                return True, record.get("data")
            return False, None

        # A guess from somewhere else: bounded per address, never fatal to the code.
        other_key = f"{key}:other"
        pipe = r.pipeline(transaction=True)
        pipe.set(other_key, 0, ex=OTHER_IP_WINDOW_SECONDS, nx=True)
        pipe.incr(other_key)
        _, others = pipe.execute()
        if others > OTHER_IP_ATTEMPTS:
            return False, None
        if hmac.compare_digest(stored, str(code)):
            r.delete(key, f"{key}:{generation}:attempts")
            return True, record.get("data")
        return False, None

    try:
        return redis_client._run(op)
    except _RedisUnavailable:
        return False, None


def discard(purpose: str, subject: Any) -> None:
    """Forget a pending code (e.g. the change it confirmed was cancelled)."""
    try:
        redis_client._run(lambda r: r.delete(_base_key(purpose, subject)))
    except _RedisUnavailable:
        pass
