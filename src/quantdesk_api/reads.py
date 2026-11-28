"""The read side: what the console and the engines ask for. Every function takes an open session and returns plain
data; routes decide who may call. Stored documents were validated and denylisted when they came in."""

from __future__ import annotations

import re
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from quantdesk_api import audit
from quantdesk_api import focus as focus_rules
from quantdesk_api.errors import ApiError
from quantdesk_api.models import AuditRow, OrderEvent, PremarketCheck, ResearchReport, RoutineDocument, SnapshotEngine
from quantdesk_api.state import AppState
from quantdesk_api.timeutil import iso_utc

DATE_RE: Final = re.compile(r"\d{4}-\d{2}-\d{2}")
KINDS: Final = ("radar", "options", "journal")


def latest_routine(s: Session, doc: str) -> RoutineDocument | None:
    return s.execute(
        select(RoutineDocument).where(RoutineDocument.doc == doc).order_by(RoutineDocument.id.desc()).limit(1)
    ).scalar_one_or_none()


def focus(s: Session) -> dict[str, Any]:
    """What the options clone reads: the newest options edition's focus names by rank and its session, in the shape the
    production dashboard's `/api/focus` returned (`session`, `items`). Nothing else of the edition leaves through here."""
    row = latest_routine(s, "options")
    if row is None:
        raise ApiError(404, "NO_EDITION")
    body = row.body
    items = [
        {"symbol": i["symbol"], "rank": i["rank"], "bias": i["bias"]}
        for i in ((body.get("focus") or {}).get("items") or [])
    ]
    items.sort(key=lambda i: i["rank"])
    return {"session": body["session"], "items": items, "as_of": body["as_of"]}


def edition(s: Session, day: str, kind: str) -> dict[str, Any]:
    if kind not in KINDS:
        raise ApiError(404, "NOT_FOUND")
    if not DATE_RE.fullmatch(day):
        raise ApiError(422, "BAD_DATE")
    row = s.execute(
        select(RoutineDocument)
        .where(RoutineDocument.doc == kind, RoutineDocument.session == day)
        .order_by(RoutineDocument.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if row is None:
        raise ApiError(404, "NO_EDITION")
    body = row.body
    if kind == "options":
        kept = s.get(PremarketCheck, day)
        body = focus_rules.with_premarket(body, kept.check if kept else None)
    return {"kind": kind, "session": day, "edition": body}


def snapshot_of(state: AppState, s: Session, engine: str) -> dict[str, Any]:
    now = state.now()
    rows = list(s.execute(select(SnapshotEngine).where(SnapshotEngine.engine == engine)).scalars())
    if not rows:
        raise ApiError(404, "NO_SNAPSHOT")
    out = []
    for r in rows:
        age = (now - r.received_at).total_seconds()
        out.append(
            {
                "account_ref": r.account_ref,
                "engine": engine,
                "as_of": iso_utc(r.as_of),
                "age_s": round(age, 1),
                "stale": age > state.config.snapshot_stale_s,  # a stale source is never shown as current
                "state": r.state,
            }
        )
    return {"snapshots": out}


def orders(
    s: Session, engine: str | None, intent_id: str | None, before_id: int | None, limit: int, with_raw: bool
) -> dict[str, Any]:
    q = select(OrderEvent).order_by(OrderEvent.id.desc()).limit(min(max(limit, 1), 500))
    if engine:
        q = q.where(OrderEvent.engine == engine)
    if intent_id:
        q = q.where(OrderEvent.intent_id == intent_id)
    if before_id:
        q = q.where(OrderEvent.id < before_id)
    rows = list(s.execute(q).scalars())
    events = []
    for r in rows:
        doc = dict(r.doc)
        if not with_raw:
            doc["raw"] = None  # up to 64 KB each: asked for by intent, not in a list
        events.append({"id": r.id, "event": doc})
    return {"events": events, "next_before_id": rows[-1].id if rows else None}


def positions(state: AppState, s: Session) -> dict[str, Any]:
    now = state.now()
    out = []
    for r in s.execute(select(SnapshotEngine)).scalars():
        age = (now - r.received_at).total_seconds()
        for p in r.state.get("positions", []):
            out.append(
                {
                    "engine": r.engine,
                    "account_ref": r.account_ref,
                    "as_of": iso_utc(r.as_of),
                    "stale": age > state.config.snapshot_stale_s,
                    **p,
                }
            )
    return {"positions": out}


def audit_rows(s: Session, before_seq: int | None, limit: int) -> dict[str, Any]:
    q = select(AuditRow).order_by(AuditRow.seq.desc()).limit(min(max(limit, 1), 500))
    if before_seq:
        q = q.where(AuditRow.seq < before_seq)
    rows = list(s.execute(q).scalars())
    seq, head = audit.head(s)
    lo, hi = (rows[-1].seq, rows[0].seq) if rows else (1, 0)
    breaks = audit.verify(s, start=lo, stop=hi) if rows else []
    return {
        "head": {"seq": seq, "hash": head},
        "window_ok": not breaks,
        "rows": [
            {"seq": r.seq, "ts": r.ts, "actor": r.actor, "action": r.action, "account_ref": r.account_ref, "scope": r.scope,
             "engine": r.engine, "payload": r.payload, "prev_hash": r.prev_hash, "hash": r.hash}
            for r in rows
        ],
    }  # fmt: skip


def reports(s: Session, kind: str, engine: str | None, limit: int) -> dict[str, Any]:
    q = (
        select(ResearchReport)
        .where(ResearchReport.kind == kind)
        .order_by(ResearchReport.id.desc())
        .limit(min(max(limit, 1), 100))
    )
    if engine:
        q = q.where(ResearchReport.engine == engine)
    return {"kind": kind, "reports": [r.body for r in s.execute(q).scalars()]}
