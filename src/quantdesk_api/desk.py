"""The console's desk reads that are not a stored document of their own: readiness, the market calendar, deliveries
and per-day decision counts.

    GET /readiness            the owner's `/data/config/readiness.json`, checked against core's readiness@1
    GET /calendar?from&to     market-data's `/calendar` relayed over qd-internal, as core's calendar@1
    GET /deliveries           the latest snapshot's `deliveries[]` per account (ids only; never a symbol)
    GET /decisions?engine&day counts from the stored order events for one engine and New York session day

Nothing here guesses: an absent readiness file is 404 `NO_READINESS`, an unreadable or invalid one 503
`READINESS_INVALID`; market-data's 503 is passed through with its codes, and no answer from it is 503
`CALENDAR_UNAVAILABLE`; a snapshot that does not carry deliveries says so (`reported: false`), it is never an empty list.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any, Final

import httpx
from quantdesk_core.clock import ET
from sqlalchemy import select
from sqlalchemy.orm import Session

from quantdesk_api import contracts
from quantdesk_api.denylist import find_denied
from quantdesk_api.errors import ApiError
from quantdesk_api.models import OrderEvent, Snapshot
from quantdesk_api.state import AppState
from quantdesk_api.timeutil import iso_utc

DATE_RE: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
CODE_RE: Final = re.compile(r"[A-Z0-9_]{2,32}", re.ASCII)
MAX_CALENDAR_DAYS: Final = 400
DEFAULT_CALENDAR_DAYS: Final = 14
READINESS_MAX_BYTES: Final = 256_000
NOT_IN_SNAPSHOT: Final = "not in snapshot"


# ---- readiness ----------------------------------------------------------------------------------------------------


def readiness(state: AppState) -> dict[str, Any]:
    path = state.runtime.readiness_path
    try:
        raw = path.read_bytes()
    except FileNotFoundError as e:
        raise ApiError(404, "NO_READINESS") from e
    except OSError as e:
        raise ApiError(503, "READINESS_INVALID") from e
    if len(raw) > READINESS_MAX_BYTES:
        raise ApiError(503, "READINESS_INVALID")
    try:
        doc = json.loads(raw)
    except ValueError as e:
        raise ApiError(503, "READINESS_INVALID") from e
    problems = contracts.errors("readiness", doc)
    if problems:
        raise ApiError(503, "READINESS_INVALID", errors=problems)
    if denied := find_denied(doc):
        raise ApiError(503, "READINESS_INVALID", errors=denied)
    assert isinstance(doc, dict)
    return doc


# ---- calendar -----------------------------------------------------------------------------------------------------


def _date(value: str | None, name: str) -> dt.date | None:
    if value is None:
        return None
    if not DATE_RE.fullmatch(value):
        raise ApiError(422, "BAD_DATE", errors=[f"/{name}: YYYY-MM-DD"])
    try:
        return dt.date.fromisoformat(value)
    except ValueError as e:
        raise ApiError(422, "BAD_DATE", errors=[f"/{name}: not a date"]) from e


def calendar_range(state: AppState, start: str | None, end: str | None) -> tuple[dt.date, dt.date]:
    today = state.now().astimezone(ET).date()
    a = _date(start, "from") or today
    b = _date(end, "to") or a + dt.timedelta(days=DEFAULT_CALENDAR_DAYS)
    if b < a:
        raise ApiError(422, "BAD_RANGE", errors=["/to: before from"])
    if (b - a).days + 1 > MAX_CALENDAR_DAYS:
        raise ApiError(422, "BAD_RANGE", errors=[f"/to: at most {MAX_CALENDAR_DAYS} days"])
    return a, b


def _upstream_codes(r: httpx.Response) -> list[str]:
    try:
        err = r.json().get("error") or {}
        codes = [str(c) for c in (err.get("codes") or []) if isinstance(c, str) and CODE_RE.fullmatch(c)]
        detail = err.get("detail")
        if isinstance(detail, str) and CODE_RE.fullmatch(detail):
            codes.append(detail)
    except (ValueError, AttributeError):
        codes = []
    return codes[:8]


def calendar(state: AppState, start: str | None, end: str | None) -> dict[str, Any]:
    """market-data's validated calendar for [from, to], every date listed (a closed day with open/close null)."""
    a, b = calendar_range(state, start, end)
    try:
        with httpx.Client(
            timeout=httpx.Timeout(3.0),
            follow_redirects=False,
            trust_env=False,  # qd-internal: never through the egress proxy
            transport=state.calendar_transport,
        ) as c:
            r = c.get(state.runtime.calendar_url, params={"start": a.isoformat(), "end": b.isoformat()})
    except httpx.HTTPError as e:
        raise ApiError(503, "CALENDAR_UNAVAILABLE", "CALENDAR_UNAVAILABLE", "MARKET_DATA_UNREACHABLE") from e
    if r.status_code == 503:
        codes = _upstream_codes(r) or ["CALENDAR_UNAVAILABLE"]
        raise ApiError(503, codes[0], *codes)  # market-data's own words: CALENDAR_UNAVAILABLE, CALENDAR_NOT_COVERED...
    if r.status_code != 200:
        raise ApiError(503, "CALENDAR_UNAVAILABLE", "CALENDAR_UNAVAILABLE", f"MARKET_DATA_{r.status_code}"[:32])
    try:
        body = r.json()
        covers = body["covers"]
        lo, hi = dt.date.fromisoformat(covers["start"]), dt.date.fromisoformat(covers["end"])
        sessions = {str(x["date"]): x for x in body["sessions"]}
        fetched = str(body["fetched_at"])
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise ApiError(503, "CALENDAR_UNAVAILABLE", "CALENDAR_UNAVAILABLE", "UPSTREAM_SHAPE") from e
    if a < lo or b > hi:
        raise ApiError(503, "CALENDAR_NOT_COVERED")
    days = []
    d = a
    while d <= b:
        x = sessions.get(d.isoformat())
        days.append(
            {
                "date": d.isoformat(),
                "open": None if x is None else x.get("open"),
                "close": None if x is None else x.get("close"),
                "half_day": False if x is None else x.get("half_day"),
            }
        )
        d += dt.timedelta(days=1)
    doc = {"schema": "quantdesk/calendar@1", "as_of": fetched, "from": a.isoformat(), "to": b.isoformat(), "days": days}
    if problems := contracts.errors("calendar", doc):
        raise ApiError(503, "CALENDAR_UNAVAILABLE", "CALENDAR_UNAVAILABLE", "UPSTREAM_SHAPE", errors=problems)
    return doc


# ---- deliveries ---------------------------------------------------------------------------------------------------


def _latest_snapshots(state: AppState, s: Session) -> list[Snapshot]:
    """The newest snapshot of each account this api serves; a former account's snapshots stay stored and unserved."""
    out = []
    for ref in sorted(state.config.account_refs):
        row = s.execute(
            select(Snapshot).where(Snapshot.account_ref == ref).order_by(Snapshot.id.desc()).limit(1)
        ).scalar_one_or_none()
        if row is not None:
            out.append(row)
    return out


def deliveries(state: AppState, s: Session) -> dict[str, Any]:
    rows = _latest_snapshots(state, s)
    if not rows:
        raise ApiError(404, "NO_SNAPSHOT")
    now = state.now()
    out: list[dict[str, Any]] = []
    sources = []
    for row in rows:
        age = (now - row.received_at).total_seconds()
        listed = row.doc.get("deliveries")
        sources.append(
            {
                "account_ref": row.account_ref,
                "as_of": iso_utc(row.as_of),
                "age_s": round(age, 1),
                "stale": age > state.config.snapshot_stale_s,
                "reported": isinstance(listed, list),  # false: the producer does not send deliveries yet
            }
        )
        for d in listed or []:
            out.append({**d, "account_ref": row.account_ref})
    return {"deliveries": out, "sources": sources}


def account_fields(s: Session, snapshot_id: int) -> dict[str, Any]:
    """The account-level numbers of the snapshot an engine row came from; null when the producer did not send them."""
    row = s.get(Snapshot, snapshot_id)
    doc = row.doc if row is not None else {}
    return {"gross_usd": doc.get("gross_usd"), "broker_position_count": doc.get("broker_position_count")}


def snapshot_env(s: Session, snapshot_id: int) -> dict[str, Any]:
    """`{"env": ...}` as the snapshot sent it (`@2`), or nothing for a `@1` snapshot, which has none: the console then
    shows the environment as unknown. The value is passed on, never compared here (D-032)."""
    row = s.get(Snapshot, snapshot_id)
    if row is None or "env" not in row.doc:
        return {}
    return {"env": row.doc["env"]}


# ---- decisions ----------------------------------------------------------------------------------------------------


def decisions(state: AppState, s: Session, engine: str, day: str | None) -> dict[str, Any]:
    """Counts for one engine and New York session day, from the order events execution sent (an intent's id carries
    its session date). `intents`: intents received; `entries`: of them, entries; `accepted`: intents that reached the
    broker (a `sent` event); `filled`: intents with a fill; `refused`: the gateway's refusals by code (a `rejected`
    event with no client order id). Candidates and signals are the engine's own and are not sent to the api yet."""
    if engine not in state.config.engines:
        raise ApiError(404, "UNKNOWN_ENGINE")
    d = _date(day, "day") or state.now().astimezone(ET).date()
    prefix = f"qd-{engine}-{d:%Y%m%d}-"
    rows = s.execute(
        select(OrderEvent)
        .where(
            OrderEvent.engine == engine,
            OrderEvent.intent_id.startswith(prefix, autoescape=True),
            # Only the account this api serves, as /orders and /trades (D-032): on the day of a move the former
            # account's intents are not this account's decisions.
            OrderEvent.account_ref.in_(state.config.account_refs),
        )
        .order_by(OrderEvent.id)
    ).scalars()
    received: set[str] = set()
    entries: set[str] = set()
    sent: set[str] = set()
    filled: set[str] = set()
    refused: dict[str, str] = {}
    for e in rows:
        if e.event == "intent_received":
            received.add(e.intent_id)
            try:
                if json.loads(str(e.doc.get("raw") or "{}")).get("kind") == "entry":
                    entries.add(e.intent_id)
            except (ValueError, AttributeError):
                pass  # no intent in raw: counted as an intent, not as an entry
        elif e.event == "sent":
            sent.add(e.intent_id)
        elif e.event in ("fill", "partial_fill"):
            filled.add(e.intent_id)
        elif e.event == "rejected" and e.client_order_id is None and e.reason_code:
            refused.setdefault(e.intent_id, e.reason_code)  # the first refusal of an intent is its answer
    by_code: dict[str, int] = {}
    for code in refused.values():
        by_code[code] = by_code.get(code, 0) + 1
    return {
        "engine": engine,
        "day": d.isoformat(),
        "source": "order_events",
        "intents": len(received),
        "entries": len(entries),
        "accepted": len(sent),
        "filled": len(filled),
        "refused": len(refused),
        "refused_by_code": dict(sorted(by_code.items())),
        "candidates": NOT_IN_SNAPSHOT,
        "signals": NOT_IN_SNAPSHOT,
    }
