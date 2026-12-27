"""The access token on the wire, and which tokens are refused.

Tokens here are put together by hand (base64, json, hmac) instead of with the
JWT library, for two reasons: only that way can a test produce what the library
refuses to produce (no signature, a numeric subject, a second algorithm), and a
hand-built token being accepted shows the format is the standard one, not
something only the library that issued it can read. That is what kept every
session alive when PyJWT replaced python-jose.

Unless a test says otherwise, a refused token is answered 401 `AUTH_ERROR`
with the one generic message, whatever was wrong with it.
"""
import base64
import hashlib
import hmac
import json
import sys
import time

import pytest

from core import dependencies as limits
from core.auth import auth_manager
from core.guest import token_is_guest
from database.models import Trade

from tests import conftest
from tests.support import assert_error, bearer, days_ago, manual_trade

KEY = conftest._TEST_ENV["SECRET_KEY"]
PROFILE = "/api/auth/profile"        # needs a valid token only
FEATURE = "/api/portfolio/summary"   # needs a verified, active account as well
REFUSED = "Invalid authentication token"
HS256_HEADER = {"alg": "HS256", "typ": "JWT"}
TEN_YEARS = 315_360_000
BASE64URL = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def segment(value) -> str:
    raw = value if isinstance(value, bytes) else json.dumps(value, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def read_segment(text: str):
    return json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))


def forge(claims, header=None, *, key=KEY, digest=hashlib.sha256, signature=None) -> str:
    """A compact JWS over `claims`, signed with HMAC unless `signature` is given."""
    signing_input = f"{segment(HS256_HEADER if header is None else header)}.{segment(claims)}"
    if signature is None:
        signature = segment(hmac.new(key.encode(), signing_input.encode(), digest).digest())
    return f"{signing_input}.{signature}"


def claims_for(account, **changes):
    """The claims of an access token for `account`; `...` as a value removes a claim."""
    now = int(time.time())
    claims = {
        "sub": str(account.id), "username": account.username, "type": "access", "jti": "hand-made",
        "exp": now + 600, "iat": now, "iat_us": now * 1_000_000,
    }
    claims.update(changes)
    return {name: value for name, value in claims.items() if value is not ...}


def assert_refused(client, token: str) -> None:
    for path in (PROFILE, FEATURE):
        error = assert_error(client.get(path, headers=bearer(token)), 401, "AUTH_ERROR")
        # Never the library's reason: it would tell a forger which part to fix.
        assert error["message"] == REFUSED


# ── The format ──────────────────────────────────────────────────────────────

def test_an_issued_token_is_a_plain_hs256_jwt_with_the_claims_the_api_relies_on(user):
    before = int(time.time())
    token = auth_manager.create_access_token({"sub": str(user.id), "username": user.username, "sid": "session-1"})
    header, payload, signature = token.split(".")

    # Byte for byte the header python-jose wrote, so old and new tokens are told apart by nothing.
    assert header == "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    assert read_segment(header) == HS256_HEADER
    claims = read_segment(payload)
    assert set(claims) == {"sub", "username", "sid", "type", "jti", "exp", "iat", "iat_us"}
    assert claims["sub"] == str(user.id) and isinstance(claims["sub"], str)
    assert (claims["username"], claims["sid"], claims["type"]) == (user.username, "session-1", "access")
    assert isinstance(claims["jti"], str) and len(claims["jti"]) >= 16
    assert isinstance(claims["iat"], int) and before <= claims["iat"] <= int(time.time())
    assert claims["exp"] - claims["iat"] == 30 * 60
    assert claims["iat_us"] // 1_000_000 == claims["iat"]
    # The signature is HMAC-SHA256 over the first two segments; no padding anywhere.
    expected = hmac.new(KEY.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest()
    assert signature == segment(expected)
    assert "=" not in token


def test_a_token_built_without_the_library_is_accepted(client, user):
    token = forge(claims_for(user))

    profile = client.get(PROFILE, headers=bearer(token))

    assert profile.status_code == 200 and profile.json()["id"] == user.id
    assert client.get(FEATURE, headers=bearer(token)).status_code == 200


# Minted by python-jose 3.5.0 through the code this replaced (create_access_token
# with a 70-year lifetime), signed with the test key. Expires in 2096.
ISSUED_BY_PYTHON_JOSE_CLAIMS = {
    "sub": "1", "username": "user1", "type": "access", "jti": "oCh6s7oV9mvjdv1y39_PzA",
    "exp": 4005797910, "iat": 1798277910, "iat_us": 1798277910597911,
}
# The signature python-jose produced, kept as issued. The first two segments
# are put together here from the same header and claims, byte for byte as
# python-jose serialized them, so no whole token sits in the source for
# secret scanners to report.
ISSUED_BY_PYTHON_JOSE_SIGNATURE = "ewACx12e8-Nrs9Wj9G3-BgcGUIkQjGi9fHMGwBTmCQI"
ISSUED_BY_PYTHON_JOSE = ".".join(
    (segment(HS256_HEADER), segment(ISSUED_BY_PYTHON_JOSE_CLAIMS), ISSUED_BY_PYTHON_JOSE_SIGNATURE)
)


def test_a_token_python_jose_issued_still_verifies():
    assert auth_manager.verify_token(ISSUED_BY_PYTHON_JOSE) == ISSUED_BY_PYTHON_JOSE_CLAIMS
    assert token_is_guest(ISSUED_BY_PYTHON_JOSE) is False


def test_a_token_python_jose_issued_still_signs_its_user_in(client, user):
    # The first account of a test has id 1, the subject of the stored token.
    assert str(user.id) == ISSUED_BY_PYTHON_JOSE_CLAIMS["sub"]

    profile = client.get(PROFILE, headers=bearer(ISSUED_BY_PYTHON_JOSE))

    assert profile.status_code == 200 and profile.json()["id"] == user.id


def test_the_application_no_longer_imports_python_jose(client):
    assert not [name for name in sys.modules if name == "jose" or name.startswith("jose.")]


# ── Tokens that are refused ─────────────────────────────────────────────────

def _unsigned(header_alg):
    return lambda user, other: forge(claims_for(user), {"alg": header_alg, "typ": "JWT"}, signature="")


def _with_signature_of_original(change):
    def build(user, other):
        header, payload, signature = forge(claims_for(user)).split(".")
        return ".".join(change(header, payload, user, other) + (signature,))
    return build


def _insert(token, position, text):
    return token[:position] + text + token[position:]


REFUSED_TOKENS = {
    # No signature at all.
    "alg none": _unsigned("none"),
    "alg None": _unsigned("None"),
    "alg NONE": _unsigned("NONE"),
    "alg none, with the HS256 signature left on":
        lambda user, other: forge(claims_for(user), {"alg": "none", "typ": "JWT"}),
    # A correct signature by the server's own key, under an algorithm that is not the configured one.
    "signed HS384 with the server key":
        lambda user, other: forge(claims_for(user), {"alg": "HS384", "typ": "JWT"}, digest=hashlib.sha384),
    "signed HS512 with the server key":
        lambda user, other: forge(claims_for(user), {"alg": "HS512", "typ": "JWT"}, digest=hashlib.sha512),
    "header says RS256, signature is HMAC":
        lambda user, other: forge(claims_for(user), {"alg": "RS256", "typ": "JWT"}),
    "header names no algorithm": lambda user, other: forge(claims_for(user), {"typ": "JWT"}),
    "alg in lower case": lambda user, other: forge(claims_for(user), {"alg": "hs256", "typ": "JWT"}),
    # Signed, but not by this server.
    "signed with another key":
        lambda user, other: forge(claims_for(user), key="some-other-key-that-is-long-enough-to-look-real"),
    # A real token, altered afterwards.
    "payload changed to another user, signature kept": _with_signature_of_original(
        lambda header, payload, user, other: (header, segment(claims_for(other)))),
    "one claim added to the payload, signature kept": _with_signature_of_original(
        lambda header, payload, user, other: (header, segment(claims_for(user, admin=True)))),
    "header changed, signature kept": _with_signature_of_original(
        lambda header, payload, user, other: (segment({"alg": "HS256", "typ": "jwt"}), payload)),
    "signature cut short": lambda user, other: forge(claims_for(user))[:-6],
    "signature removed": lambda user, other: forge(claims_for(user)).rsplit(".", 1)[0] + ".",
    # Correctly signed with the server key, but not a token this server issues.
    "sub is a number": lambda user, other: forge(claims_for(user, sub=user.id)),
    "sub is missing": lambda user, other: forge(claims_for(user, sub=...)),
    "exp is missing": lambda user, other: forge(claims_for(user, exp=...)),
    "exp is null": lambda user, other: forge(claims_for(user, exp=None)),
    "exp is not a number": lambda user, other: forge(claims_for(user, exp="tomorrow")),
    "exp passed a second ago": lambda user, other: forge(claims_for(user, exp=int(time.time()) - 1)),
    "iat is missing": lambda user, other: forge(claims_for(user, iat=...)),
    "iat is not a number": lambda user, other: forge(claims_for(user, iat="yesterday")),
    "nbf is in the future": lambda user, other: forge(claims_for(user, nbf=int(time.time()) + 3600)),
    "names an audience": lambda user, other: forge(claims_for(user, aud="vaultx")),
    "jti is a number": lambda user, other: forge(claims_for(user, jti=7)),
    "payload is a list": lambda user, other: forge([str(user.id)]),
    # A second spelling of a valid token (see the blacklist test below).
    "valid token with = appended": lambda user, other: forge(claims_for(user)) + "=",
    "valid token with padded segments": lambda user, other: ".".join(
        part + "=" * (-len(part) % 4) for part in forge(claims_for(user)).split(".")),
    "valid token with a stray character in the signature":
        lambda user, other: _insert(forge(claims_for(user)), -5, "!"),
    "valid token with a fourth segment": lambda user, other: forge(claims_for(user)) + ".x",
}


@pytest.mark.parametrize("case", sorted(REFUSED_TOKENS))
def test_a_token_this_server_did_not_issue_as_is_gets_401(client, user, other_user, case):
    token = REFUSED_TOKENS[case](user, other_user)

    assert_refused(client, token)


@pytest.mark.parametrize("case", ["alg none", "signed HS384 with the server key", "signed with another key",
                                  "sub is a number", "valid token with = appended"])
def test_a_refused_token_is_counted_against_the_address_not_the_user_it_names(client, user, other_user, case, app_settings):
    app_settings(rate_limit_default_per_minute=4)
    token = REFUSED_TOKENS[case](user, other_user)

    statuses = [client.get("/api/transfers", headers=bearer(token)).status_code for _ in range(4)]

    assert statuses == [401, 401, 429, 429]  # the anonymous budget of the address (half of 4)
    for _ in range(4):  # the user named in the token still has all of theirs
        assert client.get("/api/transfers", headers=user.headers).status_code == 200


def test_a_special_purpose_token_built_by_hand_is_not_an_api_credential(client, user):
    error = assert_error(
        client.get(PROFILE, headers=bearer(forge(claims_for(user, type="password_reset")))), 401, "AUTH_ERROR")
    assert error["message"] == "This token cannot be used for authentication"


# ── iat is not compared with the clock ──────────────────────────────────────

def test_a_token_dated_in_the_future_is_accepted_as_it_always_was(client, user):
    # python-jose never compared `iat` with the clock and PyJWT would: with no
    # leeway that turns a clock stepped back by a second, or two hosts whose
    # clocks differ, into users being signed out. Only this server can sign a
    # token, so the date it wrote proves nothing more than the signature does.
    ahead = int(time.time()) + TEN_YEARS
    token = forge(claims_for(user, iat=ahead, iat_us=ahead * 1_000_000, exp=ahead + 600))

    profile = client.get(PROFILE, headers=bearer(token))

    assert profile.status_code == 200 and profile.json()["id"] == user.id


def test_a_guest_token_dated_in_the_future_is_still_read_only(client, db, demo_user):
    # The middleware and the auth dependency must read a token the same way.
    # If only the middleware refused this token it would count as "not a
    # guest" and the write below would go through to the shared demo account.
    ahead = int(time.time()) + TEN_YEARS
    token = forge(claims_for(demo_user, guest=True, iat=ahead, exp=ahead + 600))
    assert token_is_guest(token) is True

    assert client.get(PROFILE, headers=bearer(token)).status_code == 200
    response = client.post(
        "/api/trades/manual", headers=bearer(token),
        json=manual_trade("BTCUSDT", "BUY", "1", "100", days_ago(1)),
    )

    assert_error(response, 403, "GUEST_RESTRICTED")
    assert db.query(Trade).count() == 0


# ── A guest token cannot be edited into a full one ──────────────────────────

def test_a_guest_token_with_the_guest_claim_edited_out_is_refused(client, db, demo_user, guest_headers):
    header, payload, signature = guest_headers["Authorization"].split()[1].split(".")
    claims = read_segment(payload)
    assert claims.pop("guest") is True
    edited = f"{header}.{segment(claims)}.{signature}"

    assert_refused(client, edited)
    response = client.post(
        "/api/trades/manual", headers=bearer(edited),
        json=manual_trade("BTCUSDT", "BUY", "1", "100", days_ago(1)),
    )
    assert_error(response, 401, "AUTH_ERROR")
    assert db.query(Trade).count() == 0


# ── One token, one spelling ─────────────────────────────────────────────────

def test_a_signed_out_token_cannot_be_respelled_past_the_blacklist(client, guest_headers):
    # The blacklist is keyed by the token's text, and a guest token has no
    # session to revoke, so the text is all that stands between a signed-out
    # guest token and its remaining hour. Base64 padding is the one variation
    # PyJWT itself would let through.
    token = guest_headers["Authorization"].split()[1]
    last = BASE64URL.index(token[-1])
    respelled = [
        token + "=",                                 # padding: PyJWT alone accepts this one
        token[:-1] + BASE64URL[last ^ 1],            # another last character for the same signature bytes
        token.replace("-", "+").replace("_", "/"),   # the standard base64 alphabet
        _insert(token, -5, "="),
    ]
    respelled = [variant for variant in respelled if variant != token]
    assert len(respelled) >= 3
    for variant in respelled:  # never valid, signed out or not
        assert_refused(client, variant)
    assert client.get(PROFILE, headers=bearer(token)).status_code == 200

    assert client.post("/api/auth/logout", headers=bearer(token)).status_code == 200

    for variant in [token] + respelled:
        assert_error(client.get(PROFILE, headers=bearer(variant)), 401, "AUTH_ERROR")


# ── Rate-limit identity reads the token the same way ────────────────────────

def test_the_caller_cache_takes_its_expiry_from_the_token(client, user):
    token = forge(claims_for(user))
    limits._caller_cache.clear()

    assert client.get("/api/transfers", headers=bearer(token)).status_code == 200

    kind, identity, expires = limits._caller_cache[token]
    assert (kind, identity) == ("user", str(user.id))
    assert expires == read_segment(token.split(".")[1])["exp"]
