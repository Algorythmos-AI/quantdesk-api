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

import httpx
import jwt

from quantdesk_api.config import AccessConfig
from quantdesk_api.errors import ApiError, unauthorized
from quantdesk_api.logs import log_event
from quantdesk_api.state import AppState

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


def cached_jwks(state: AppState) -> dict[str, Any]:
    """`load_jwks` of the policy file's JWKS path, parsed once per version of the file (`filecache`). A refresh replaces
    the file, so the next call reads the new one."""
    path = state.config.access.jwks_path
    return state.files.get("jwks", path, lambda: load_jwks(path))


def fetch_jwks(url: str, proxy: str | None = None) -> bytes:
    """The team's certs over https through the egress proxy (`QD_PROXY_URL`); redirects are refused."""
    with httpx.Client(proxy=proxy, timeout=5.0, follow_redirects=False, trust_env=False) as c:
        r = c.get(url)
    r.raise_for_status()
    return r.content


def refresh_jwks(state: AppState, force: bool = False) -> bool:
    """Re-fetch the JWKS and replace the file atomically; the last good file stays on any failure (bad status, not
    JWKS, no RSA key). Attempts are spaced 30 s apart unless `force`. True when the file was replaced."""
    access = state.config.access
    if not access.jwks_url:
        return False
    now = state.now().timestamp()
    if not force and now - state.memo.get("jwks_attempt", 0.0) < 30:
        return False
    state.memo["jwks_attempt"] = now
    try:
        raw = (
            state.jwks_fetch(access.jwks_url)
            if state.jwks_fetch
            else fetch_jwks(access.jwks_url, state.runtime.proxy_url)
        )
        data = json.loads(raw)
        if not any(isinstance(k, dict) and k.get("kty") == "RSA" and "kid" in k for k in data["keys"]):
            raise ValueError("no usable key")
        tmp = access.jwks_path.with_name(f".{access.jwks_path.name}.tmp")
        tmp.write_bytes(raw)
        tmp.replace(access.jwks_path)
    except Exception as e:  # noqa: BLE001 - keep the last good file whatever went wrong
        log_event("jwks", outcome="refresh_failed", error=type(e).__name__)
        return False
    log_event("jwks", outcome="refreshed")
    return True


def current_jwks(state: AppState, token: str | None) -> dict[str, Any]:
    """The JWKS to verify `token` with: refreshed first when the file is missing or older than `jwks_refresh_s`, and
    again when the token's kid is not in it (an Access key rotation)."""
    access = state.config.access
    path = access.jwks_path
    try:
        age = state.now().timestamp() - path.stat().st_mtime
    except OSError:
        age = float("inf")
    if age > access.jwks_refresh_s:
        refresh_jwks(state)
    try:
        keys = cached_jwks(state)
    except ApiError:
        if not refresh_jwks(state, force=True):
            raise
        keys = cached_jwks(state)
    try:
        kid = jwt.get_unverified_header(token or "").get("kid")
    except jwt.PyJWTError:
        return keys
    if kid not in keys and refresh_jwks(state):
        keys = cached_jwks(state)
    return keys
