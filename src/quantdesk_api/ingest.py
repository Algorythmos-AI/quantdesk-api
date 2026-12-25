# Ported from trading-lab-research@96b66c09 dashboard/src/lib/ingest.ts (check order, per-key scope, run_id/as_of ordering, ahead-of-clock refusal #723); changes: Python, Postgres, core's contracts and header names, per-document stores.
"""`POST /ingest/{doc}`: what the machines send.

Order of checks, each before the next: size cap (streamed), signature and replay window, JSON, the key's scope, the
contract and the denylist, the clock, the ordering, then one idempotent write.

The document is chosen by the path, and the path is not signed, so the body's own `schema` constant must match it
(a radar edition cannot be filed as an options edition by changing the URL). `order_events` takes one event or a list
of up to 500 and stores all or none. Verdicts and their status codes: stored/duplicate 200; older and conflict 409
(senders count a 409 as delivered); invalid and ahead-of-clock 422.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import dataclass
from typing import Any, Final

from quantdesk_core.errors import FailClosedError
from quantdesk_core.ids import canonical_json
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from quantdesk_api import audit, contracts, control, focus, standing, suspended
from quantdesk_api.db import lock
from quantdesk_api.denylist import find_denied
from quantdesk_api.errors import ApiError
from quantdesk_api.logs import log_event
from quantdesk_api.models import (
    AuditRow,
    HealthBeat,
    OrderEvent,
    PremarketCheck,
    ResearchReport,
    RoutineDocument,
    Snapshot,
    SnapshotEngine,
)
from quantdesk_api.ordering import Incoming, Stored, Verdict, decide
from quantdesk_api.security import Machine
from quantdesk_api.state import AppState
from quantdesk_api.timeutil import is_ahead, order_instant

MAX_BODY: Final = 3_500_000
MAX_EVENTS: Final = 500
ROUTINE_AHEAD: Final = dt.timedelta(seconds=600)  # a research routine's clock is not ours: production's allowance
SERVICE_AHEAD: Final = dt.timedelta(seconds=60)  # our own services are chrony-synced
CONTRACT_OF: Final = {
    "radar": "ingest_radar",
    "options": "ingest_options_edition",
    "journal": "ingest_journal",
    "snapshot": "snapshot",
    "order_events": "order_event",
    "health": "health",
    "disarm": "control",
    "research": "report",
    "arm_taken": "arm_taken",
    "auto_suspended": "auto_suspended",
}
SCHEMA_OF: Final = {
    "radar": "stocksdelta/radar",
    "options": "stocksdelta/options",
    "journal": "stocksdelta/journal",
    "snapshot": "quantdesk/snapshot@2",
    "order_events": "quantdesk/order_event@1",
    "health": "quantdesk/health@1",
    "disarm": "quantdesk/control@1",
    "research": "quantdesk/research-report",  # or the api-local gate report, "quantdesk/research_report@1"
    "arm_taken": "quantdesk/arm_taken@1",  # api-local
    "auto_suspended": "quantdesk/auto_suspended@1",  # api-local
}
GATE_SCHEMA: Final = "quantdesk/research_report@1"
# For one release (core 0.4.0, D-032) an old execution's snapshot, without `env`, is taken too, against its own frozen
# contract: the deploy window refuses nothing. It is stored and served as sent, so its environment reads as unknown.
SNAPSHOT_V1: Final = "quantdesk/snapshot@1"
AHEAD_ERROR: Final = "/as_of: is ahead of the server's clock"


@dataclass(frozen=True)
class Outcome:
    http: int
    status: str
    body: dict[str, Any]


def sha_of(doc: object) -> str:
    try:
        return hashlib.sha256(canonical_json(doc).encode("utf-8")).hexdigest()
    except FailClosedError as e:
        raise ApiError(422, "INVALID", errors=["/: not canonical JSON"]) from e


def problems_for(doc: str, data: object) -> list[str]:
    """Every way `data` is refused for `doc`: denylisted keys, the schema constant, the contract. Paths only."""
    out = [f"{p}: key is not allowed to be published" for p in find_denied(data)]
    items: list[tuple[str, object]]
    if doc == "order_events":
        if isinstance(data, list):
            if not data or len(data) > MAX_EVENTS:
                return [f"/: between 1 and {MAX_EVENTS} events"]
            items = [(f"/{i}", d) for i, d in enumerate(data)]
        else:
            items = [("", data)]
    else:
        items = [("", data)]
    for prefix, item in items:
        schema = item.get("schema") if isinstance(item, dict) else None
        contract = CONTRACT_OF[doc]
        if doc == "research" and schema == GATE_SCHEMA:
            contract = "research_report"
        elif doc == "snapshot" and schema == SNAPSHOT_V1:
            contract = "snapshot_v1"
        elif schema != SCHEMA_OF[doc]:
            out.append(f"{prefix}/schema: const")
            continue
        elif doc == "research":
            contract = "report"
        out += [f"{prefix}{e}" for e in contracts.errors(contract, item)]
    if doc == "disarm" and isinstance(data, dict) and data.get("type") != "disarm":
        out.append("/type: const")
    return out[:10]


def _verdict_outcome(v: Verdict, identity: str) -> Outcome | None:
    """The answer for every verdict except a store; None when the caller should write."""
    if v is Verdict.DUPLICATE:
        return Outcome(200, "duplicate", {"status": "duplicate", "run_id": identity})
    if v is Verdict.OLDER:
        return Outcome(409, "older", {"status": "older", "run_id": identity})
    if v is Verdict.CONFLICT:
        return Outcome(409, "conflict", {"status": "conflict", "run_id": identity})
    if v is Verdict.AHEAD:
        raise ApiError(422, "AHEAD_OF_CLOCK", errors=[AHEAD_ERROR])
    if v is Verdict.INVALID:
        raise ApiError(422, "INVALID", errors=["/as_of: must be a timestamp"])
    return None


def _need_account(state: AppState, ref: object) -> str:
    if not isinstance(ref, str) or ref not in state.config.account_refs:
        raise ApiError(422, "UNKNOWN_ACCOUNT_REF")
    return ref


# The gateway's own trades: it closes a delivered position (an exercise or assignment) under this name, which is no
# engine of `config.engines` (nothing arms or kills it, and it has no snapshot row). Its order events are the record of
# those closes; refused, they would hold every later event behind them (the publisher never passes over this refusal).
GATEWAY_ENGINE: Final = "execution"


def _need_engine(state: AppState, engine: object) -> str:
    if not isinstance(engine, str) or engine not in state.config.engines:
        raise ApiError(422, "UNKNOWN_ENGINE")
    return engine


def _insert(session: Session, row: object) -> bool:
    """Add `row` in a savepoint; False when a unique constraint refused it (another writer got there first)."""
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError:
        return False
    return True


# ---- routine documents (radar, options edition, journal) ---------------------------------------------------------


def _store_routine(
    state: AppState, s: Session, doc: str, data: dict[str, Any], key: Machine, now: dt.datetime
) -> Outcome:
    run_id, as_of = data.get("run_id"), data.get("as_of")
    if not isinstance(run_id, str) or not run_id or not isinstance(as_of, str) or order_instant(as_of) is None:
        raise ApiError(422, "INVALID", errors=["/run_id and /as_of must be set; as_of must be a timestamp"])
    day = {"radar": data.get("edition_date"), "options": data.get("session"), "journal": as_of[:10]}[doc]
    if not isinstance(day, str):
        raise ApiError(422, "INVALID", errors=["/session: must be a date"])
    sha = sha_of(data)
    lock(s, f"ingest:{doc}")
    latest = s.execute(
        select(RoutineDocument).where(RoutineDocument.doc == doc).order_by(RoutineDocument.id.desc()).limit(1)
    ).scalar_one_or_none()
    stored = Stored(latest.run_id, latest.sha256, latest.as_of) if latest else None
    verdict = decide(Incoming(run_id, sha, as_of, order_instant(as_of)), stored, now, ROUTINE_AHEAD)
    if doc == "options" and verdict not in (Verdict.AHEAD, Verdict.INVALID):
        _keep_premarket(s, data)  # before the write and whatever its answer, as production does
        s.commit()
    if (out := _verdict_outcome(verdict, run_id)) is not None:
        return out
    if doc == "options" and focus.focus_frozen(day, now):
        held = latest.body if latest is not None and latest.session == day else _held_for(s, day)
        if held is not None and not focus.same_apart_from_premarket(held, data):
            s.commit()  # the kept pre-market check stays
            return Outcome(409, "frozen", {"status": "frozen", "run_id": run_id})
    row = RoutineDocument(
        doc=doc, run_id=run_id, as_of=order_instant(as_of), session=day, sha256=sha, received_at=now, key_id=key.key_id,
        body=data,
    )  # fmt: skip
    if not _insert(s, row):  # the same run id with other content, later than the newest: never overwritten
        return Outcome(409, "conflict", {"status": "conflict", "run_id": run_id})
    s.commit()
    return Outcome(
        200, verdict.value, {"status": "stored", "run_id": run_id, "superseded_ahead": verdict is Verdict.SUPERSEDE}
    )


def _held_for(s: Session, day: str) -> dict[str, Any] | None:
    row = s.execute(
        select(RoutineDocument)
        .where(RoutineDocument.doc == "options", RoutineDocument.session == day)
        .order_by(RoutineDocument.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    return row.body if row else None


def _keep_premarket(s: Session, data: dict[str, Any]) -> None:
    check, session_day = focus.premarket_of(data), data.get("session")
    instant = order_instant((check or {}).get("as_of"))
    if check is None or instant is None or not isinstance(session_day, str):
        return
    cur = s.get(PremarketCheck, session_day)
    if cur is None:
        s.add(PremarketCheck(session=session_day, as_of=instant, check=check))
    elif instant > cur.as_of:
        cur.as_of, cur.check = instant, check


# ---- snapshots ----------------------------------------------------------------------------------------------------


def _store_snapshot(state: AppState, s: Session, data: dict[str, Any], key: Machine, now: dt.datetime) -> Outcome:
    ref = _need_account(state, data.get("account_ref"))
    engines = data["engines"]
    names = [_need_engine(state, e["engine"]) for e in engines]
    if len(set(names)) != len(names):
        raise ApiError(422, "INVALID", errors=["/engines: an engine is listed twice"])
    as_of = str(data["as_of"])
    sha = sha_of(data)
    lock(s, f"ingest:snapshot:{ref}")
    latest = s.execute(
        select(Snapshot).where(Snapshot.account_ref == ref).order_by(Snapshot.id.desc()).limit(1)
    ).scalar_one_or_none()
    stored = Stored(latest.sha256, latest.sha256, latest.as_of) if latest else None
    verdict = decide(Incoming(sha, sha, as_of, order_instant(as_of)), stored, now, SERVICE_AHEAD)
    if (out := _verdict_outcome(verdict, "snapshot")) is not None:
        return out
    instant = order_instant(as_of)
    assert instant is not None  # decide() returned STORE, so it parsed
    row = Snapshot(account_ref=ref, as_of=instant, sha256=sha, received_at=now, key_id=key.key_id, doc=data)
    s.add(row)
    s.flush()
    for e in engines:
        cur = s.get(SnapshotEngine, (ref, e["engine"]))
        if cur is None:
            s.add(
                SnapshotEngine(
                    account_ref=ref, engine=e["engine"], snapshot_id=row.id, as_of=instant, received_at=now, state=e
                )
            )
        else:
            cur.snapshot_id, cur.as_of, cur.received_at, cur.state = row.id, instant, now, e
    s.commit()
    return Outcome(200, "stored", {"status": "stored", "as_of": as_of})


# ---- order events -------------------------------------------------------------------------------------------------


def _store_events(state: AppState, s: Session, data: object, key: Machine, now: dt.datetime) -> Outcome:
    events: list[dict[str, Any]] = data if isinstance(data, list) else [data]  # type: ignore[list-item]
    plan: list[tuple[dict[str, Any], str]] = []
    seen: dict[tuple[str, str, int], str] = {}
    for ev in events:
        _need_account(state, ev["account_ref"])
        if ev["engine"] != GATEWAY_ENGINE:
            _need_engine(state, ev["engine"])
        if is_ahead(ev["ts"], now, SERVICE_AHEAD):
            raise ApiError(422, "AHEAD_OF_CLOCK", errors=["/ts: is ahead of the server's clock"])
        k = (ev["engine"], ev["intent_id"], ev["seq"])
        sha = sha_of(ev)
        if k in seen:
            if seen[k] != sha:
                return Outcome(409, "conflict", {"status": "conflict", "stored": 0, "duplicates": 0, "conflicts": 1})
            continue
        seen[k] = sha
        plan.append((ev, sha))
    for _attempt in range(2):
        new: list[OrderEvent] = []
        dups = conflicts = 0
        for ev, sha in plan:
            cur = s.execute(
                select(OrderEvent.sha256).where(
                    OrderEvent.engine == ev["engine"],
                    OrderEvent.intent_id == ev["intent_id"],
                    OrderEvent.seq == ev["seq"],
                )
            ).scalar_one_or_none()
            if cur is None:
                instant = order_instant(ev["ts"])
                assert instant is not None  # the contract's pattern guarantees a zone
                new.append(
                    OrderEvent(
                        engine=ev["engine"], intent_id=ev["intent_id"], seq=ev["seq"], account_ref=ev["account_ref"],
                        event=ev["event"], client_order_id=ev["client_order_id"], broker_order_id=ev["broker_order_id"],
                        broker_status=ev["broker_status"], qty_filled=ev["qty_filled"], avg_price=ev["avg_price"],
                        reason_code=ev["reason_code"], ts=instant, received_at=now, key_id=key.key_id, sha256=sha, doc=ev,
                    )
                )  # fmt: skip
            elif cur == sha:
                dups += 1
            else:
                conflicts += 1
        if conflicts:
            s.rollback()
            return Outcome(
                409, "conflict", {"status": "conflict", "stored": 0, "duplicates": dups, "conflicts": conflicts}
            )
        try:
            with s.begin_nested():
                s.add_all(new)
                s.flush()
        except IntegrityError:  # another writer stored one of them between our read and our write: look again
            s.expire_all()
            continue
        s.commit()
        return Outcome(
            200,
            "stored" if new else "duplicate",
            {"status": "stored" if new else "duplicate", "stored": len(new), "duplicates": dups, "conflicts": 0},
        )
    raise ApiError(503, "CONFLICT")


# ---- health -------------------------------------------------------------------------------------------------------


def _store_health(state: AppState, s: Session, data: dict[str, Any], key: Machine, now: dt.datetime) -> Outcome:
    service = data["service"]
    if service not in key.scope.services:
        log_event("ingest", outcome="refused", code="KEY_SCOPE", key_id=key.key_id, doc="health", service=service)
        raise ApiError(403, "KEY_SCOPE")
    sha = sha_of(data)
    lock(s, f"ingest:health:{service}")
    cur = s.get(HealthBeat, service)
    stored = Stored(cur.sha256, cur.sha256, cur.ts) if cur else None
    verdict = decide(Incoming(sha, sha, data["ts"], order_instant(data["ts"])), stored, now, SERVICE_AHEAD)
    if (out := _verdict_outcome(verdict, service)) is not None:
        return out
    instant = order_instant(data["ts"])
    assert instant is not None
    status, version, digest = data["status"], data["version"], data.get("contracts_sha256")
    if cur is None:
        s.add(
            HealthBeat(
                service=service,
                status=status,
                version=version,
                contracts_sha256=digest,
                ts=instant,
                received_at=now,
                sha256=sha,
                doc=data,
            )
        )
    else:
        cur.status, cur.version, cur.contracts_sha256 = status, version, digest
        cur.ts, cur.received_at, cur.sha256, cur.doc = instant, now, sha, data
    s.commit()
    return Outcome(200, "stored", {"status": "stored", "service": service})


# ---- disarm from a service (a latch, a journal failure, ...) -----------------------------------------------------


def _store_disarm(state: AppState, s: Session, data: dict[str, Any], key: Machine, now: dt.datetime) -> Outcome:
    ref = _need_account(state, data["account_ref"])
    if is_ahead(data["ts"], now, SERVICE_AHEAD):
        raise ApiError(422, "AHEAD_OF_CLOCK", errors=["/ts: is ahead of the server's clock"])
    payload = {"record": data, "via": key.key_id}
    text = canonical_json(payload)
    lock(s, "ingest:disarm")
    same = s.execute(
        select(AuditRow.seq).where(AuditRow.action == "disarm", AuditRow.payload == text).limit(1)
    ).scalar_one_or_none()
    if same is not None:
        return Outcome(200, "duplicate", {"status": "duplicate"})
    try:
        row = audit.append(s, now=now, actor=data["actor"], action="disarm", payload=payload, account_ref=ref)
        s.commit()
    except audit.AuditError as e:
        raise ApiError(503, "AUDIT_UNAVAILABLE") from e
    return Outcome(200, "stored", {"status": "stored", "audit_seq": row.seq})


# ---- the take of an automatic arming ------------------------------------------------------------------------------


def _store_arm_taken(state: AppState, s: Session, data: dict[str, Any], key: Machine) -> Outcome:
    """The order service's word on one automatic arming. A noted report is a row of the audit chain and is answered
    200; it is not a disarm and stops no standing yes, and a noted refusal withdraws the arming in the same
    transaction. A report the api does not note is answered 422 and leaves no `arm_taken` row, so the order service
    never reads a take as noted that the api does not hold:

        NO_SUCH_ARMING         no automatic arming of that account, day and `issued_at`
        NOT_TAKEN_BY_DEADLINE  it arrived at or after 09:59 New York of the arming's day, by this api's clock (never
                               the report's): any take, whatever was noted before, and a refusal of an arming the
                               api no longer lets stand
        ARMING_WITHDRAWN       before that, for an arming the api no longer lets stand: it was refused or withdrawn,
                               it is not the arming served now (a disarm or the owner's own arm came after it), or,
                               for a take, a kill is in force or the yes it was made under is not the one that
                               stands now (a revoke, a disarm, a kill or a kill clear after it, a change of the
                               kill folder, a newer yes), or this api does not serve it: it runs as another
                               environment than the paper account's, or its clock stands before the arming's own time

    A refusal of the arming the api still lets stand is noted at any time up to the arming's end, the session's close:
    the order service holds nothing any more, so an arming still served would only block the owner's own.
    """
    ref = _need_account(state, data["account_ref"])
    lock(s, "audit")  # before the clock is read: a report's time and its place in the chain cannot disagree
    now = state.now()
    if is_ahead(data["ts"], now, SERVICE_AHEAD):
        raise ApiError(422, "AHEAD_OF_CLOCK", errors=["/ts: is ahead of the server's clock"])
    arm = control.automatic_arming(s, ref, data["ny_date"], data["issued_at"])
    take = control.auto_take(s, arm, now) if arm is not None else None
    if arm is None or take is None:
        raise ApiError(422, "NO_SUCH_ARMING")
    payload = {"record": data, "via": key.key_id, "arm_seq": arm.seq}
    text = canonical_json(payload)
    try:
        why = _not_noted(state, s, ref, arm, take, data["taken"] is True, now)
        if why is None:
            same = s.execute(
                select(AuditRow.seq).where(AuditRow.action == "arm_taken", AuditRow.payload == text).limit(1)
            ).scalar_one_or_none()
            if same is not None:
                return Outcome(200, "duplicate", {"status": "duplicate"})
            row = audit.append(s, now=now, actor=key.key_id, action="arm_taken", payload=payload, account_ref=ref)
        standing.record_withdrawals(state, s, now)  # the refusal's own, or one that was due and not yet recorded
        s.commit()
    except audit.AuditError as e:
        raise ApiError(503, "AUDIT_UNAVAILABLE") from e
    if why is not None:
        raise ApiError(422, why)
    return Outcome(200, "stored", {"status": "stored", "audit_seq": row.seq})


def _not_noted(
    state: AppState, s: Session, ref: str, arm: AuditRow, take: control.Take, taken: bool, now: dt.datetime
) -> str | None:
    """Why the api does not note a report about `arm`; None when it does."""
    if take.deadline is None:
        return "ARMING_WITHDRAWN"
    late = now >= take.deadline
    if taken and late:
        return "NOT_TAKEN_BY_DEADLINE"
    # A refusal is judged by the chain alone: it is noted also for an arming whose yes is gone, which nobody is served.
    served = control.arm_state(state, s, ref, now) if taken else control.arm_on_chain(s, ref, now)[0]
    if take.withdrawn or not served["armed"] or served["seq"] != arm.seq:
        return "NOT_TAKEN_BY_DEADLINE" if late else "ARMING_WITHDRAWN"
    if taken and not control.own_yes_stands(state, s, arm):
        return "ARMING_WITHDRAWN"
    return None


# ---- the order service's suspended marker -------------------------------------------------------------------------


def _store_auto_suspended(state: AppState, data: dict[str, Any]) -> Outcome:
    """What the order service's marker says, held for `auto.switch` (`suspended.py`). It stops nothing, starts nothing
    and leaves no row."""
    _need_account(state, data["account_ref"])
    status = suspended.hold(state, data, sha_of(data))
    return Outcome(200 if status in ("stored", "duplicate") else 409, status, {"status": status})


# ---- research reports ---------------------------------------------------------------------------------------------


def _store_research(state: AppState, s: Session, data: dict[str, Any], key: Machine, now: dt.datetime) -> Outcome:
    if data["schema"] == GATE_SCHEMA:
        run_id, as_of, session_day, engine = data["run_id"], data["as_of"], data["session"], data["engine"]
    else:  # research's own report: one per kind, engine and generation time
        as_of, engine = data["generated_at"], data["engine"]
        run_id, session_day = f"{data['kind']}-{engine}-{as_of}", as_of[:10]
    if engine is not None:
        _need_engine(state, engine)
    sha = sha_of(data)
    lock(s, "ingest:research")
    cur = s.execute(
        select(ResearchReport).where(ResearchReport.kind == data["kind"], ResearchReport.run_id == run_id)
    ).scalar_one_or_none()
    stored = Stored(cur.run_id, cur.sha256, cur.as_of) if cur else None
    # a report is history, not a replacement: there is no "older" refusal, only duplicate, conflict and ahead
    verdict = decide(Incoming(run_id, sha, as_of, order_instant(as_of)), stored, now, ROUTINE_AHEAD)
    if verdict is Verdict.OLDER:
        verdict = Verdict.STORE
    if (out := _verdict_outcome(verdict, run_id)) is not None:
        return out
    instant = order_instant(as_of)
    assert instant is not None
    row = ResearchReport(
        kind=data["kind"], run_id=run_id, as_of=instant, engine=engine, session=session_day, sha256=sha,
        received_at=now, key_id=key.key_id, body=data,
    )  # fmt: skip
    if not _insert(s, row):
        return Outcome(409, "conflict", {"status": "conflict", "run_id": run_id})
    s.commit()
    return Outcome(200, "stored", {"status": "stored", "run_id": run_id})


# ---- the route's body ---------------------------------------------------------------------------------------------


def ingest(state: AppState, doc: str, body: bytes, key: Machine) -> Outcome:
    """Everything after the signature: JSON, scope, contract and denylist, clock, ordering, write."""
    if doc not in CONTRACT_OF:
        raise ApiError(404, "NOT_FOUND")
    try:
        data = json.loads(body.decode("utf-8"))
    except ValueError as e:  # includes UnicodeDecodeError
        raise ApiError(422, "BAD_JSON", errors=["/: body is not valid UTF-8 JSON"]) from e
    except RecursionError as e:  # a document nested thousands deep
        raise ApiError(422, "BAD_JSON", errors=["/: nested too deeply"]) from e
    if doc not in key.scope.ingest:
        log_event("ingest", outcome="refused", code="KEY_SCOPE", key_id=key.key_id, doc=doc)
        raise ApiError(403, "KEY_SCOPE")
    try:
        problems = problems_for(doc, data)
    except RecursionError:
        problems = ["/: nested too deeply"]
    if problems:
        log_event("ingest", outcome="invalid", key_id=key.key_id, doc=doc, n_errors=len(problems))
        raise ApiError(422, "INVALID", errors=problems)
    now = state.now()
    with state.session_factory() as s:
        if doc in ("radar", "options", "journal"):
            out = _store_routine(state, s, doc, data, key, now)
        elif doc == "snapshot":
            out = _store_snapshot(state, s, data, key, now)
        elif doc == "order_events":
            out = _store_events(state, s, data, key, now)
        elif doc == "health":
            out = _store_health(state, s, data, key, now)
        elif doc == "disarm":
            out = _store_disarm(state, s, data, key, now)
        elif doc == "arm_taken":
            out = _store_arm_taken(state, s, data, key)
        elif doc == "auto_suspended":
            out = _store_auto_suspended(state, data)
        else:
            out = _store_research(state, s, data, key, now)
    log_event("ingest", outcome=out.status, status=out.http, key_id=key.key_id, doc=doc, bytes=len(body))
    return out
