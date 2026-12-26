#!/usr/bin/env python3
"""
Signing and verifying the JWTs this API issues. The only module that imports
PyJWT.

Three places read a token: `AuthManager.verify_token` (core/auth.py, the real
check), `token_is_guest` (core/guest.py, the read-only middleware) and
`identify_caller` (core/dependencies.py, rate limiting). They all decode
through `decode_token`, and the real check only adds required claims, so the
other two accept every token it accepts. That matters: if the middleware
refused a token the auth dependency accepts, a guest token would pass as
"not a guest" and reach the write routes.

What `decode_token` checks, each on purpose:

  signature     against the one configured algorithm. A token naming any other
                `alg` (another HMAC size, `none`, an asymmetric one) is refused
                before its signature is looked at.
  exp           refused from the second it names onwards.
  nbf           refused until the second it names. No token minted here has one.
  sub, jti      must be strings when present. User ids are written as strings
                (`"sub": str(user.id)`); a numeric `sub` is refused, as it
                always was.
  aud, at_hash  a token carrying either claim is refused, whatever its value:
                neither is issued here. (PyJWT alone would let an empty `aud`
                and any `at_hash` through.) `iss` is not looked at.
  required      the claims named in `require` must be present and not null.
  iat           must be a number when present. It is NOT compared with the
                clock: PyJWT would refuse a token issued "in the future", and
                with no leeway that signs a user out the moment the clock is
                stepped back, or when one host mints a token and another with
                a slower clock reads it. The signature already proves who
                issued the token. (Leeway is not the answer: PyJWT applies it
                to `exp` as well, which would keep expired tokens alive.)
  one spelling  `=` is refused anywhere in the token. PyJWT accepts trailing
                base64 padding on a segment, so `<token>=` would be a second
                valid spelling of the same token, and the logout blacklist
                (core/redis_client.py) is keyed by the token's text. Tokens
                are never issued with padding.

The reason a token was refused goes to the caller as `TokenError` for logging
only. It must never reach a client: see `AuthManager.verify_token`.
"""
from typing import Any, Dict, Iterable

import jwt

# Every check is spelled out so a later PyJWT release cannot change one by
# changing its default.
_DECODE_OPTIONS = {
    "verify_signature": True,
    "verify_exp": True,
    "verify_nbf": True,
    "verify_iat": False,  # checked below without the clock comparison
    "verify_aud": True,
    "verify_iss": True,
    "verify_sub": True,
    "verify_jti": True,
    "strict_aud": False,
}

# Claims no token issued here carries. python-jose refused a token that had
# one (it was given no audience and no access token to compare them with);
# PyJWT only refuses a non-empty `aud`, so the rule is kept here in full.
_REFUSED_CLAIMS = ("aud", "at_hash")


class TokenError(Exception):
    """The token is not one this server would accept. The text is for the log."""


def encode_token(claims: Dict[str, Any], key: str, algorithm: str) -> str:
    """Sign `claims`. `exp`, `iat` and `nbf` may be datetimes (stored as whole seconds)."""
    return jwt.encode(claims, key, algorithm=algorithm)


def decode_token(token: str, key: str, algorithm: str, require: Iterable[str] = ()) -> Dict[str, Any]:
    """The claims of a valid token. Raises TokenError for anything else."""
    if not isinstance(token, str):
        raise TokenError("the token is not text")
    if "=" in token:
        raise TokenError("the token carries base64 padding")
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=[algorithm],
            options={**_DECODE_OPTIONS, "require": list(require)},
        )
    except jwt.PyJWTError as e:
        raise TokenError(f"{type(e).__name__}: {e}") from None
    except UnicodeError as e:
        # Text that cannot be encoded (a lone surrogate from a JSON body).
        raise TokenError(f"{type(e).__name__}: the token is not valid text") from None

    for name in _REFUSED_CLAIMS:
        if name in claims:
            raise TokenError(f"the token carries a {name} claim")
    if "iat" in claims:
        try:
            int(claims["iat"])
        except (TypeError, ValueError, OverflowError):
            raise TokenError("the iat claim is not a number") from None
    return claims
