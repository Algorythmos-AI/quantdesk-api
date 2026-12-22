"""The read side: what the console and the engines ask for. Every function takes an open session and returns plain
data; routes decide who may call. Stored documents were validated and denylisted when they came in."""

from __future__ import annotations

import datetime as dt
import json
import re
from datetime import datetime
from typing import Any, Final

from quantdesk_core.ids import CLIENT_ORDER_ID_RE
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quantdesk_api import audit, desk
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


def _age_s(now: datetime, r: SnapshotEngine) -> float:
    """As old as the older of when the state was true and when it arrived: a late snapshot (a backlog flush, a retry
    after an outage) is never shown as current, and neither is one whose as_of runs ahead of our clock."""
    return (now - min(r.as_of, r.received_at)).total_seconds()


def snapshot_of(state: AppState, s: Session, engine: str) -> dict[str, Any]:
    now = state.now()
    # Only the account this api serves (D-032: one at a time). A former account's row is kept for the record, takes no
    # new snapshot (ingest refuses its ref) and so only ever ages: served, it would read as a late source for good.
    rows = list(
        s.execute(
            select(SnapshotEngine).where(
                SnapshotEngine.engine == engine, SnapshotEngine.account_ref.in_(state.config.account_refs)
            )
        ).scalars()
    )
    if not rows:
        raise ApiError(404, "NO_SNAPSHOT")
    out = []
    for r in rows:
        age = _age_s(now, r)
        out.append(
            {
                "account_ref": r.account_ref,
                "engine": engine,
                "as_of": iso_utc(r.as_of),
                "age_s": round(age, 1),
                "stale": age > state.config.snapshot_stale_s,  # a stale source is never shown as current
                "state": r.state,
                "account": desk.account_fields(s, r.snapshot_id),
                **desk.snapshot_env(s, r.snapshot_id),
            }
        )
    return {"snapshots": out}


def orders(
    state: AppState, s: Session, engine: str | None, intent_id: str | None, before_id: int | None, limit: int
) -> dict[str, Any]:
    # Only the account this api serves, as for snapshots (D-032): a former account's events are kept for the record and
    # are not this account's order history.
    q = (
        select(OrderEvent)
        .where(OrderEvent.account_ref.in_(state.config.account_refs))
        .order_by(OrderEvent.id.desc())
        .limit(min(max(limit, 1), 500))
    )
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
        doc["raw"] = None  # the broker's order (ids, symbol, times): stored for the record, never served
        events.append({"id": r.id, "event": doc})
    return {"events": events, "next_before_id": rows[-1].id if rows else None}


def positions(state: AppState, s: Session) -> dict[str, Any]:
    now = state.now()
    out = []
    for r in s.execute(
        select(SnapshotEngine).where(SnapshotEngine.account_ref.in_(state.config.account_refs))
    ).scalars():
        age = _age_s(now, r)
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


CLOSING_LEGS: Final = frozenset({"p", "x", "f"})  # protect, exit, flatten: the orders that close what an entry opened
FILLS: Final = ("fill", "partial_fill")
STOP_RESTING: Final = frozenset({"protected", "rerested"})  # execution's H4 rows: a stop rests, named by its broker id
MAX_TRADES: Final = 500


def _last_fill(events: list[OrderEvent]) -> tuple[float, float] | None:
    """(qty, avg price) of one order from its newest fill event (a fill event carries the order's running quantity)."""
    fills = [e for e in events if e.event in FILLS and e.qty_filled and e.avg_price]
    if not fills:
        return None
    last = max(fills, key=lambda e: e.seq)
    return float(last.qty_filled or 0), float(last.avg_price or 0)


def trades(state: AppState, s: Session, engine: str | None, since: dt.datetime, limit: int) -> dict[str, Any]:
    """Booked trades derived from order events alone, newest close first.

    An intent's orders share its id: the entry order's client id ends `-e<n>`, and what closes it (`-p` protective stop,
    `-x` exit, `-f` flatten) carries the same intent id. A trade is booked when closing fills reach the entry's filled
    quantity. Realised dollars = (closing value - entry value) for a buy, the reverse for a sell, times 100 for an
    option; R = dollars / the intent's `risk.max_loss_usd`, read from the `intent_received` event, whose `raw` is the
    intent as a JSON string. A broker-made OTO stop leg has no client id of ours: its fill rows come with a null client
    order id and the leg's broker order id, and that leg is a closing one too (one leg per broker id; a null-id fill
    without a broker id names no order and closes nothing). Such a fill closes the trade only when its broker id is the
    trade's own stop, as the trade's `protected` or `rerested` row names it; any other is an orphan and is not booked.
    Without that intent, side and risk are unknown, and when the closing fills exceed what the entry filled some fill is
    not this trade's: either way the trade is counted in `unpriced` and not listed (never guessed).

    Only the account this api serves (D-032): a former account's fills are kept in the table and are neither listed nor
    counted here, so one account's realised dollars never stand in another's blotter.
    """
    served = OrderEvent.account_ref.in_(state.config.account_refs)
    q = select(OrderEvent.intent_id).where(OrderEvent.event.in_(FILLS), OrderEvent.ts >= since, served)
    if engine:
        q = q.where(OrderEvent.engine == engine)
    # The intents whose newest fill is newest (fill time, then arrival): past the cap, those with the oldest fills are
    # left out, never an arbitrary set, and the list below is sorted by the same time.
    filled = (
        q.group_by(OrderEvent.intent_id)
        .order_by(func.max(OrderEvent.ts).desc(), func.max(OrderEvent.id).desc())
        .limit(MAX_TRADES * 4)
        .subquery("filled")
    )
    # One statement for every event of those intents (the intent index joins them), in intent then arrival order.
    by_intent: dict[str, list[OrderEvent]] = {}
    for ev in s.execute(
        select(OrderEvent)
        .join(filled, OrderEvent.intent_id == filled.c.intent_id)
        .where(served)
        .order_by(OrderEvent.intent_id, OrderEvent.id)
    ).scalars():
        by_intent.setdefault(ev.intent_id, []).append(ev)
    out: list[dict[str, Any]] = []
    unpriced = open_ = 0
    for intent_id in sorted(by_intent):
        evs = by_intent[intent_id]
        legs: dict[str, list[OrderEvent]] = {}
        stops: dict[str, list[OrderEvent]] = {}  # broker-made OTO stop legs, by the broker's order id
        # the trade's own stop, as execution's H4 rows name it by the stop order's broker id
        own_stops = {e.broker_order_id for e in evs if e.event in STOP_RESTING and e.broker_order_id}
        for e in evs:
            m = CLIENT_ORDER_ID_RE.fullmatch(e.client_order_id or "")
            if m:
                legs.setdefault(m.group(0), []).append(e)
            elif e.client_order_id is None and e.event in FILLS and e.broker_order_id in own_stops:
                stops.setdefault(e.broker_order_id, []).append(e)  # any other null-cid fill is an orphan: not booked
        entry = [
            (_last_fill(v), v)
            for k, v in legs.items()
            if CLIENT_ORDER_ID_RE.fullmatch(k) and k.split("-")[-1][0] == "e"
        ]
        closing = [(_last_fill(v), v) for k, v in legs.items() if k.split("-")[-1][0] in CLOSING_LEGS]
        closing += [(_last_fill(v), v) for v in stops.values()]
        entry_fills = [f for f, _ in entry if f]
        close_fills = [f for f, _ in closing if f]
        if not entry_fills:
            # Closing fills with no entry fill among the served account's events (an intent opened under a former
            # account ref and closed under this one): some fill is not here, so it is counted and never priced.
            if close_fills:
                unpriced += 1
            continue
        qty = sum(q_ for q_, _ in entry_fills)
        closed_qty = sum(q_ for q_, _ in close_fills)
        if closed_qty < qty:
            open_ += 1
            continue
        intent = _intent_of(evs)
        if intent is None or closed_qty > qty:  # more closed than held: some fill is not this trade's, so no figure
            unpriced += 1
            continue
        entry_val = sum(q_ * p for q_, p in entry_fills)
        close_val = sum(q_ * p for q_, p in close_fills)
        mult = 100.0 if intent.get("asset_class") == "option" else 1.0
        usd = (close_val - entry_val if intent.get("side") == "buy" else entry_val - close_val) * mult
        risk = float((intent.get("risk") or {}).get("max_loss_usd") or 0)
        closed_at = max(e.ts for _, v in closing for e in v if e.event in FILLS)
        first = evs[0]
        out.append(
            {
                "intent_id": intent_id,
                "engine": first.engine,
                "asset_class": intent.get("asset_class"),
                "symbol": intent.get("symbol"),
                "side": intent.get("side"),
                "qty": qty,
                "entry_avg": round(entry_val / qty, 6),
                "exit_avg": round(close_val / closed_qty, 6),
                "realised_usd": round(usd, 2),
                "max_loss_usd": risk or None,
                "r": round(usd / risk, 4) if risk > 0 else None,
                "closed_at": iso_utc(closed_at),
            }
        )
    out.sort(key=lambda t: t["closed_at"], reverse=True)
    return {
        "since": iso_utc(since),
        "trades": out[: min(max(limit, 1), MAX_TRADES)],
        "open": open_,
        "unpriced": unpriced,
    }


def _intent_of(evs: list[OrderEvent]) -> dict[str, Any] | None:
    for e in sorted(evs, key=lambda e: e.seq):
        if e.event == "intent_received" and e.doc.get("raw"):
            try:
                doc = json.loads(e.doc["raw"])
            except ValueError:
                return None
            if isinstance(doc, dict) and doc.get("kind") == "entry" and isinstance(doc.get("risk"), dict):
                return doc
    return None
