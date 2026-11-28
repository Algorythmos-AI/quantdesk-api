# Ported from trading-lab-research@96b66c09 src/wt/ops/lease.py (the idea: one writer per account, a holder and an expiry); changes: Postgres rows with a fencing token, compare-and-set updates, server clock only.
"""Leases: one writer per broker account, with a fencing token (H2).

One row per `account_ref`. The token only ever goes up: a takeover after an expiry is `token + 1`, and neither a
release nor an expiry resets it, so a holder that was paused past its expiry and wakes up holding token 7 finds the row
at token 8 and every call it makes with 7 is refused. Every state change is one conditional UPDATE whose row count says
whether it won; there is no read-then-write. Times are the server's.

    acquire  same holder, still live: its own token, expiry moved (idempotent)
             row expired (any holder): takeover, token + 1
             no row: token 1
             otherwise: 409 LEASE_HELD
    renew    only the holder with the current token, only while live; otherwise 409 LEASE_LOST
    release  only the holder with the current token; the expiry is set to now, the token stays

Answers are `lease` records from the control contract.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Final

from quantdesk_core.clock import to_utc_iso
from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from quantdesk_api import contracts
from quantdesk_api.errors import ApiError
from quantdesk_api.models import Lease
from quantdesk_api.state import AppState

HOLDER_RE: Final = r"^[a-z][a-z0-9_.-]{1,63}$"


def record(ref: str, holder: str, token: int, expires_at: dt.datetime) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "schema": "quantdesk/control@1",
        "type": "lease",
        "account_ref": ref,
        "holder": holder,
        "token": token,
        "expires_at": to_utc_iso(expires_at),
    }
    if contracts.errors("control", rec):  # pragma: no cover - a defect here must not reach a caller as a lease
        raise ApiError(500, "LEASE_RECORD_INVALID")
    return rec


def ttl(state: AppState, ttl_s: int) -> dt.timedelta:
    cfg = state.config.lease
    if not cfg.min_ttl_s <= ttl_s <= cfg.max_ttl_s:
        raise ApiError(422, "LEASE_TTL_OUT_OF_RANGE")
    return dt.timedelta(seconds=ttl_s)


def acquire(state: AppState, s: Session, ref: str, holder: str, ttl_s: int) -> dict[str, Any]:
    now, span = state.now(), ttl(state, ttl_s)
    exp = now + span
    for _ in range(3):
        # 1. my own live lease: keep the token, move the expiry
        got = s.execute(
            update(Lease)
            .where(Lease.account_ref == ref, Lease.holder == holder, Lease.expires_at > now)
            .values(expires_at=exp, updated_at=now)
            .returning(Lease.token)
        ).scalar_one_or_none()
        if got is None:
            # 2. an expired lease (anyone's): take it over with the next token
            got = s.execute(
                update(Lease)
                .where(Lease.account_ref == ref, Lease.expires_at <= now)
                .values(holder=holder, token=Lease.token + 1, expires_at=exp, updated_at=now)
                .returning(Lease.token)
            ).scalar_one_or_none()
        if got is None:
            # 3. no row yet: the first token
            try:
                with s.begin_nested():
                    s.execute(
                        insert(Lease).values(account_ref=ref, holder=holder, token=1, expires_at=exp, updated_at=now)
                    )
                got = 1
            except IntegrityError:
                if s.execute(select(Lease.account_ref).where(Lease.account_ref == ref)).first() is None:
                    continue  # the row vanished between the two statements: look again
                s.rollback()
                raise ApiError(409, "LEASE_HELD") from None
        s.commit()
        return record(ref, holder, int(got), exp)
    raise ApiError(503, "CONFLICT")


def renew(state: AppState, s: Session, ref: str, holder: str, token: int, ttl_s: int) -> dict[str, Any]:
    now, span = state.now(), ttl(state, ttl_s)
    exp = now + span
    res = s.execute(
        update(Lease)
        .where(Lease.account_ref == ref, Lease.holder == holder, Lease.token == token, Lease.expires_at > now)
        .values(expires_at=exp, updated_at=now)
    )
    if res.rowcount != 1:  # type: ignore[attr-defined]
        s.rollback()
        raise ApiError(409, "LEASE_LOST")
    s.commit()
    return record(ref, holder, token, exp)


def release(state: AppState, s: Session, ref: str, holder: str, token: int) -> dict[str, Any]:
    now = state.now()
    res = s.execute(
        update(Lease)
        .where(Lease.account_ref == ref, Lease.holder == holder, Lease.token == token, Lease.expires_at > now)
        .values(expires_at=now, updated_at=now)
    )
    if res.rowcount != 1:  # type: ignore[attr-defined]
        row = s.execute(
            select(Lease).where(Lease.account_ref == ref, Lease.holder == holder, Lease.token == token)
        ).scalar_one_or_none()
        s.rollback()
        if row is None:  # not the holder, or an old token: nothing was released
            raise ApiError(409, "LEASE_LOST")
        return record(ref, holder, token, row.expires_at)  # already expired or released: idempotent
    s.commit()
    return record(ref, holder, token, now)


def current(state: AppState, s: Session, ref: str) -> dict[str, Any] | None:
    row = s.execute(select(Lease).where(Lease.account_ref == ref)).scalar_one_or_none()
    return record(ref, row.holder, row.token, row.expires_at) if row else None
