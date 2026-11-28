"""Cloudflare Access: verify the owner's JWT (`Cf-Access-Jwt-Assertion`) against a JWKS file.

RS256 only. The signature, audience and issuer are checked by PyJWT; the time claims (`exp`, `nbf`, `iat`) are checked
here against the injected clock with a small leeway, so tests and the audit use one notion of "now". The identity claim
is `email`: it must equal the owner's address from the policy file. A service token carries no `email` and never
passes. The JWKS is a file the host refreshes (a mounted copy of the team's certs); this module never fetches one, and a
missing or unusable file refuses every owner call (fail closed).
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import jwt

from quantdesk_api.config import AccessConfig
from quantdesk_api.errors import ApiError, unauthorized

HEADER = "cf-access-jwt-assertion"
_MAX_TOKEN = 8192


def load_jwks(path: Path) -> dict[str, Any]:
    """`{kid: jwk}` from a JWKS file. Raises ApiError 503 when the file is missing or holds no usable key."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        keys = {str(k["kid"]): k for k in data["keys"] if isinstance(k, dict) and k.get("kty") == "RSA" and "kid" in k}
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ApiError(503, "ACCESS_JWKS_UNAVAILABLE") from e
    if not keys:
        raise ApiError(503, "ACCESS_JWKS_UNAVAILABLE")
    return keys


def verify_owner(token: str | None, access: AccessConfig, now: dt.datetime, jwks: dict[str, Any]) -> dict[str, Any]:
    """The verified claims of the owner's token. Raises the uniform 401 on every failure (the reason is the caller's
    to log as a code), and 403 `NOT_OWNER` for a valid Access identity that is not the owner."""
    if not token or len(token) > _MAX_TOKEN:
        raise unauthorized()
    try:
        header = jwt.get_unverified_header(token)
        jwk = jwks.get(str(header.get("kid")))
        if jwk is None or header.get("alg") != "RS256":
            raise unauthorized()
        key = jwt.PyJWK.from_dict(jwk, algorithm="RS256").key
        claims: dict[str, Any] = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=access.audience,
            issuer=access.issuer,
            options={
                "verify_exp": False,
                "verify_nbf": False,
                "verify_iat": False,
                "require": ["exp", "iat", "aud", "iss"],
            },
        )
    except (jwt.PyJWTError, ValueError, TypeError) as e:
        raise unauthorized() from e
    leeway = float(access.leeway_s)
    ts = now.timestamp()
    times = [claims.get("exp"), claims.get("iat"), claims.get("nbf", claims.get("iat"))]
    if any(not isinstance(x, int | float) or isinstance(x, bool) for x in times):
        raise unauthorized()
    exp, iat, nbf = (float(x) for x in times)  # type: ignore[arg-type]
    if ts > exp + leeway or ts < nbf - leeway or iat > ts + leeway:
        raise unauthorized()
    email = claims.get("email")
    if not isinstance(email, str):
        raise ApiError(403, "NOT_OWNER")
    if email.strip().lower() != access.owner_email.strip().lower():
        raise ApiError(403, "NOT_OWNER")
    return claims
