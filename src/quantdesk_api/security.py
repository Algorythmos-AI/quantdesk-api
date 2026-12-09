# Ported from trading-lab-research@96b66c09 dashboard/src/lib/ingest.ts and hmac.ts (HMAC over `ts.body`, ±300 s window, size cap, scope after signature); changes: Python, core's headers and verify, replay guard, fail-closed.
"""Who is calling, and whether they may.

Two kinds of caller, never mixed:

  * a machine key: `x-qd-key-id`, `x-qd-timestamp` and `x-qd-signature` (core's `publish.verify`: HMAC-SHA256 over
    `<ts>.<body>`, ±300 s). A POST signs its body; a GET has no body and signs `GET <path>[?<query>]` instead, so the
    signature is good for that one request line. A POST signature is accepted once (the replay guard). The key's scope
    (from the scopes file) says which documents it may send, and which reads it may make.
  * the owner: a Cloudflare Access JWT whose `email` is the owner's. Owner-write routes refuse any request that carries
    any machine-key header, and that check is the first thing they do.

Every authentication failure is the same 401. A key with no scope, or a scopes file that cannot be read, is refused
(403, 503); nothing falls back to "allowed".
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from pydantic import SecretStr
from quantdesk_core import publish
from quantdesk_core.config import ConfigError
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from starlette.requests import Request

from quantdesk_api import cfaccess
from quantdesk_api.config import SECRET_INGEST_KEYS, load_ingest_keys
from quantdesk_api.errors import ApiError, unauthorized
from quantdesk_api.logs import log_event
from quantdesk_api.models import ReplaySeen
from quantdesk_api.scopes import KeyScope, Scopes, parse_scopes
from quantdesk_api.state import AppState

MACHINE_HEADERS: Final = (publish.KEY_HEADER, publish.TS_HEADER, publish.SIG_HEADER)
REPLAY_WINDOW_S: Final = 300
_CODE_ONLY: Final = re.compile(r"[A-Z0-9_]+")


@dataclass(frozen=True)
class Machine:
    key_id: str
    scope: KeyScope


@dataclass(frozen=True)
class Owner:
    actor: str


def has_machine_headers(request: Request) -> bool:
    return any(h in request.headers for h in MACHINE_HEADERS)


async def read_body(request: Request, cap: int) -> bytes:
    """The request body, never more than `cap` bytes: checked against Content-Length, then while streaming, so a
    sender that lies about its length still cannot make the api hold more."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > cap:
        raise ApiError(413, "TOO_LARGE")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > cap:
            raise ApiError(413, "TOO_LARGE")
        chunks.append(chunk)
    return b"".join(chunks)


def signed_bytes(request: Request, body: bytes) -> bytes:
    """What the signature covers: the body of a POST; the request line of a GET."""
    if request.method == "GET":
        query = request.url.query
        return f"GET {request.url.path}{'?' + query if query else ''}".encode()
    return body


def _reason(headers: dict[str, str], keys: dict[str, str], now: dt.datetime) -> str:
    kid, ts = headers.get(publish.KEY_HEADER, ""), headers.get(publish.TS_HEADER, "")
    if kid not in keys:
        return "unknown_key"
    if not ts.isdigit() or len(ts) > 12 or abs(now.timestamp() - int(ts)) > REPLAY_WINDOW_S:
        return "stale_or_bad_time"
    return "bad_signature"


def load_scopes(state: AppState) -> Scopes:
    """The scopes file, parsed once per version of the file (`filecache`); unreadable is "no scopes", never the last
    good copy."""
    path = state.runtime.scopes_path
    try:
        return state.files.get("scopes", path, lambda: parse_scopes(path.read_text(encoding="utf-8")))
    except OSError:
        return parse_scopes(None)


def ingest_keys(state: AppState) -> dict[str, str]:
    """`{key id: secret}`, parsed once per version of the secret file. Raises ConfigError exactly as
    `load_ingest_keys` does; a removed or changed file takes effect on the next call."""
    secrets_dir = state.runtime.secrets_dir
    return state.files.get("ingest_keys", secrets_dir / SECRET_INGEST_KEYS, lambda: load_ingest_keys(secrets_dir))


def machine_auth(state: AppState, request: Request, body: bytes) -> Machine:
    now = state.now()
    headers = {k.lower(): v for k, v in request.headers.items()}
    try:
        keys = ingest_keys(state)
    except ConfigError as e:
        log_event("auth", outcome="keys_unavailable", code=e.codes[0])
        raise ApiError(503, "KEYS_UNAVAILABLE") from e
    kid = publish.verify(
        signed_bytes(request, body),
        headers,
        {k: SecretStr(v) for k, v in keys.items()},
        now.timestamp(),
        REPLAY_WINDOW_S,
    )
    if not kid:
        log_event("auth", outcome="refused", reason=_reason(headers, keys, now), path=request.url.path)
        raise unauthorized()
    if request.method != "GET":
        _guard_replay(state, kid, headers, now)
    scopes = load_scopes(state)
    if not scopes.ok:
        log_event("auth", outcome="scopes_unavailable", reason=scopes.reason, key_id=kid)
        raise ApiError(503, "SCOPES_UNAVAILABLE")
    scope = scopes.keys.get(kid)
    if scope is None:
        log_event("auth", outcome="refused", code="KEY_SCOPE", reason="no_scope_entry", key_id=kid)
        raise ApiError(403, "KEY_SCOPE")
    return Machine(kid, scope)


def _guard_replay(state: AppState, kid: str, headers: dict[str, str], now: dt.datetime) -> None:
    """A signature already accepted inside the window is refused with the uniform 401 (its reason is logged)."""
    ts = int(headers[publish.TS_HEADER])  # keyed on the parsed integer: no other spelling is a different request
    digest = hashlib.sha256(f"{kid}|{ts}|{headers[publish.SIG_HEADER]}".encode()).hexdigest()
    with state.session_factory() as s:
        s.execute(delete(ReplaySeen).where(ReplaySeen.seen_at < now - dt.timedelta(seconds=2 * REPLAY_WINDOW_S)))
        try:
            with s.begin_nested():
                s.add(ReplaySeen(digest=digest, seen_at=now))
                s.flush()
        except IntegrityError:
            s.rollback()
            log_event("auth", outcome="refused", reason="replay", key_id=kid)
            raise unauthorized() from None
        s.commit()


def owner_auth(state: AppState, request: Request) -> Owner:
    """The owner, by Access JWT. Any machine-key header refuses the request before anything else is looked at."""
    if has_machine_headers(request):
        log_event("auth", outcome="machine_key_on_owner_route", path=request.url.path)
        raise ApiError(403, "MACHINE_KEY_REFUSED")
    access = state.config.access
    token = request.headers.get(cfaccess.HEADER)
    jwks = cfaccess.current_jwks(state, token)
    try:
        cfaccess.verify_owner(token, access, state.now(), jwks)
    except ApiError as e:
        log_event("auth", outcome="owner_refused", code=e.code, path=request.url.path)
        raise
    return Owner(access.owner_actor)


Principal = Machine | Owner


def read_auth(state: AppState, request: Request, name: str) -> Principal:
    """A read: the owner (Access JWT) or a machine key whose scope lists `name`."""
    if has_machine_headers(request):
        m = machine_auth(state, request, b"")
        if name not in m.scope.read:
            log_event(
                "auth", outcome="refused", code="KEY_SCOPE", reason="read_not_in_scope", key_id=m.key_id, read=name
            )
            raise ApiError(403, "KEY_SCOPE")
        return m
    return owner_auth(state, request)


def still_authorized(state: AppState, request: Request, who: Principal, name: str) -> Callable[[], bool]:
    """For a read that stays open (`/sse`): a check, to be called now and then, that the caller `read_auth` admitted
    would still be admitted. Anything that cannot be confirmed is "no" (fail closed); it never raises.

      * a machine key: the key id is still in the keys file with the secret that made the request's signature (the
        signature is verified again at its own timestamp, so the ±300 s window is not what ends a stream; a removed or
        replaced secret is), the scopes file is readable, and the key's scope still lists `name`;
      * the owner: the Access JWT the request carried still verifies against the JWKS file at the present time, so
        a stream ends when its token expires. Nothing is fetched here.

    The keys, scopes and JWKS come from the same per-file caches the request path uses, so a check reads a file only
    when that file has changed.
    """
    if isinstance(who, Machine):
        headers = {h: request.headers.get(h, "") for h in MACHINE_HEADERS}
        signed, key_id = signed_bytes(request, b""), who.key_id
        signed_at = float(headers[publish.TS_HEADER]) if headers[publish.TS_HEADER].isdigit() else -1.0

        def machine_ok() -> bool:
            try:
                keys = ingest_keys(state)
                known = {k: SecretStr(v) for k, v in keys.items()}
                if publish.verify(signed, headers, known, signed_at, REPLAY_WINDOW_S) != key_id:
                    return False
                scopes = load_scopes(state)
                scope = scopes.keys.get(key_id) if scopes.ok else None
                return scope is not None and name in scope.read
            except Exception:  # noqa: BLE001 - not confirmed is not authorized
                return False

        return machine_ok
    token = request.headers.get(cfaccess.HEADER)

    def owner_ok() -> bool:
        try:
            access = state.config.access
            cfaccess.verify_owner(token, access, state.now(), cfaccess.cached_jwks(state))
            return True
        except Exception:  # noqa: BLE001 - not confirmed is not authorized
            return False

    return owner_ok
