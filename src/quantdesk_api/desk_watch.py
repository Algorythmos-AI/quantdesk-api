"""The desk watch: three dead-man checks on healthchecks.io, judged every 60 s from what the api already holds.

    qd-api-desk-watch        the desk is watched while any account is armed by the api's own record (the audit chain,
                             as `GET /control/state` serves it to execution) or its newest snapshot holds a position.
                             While watched it fails `SNAPSHOT_STALE` when the account's newest snapshot is older than
                             120 s (or there is none), at any hour. Inside the regular session only (open to close by
                             the calendar; Mon-Fri 09:30-16:00 New York when it cannot say) it also fails
                             `POSITION_UNPROTECTED` when a position an engine lists has shown `protected_at_broker`
                             other than true in at least two snapshots in a row, from more than 60 s ago (or from the
                             open, whichever is later) up to the newest. Option stops are day orders and lapse at the
                             close, so a hold after the close needs only freshness; execution pages that hold itself.
                             A broker position no engine lists is not checked here: execution's reconcile owns it
                             (`UNKNOWN_POSITION`). Not watched (disarmed and flat): success.
    qd-api-clone-heartbeat   on a session day from 09:25 New York to the close, while options_clone is armed (it has
                             a budget in an unexpired arm record) or holds a position: fails `HEARTBEAT_STALE` when
                             the clone's `slo.heartbeat_age_s` in the newest snapshot is null or over 30 s, when the
                             newest snapshot does not list the clone, or is itself older than 120 s. Otherwise success.
                             From the clone's own verify-flat time (40 min before the close: 15:20, or 12:20 on a 13:00
                             close) an account is no longer judged once its newest snapshot, no older than 120 s, lists
                             the clone with no position and no working order: the clone ends its session there when it
                             is flat and stops its heartbeat. A snapshot that is stale, missing, does not list the clone
                             or shows a position or a working order keeps the account judged to the close.
    qd-api-page-lost         fails `PAGE_LOST` while the api holds a record of a priority-5 page it could not deliver
                             (`page_lost.py`: the relay's 503, the flush thread's or a job's loss), whether or not the
                             desk is watched. The page itself went to the same Pushover and Telegram pair that failed;
                             healthchecks.io is the one channel left. It never heals by itself: only the owner's
                             `clear-page-lost` removes the record. A check of its own, so a held loss never masks a
                             later `SNAPSHOT_STALE` on the desk check. It reads a file, so it is judged even when the
                             database cannot be read. With no loss held, it fails `PAGER_UNAVAILABLE` while the api's
                             pager cannot be built (`serve` gives the watch the relay's `alerts_for`): it never pings
                             success while no page can be sent. Otherwise success (`none_lost`).

A database the watcher cannot read is `DB_UNREADABLE` on the desk and clone checks. A check fails when 2 of its last 3 ticks were
bad; a bad tick that has not reached that sends no ping at all, never a success, so a slow query does not page and an
outage is never reported as healthy (healthchecks.io's grace covers the skipped ping). An exception inside a tick is
logged with its class only, sends nothing, and the next tick runs; an exception judging one check leaves the other
check's ping alone.

It runs in its own thread (core's `HealthChecks` is synchronous and the event loop also serves the alert relay), only
reads, and is started by `serve` alone: one per process, and one per data folder by an advisory file lock. Ping bodies
are one fixed word: never a symbol, price, quantity, account or host name (core adds its own `host api` prefix).
"""

from __future__ import annotations

import collections
import contextlib
import datetime as dt
import fcntl
import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Protocol

from quantdesk_core.clock import ET
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from quantdesk_api import control, desk, page_lost
from quantdesk_api.errors import ApiError
from quantdesk_api.logs import log_event
from quantdesk_api.models import Snapshot
from quantdesk_api.state import AppState

SLUG_DESK: Final = "qd-api-desk-watch"
SLUG_CLONE: Final = "qd-api-clone-heartbeat"
SLUG_PAGES: Final = "qd-api-page-lost"
PAGE_LOST: Final = "PAGE_LOST"
PAGER_UNAVAILABLE: Final = "PAGER_UNAVAILABLE"
SNAPSHOT_STALE: Final = "SNAPSHOT_STALE"
POSITION_UNPROTECTED: Final = "POSITION_UNPROTECTED"
HEARTBEAT_STALE: Final = "HEARTBEAT_STALE"
DB_UNREADABLE: Final = "DB_UNREADABLE"

TICK_S: Final = 60.0
SNAPSHOT_MAX_AGE_S: Final = 120.0  # two missed 60 s snapshots from execution
UNPROTECTED_MAX_S: Final = 60.0
# Mirrors quantdesk-execution `risk/limits.py` `Limits.heartbeat_max_s` (30.0): its `Heartbeats.ok` holds an engine
# whose last beat is at most this old, so 30 s is still current and anything over it is stale. Keep the two equal.
HEARTBEAT_MAX_S: Final = 30.0
CLONE_ENGINE: Final = "options_clone"
CLONE_FROM: Final = dt.time(9, 25)
# Mirrors quantdesk-options-clone `config/options_clone.yaml` `day.verify_flat` (15:20 on a 16:00 close, 12:20 on a 13:00
# half day): from then the clone ends its session once it is flat, writes `session_end` and stops its heartbeat
# (`runner.done`, `session_job`). Keep the two equal.
CLONE_ENDS_BEFORE_CLOSE: Final = dt.timedelta(minutes=40)
REGULAR_OPEN: Final = dt.time(9, 30)  # the hours assumed on a weekday when the calendar cannot say (fail toward paging)
REGULAR_CLOSE: Final = dt.time(16, 0)
HISTORY: Final = dt.timedelta(minutes=10)  # snapshots read back for the unprotected rule (well over 60 s)
HISTORY_ROWS: Final = 300  # rows per account per tick: 5 min at execution's fastest publish (1 s, EVENT_PUBLISH_MIN_S)
READ_TIMEOUT_MS: Final = 5000  # Postgres statement timeout of every read here: a hung query becomes DB_UNREADABLE
WINDOW: Final = 3  # ticks remembered per check
FAIL_AT: Final = 2  # bad ticks among them that fail the check
# Best effort, not a bound on a tick: a tick is a few statements of up to 5 s each, up to two 3 s calendar calls and
# two 5 s pings. Shutdown waits this long and goes on; the thread is a daemon and ends with the process.
JOIN_S: Final = 15.0
LOCK_FILE: Final = "desk-watch.lock"
THREAD_NAME: Final = "qd-desk-watch"
_monotonic: Callable[[], float] = time.monotonic  # the tick schedule's clock (tests move it)


Hours = tuple[dt.datetime, dt.datetime]
# A New York date's (open, close); False when it is not a session; None when the calendar cannot say.
SessionLookup = Callable[[dt.date], Hours | bool | None]


class Pinger(Protocol):
    def ping(self, slug: str, signal: str = "", body: str = "") -> bool: ...


@dataclass(frozen=True)
class Verdict:
    """One tick's judgement: a reason word per check, None when it is healthy (or not due)."""

    desk: str | None
    clone: str | None
    desk_watching: bool = False
    clone_due: bool = False
    raised: frozenset[str] = frozenset()  # slugs whose judge raised: they send nothing this tick
    pages: str | None = None  # qd-api-page-lost: PAGE_LOST while a loss is on record (page_lost.py)


@dataclass(frozen=True)
class _Snap:
    """What the watcher needs of a stored snapshot, read out inside the session."""

    as_of: dt.datetime
    received_at: dt.datetime
    doc: dict[str, Any]

    @classmethod
    def of(cls, row: Snapshot) -> _Snap:
        return cls(row.as_of, row.received_at, row.doc)


@dataclass(frozen=True)
class _Account:
    ref: str
    armed: bool
    clone_armed: bool
    newest: _Snap | None
    history: list[_Snap]
    truncated: bool = False  # the row bound, not the time window, ended `history`


# ---- reading ------------------------------------------------------------------------------------------------------


def _bound(s: Session) -> None:
    if s.get_bind().dialect.name == "postgresql":
        s.execute(text(f"SET LOCAL statement_timeout = {int(READ_TIMEOUT_MS)}"))


def _seen_at(row: _Snap) -> dt.datetime:
    """The older of its as_of and its arrival (#26): a late flush is not current, and a sender's clock that runs ahead
    neither keeps a snapshot fresh nor delays a run measured from it."""
    return min(row.as_of, row.received_at)


def _age_s(now: dt.datetime, row: _Snap) -> float:
    """As `reads._age_s`."""
    return (now - _seen_at(row)).total_seconds()


def _clone_budgeted(record: dict[str, Any] | None) -> bool:
    """options_clone has a budget in the arm record. A record the api wrote but that cannot be read counts as yes."""
    budgets = (record or {}).get("budgets")
    if not isinstance(budgets, list):
        return True
    return any(isinstance(b, dict) and b.get("engine") == CLONE_ENGINE for b in budgets)


def _read(state: AppState, now: dt.datetime) -> list[_Account]:
    out = []
    with state.session_factory() as s:
        _bound(s)
        for ref in state.config.account_refs:
            arm = control.arm_state(state, s, ref, now)
            # Newest first by the (account_ref, id) index, a bounded number of rows: a time filter in SQL would make
            # Postgres walk the account's whole history whenever fewer rows than the limit match it.
            rows = [
                _Snap.of(r)
                for r in s.execute(
                    select(Snapshot).where(Snapshot.account_ref == ref).order_by(Snapshot.id.desc()).limit(HISTORY_ROWS)
                ).scalars()
            ]
            newest = rows[0] if rows else None
            history = [r for r in rows if _seen_at(r) >= now - HISTORY]
            truncated = len(rows) == HISTORY_ROWS and len(history) == len(rows)
            armed = bool(arm["armed"])
            out.append(_Account(ref, armed, armed and _clone_budgeted(arm["record"]), newest, history, truncated))
    return out


# ---- judging ------------------------------------------------------------------------------------------------------


def _engines(row: _Snap | None) -> list[dict[str, Any]]:
    engines = (row.doc if row is not None else {}).get("engines")
    return [e for e in engines if isinstance(e, dict)] if isinstance(engines, list) else []


def _holds(row: _Snap | None) -> bool:
    if row is None:
        return False
    count = row.doc.get("broker_position_count")
    return any(e.get("positions") for e in _engines(row)) or (isinstance(count, int) and count > 0)


def _unprotected(row: _Snap) -> set[tuple[str, ...]]:
    """The positions engines list as unprotected (a missing or null flag counts), keyed in memory only (the key is
    never logged or sent). `broker_position_count` without an engine's position is execution's reconcile's
    (`UNKNOWN_POSITION`), not checked here."""
    keys = set()
    for e in _engines(row):
        for p in e.get("positions") or []:
            if isinstance(p, dict) and p.get("protected_at_broker") is not True:
                keys.add((*(str(p.get(k)) for k in ("asset_class", "symbol", "occ")), str(e.get("engine"))))
    return keys


def _unprotected_too_long(
    now: dt.datetime, history: list[_Snap], truncated: bool = False, opened: dt.datetime | None = None
) -> bool:
    """A position unprotected in the newest snapshot and every one before it, across at least two snapshots, for more
    than 60 s: measured from the run's first snapshot or from `opened` (the session's open), whichever is later, so a
    run carried over the night gets 60 s after the open for execution to place the day's stops again. `history` is
    newest first. A run that reaches the last row read when the row bound cut the list may be longer than it shows:
    it counts as too long (fail toward paging)."""
    if len(history) < 2:
        return False
    for key in _unprotected(history[0]):
        first, seen = history[0], 1
        for row in history[1:]:
            if key not in _unprotected(row):
                break
            first, seen = row, seen + 1
        start = _seen_at(first) if opened is None else max(_seen_at(first), opened)
        cut = (
            truncated
            and seen == len(history)
            and (opened is None or (now - opened).total_seconds() > UNPROTECTED_MAX_S)
        )
        if seen >= 2 and ((now - start).total_seconds() > UNPROTECTED_MAX_S or cut):
            return True
    return False


def judge_desk(now: dt.datetime, accounts: list[_Account], session: SessionLookup) -> tuple[str | None, bool]:
    watching, stale, unprotected = False, False, False
    hours: Hours | bool | None = False  # False: not asked yet (the calendar is asked only when it matters)
    for a in accounts:
        if not (a.armed or _holds(a.newest)):
            continue
        watching = True
        if a.newest is None or _age_s(now, a.newest) > SNAPSHOT_MAX_AGE_S:
            stale = True
            continue
        if not (a.history and _unprotected(a.history[0])):
            continue
        if hours is False:
            hours = session_hours(now, session)
        if not isinstance(hours, tuple) or not hours[0] <= now < hours[1]:
            continue  # outside the session a hold needs only freshness: day stops have lapsed
        if _unprotected_too_long(now, a.history, a.truncated, hours[0]):
            unprotected = True
    return (SNAPSHOT_STALE if stale else POSITION_UNPROTECTED if unprotected else None), watching


def _clone_of(row: _Snap | None) -> dict[str, Any] | None:
    return next((e for e in _engines(row) if e.get("engine") == CLONE_ENGINE), None)


def _clone_heartbeat_stale(now: dt.datetime, a: _Account) -> bool:
    if a.newest is None or _age_s(now, a.newest) > SNAPSHOT_MAX_AGE_S:
        return True  # a frozen snapshot cannot vouch for a heartbeat
    clone = _clone_of(a.newest)
    if clone is None:
        return True
    slo = clone.get("slo")
    age = slo.get("heartbeat_age_s") if isinstance(slo, dict) else None
    if isinstance(age, bool) or not isinstance(age, int | float):
        return True
    return float(age) > HEARTBEAT_MAX_S


# ---- the calendar -------------------------------------------------------------------------------------------------


def calendar_lookup(state: AppState) -> SessionLookup:
    """market-data's calendar for one New York date, kept per date once known; None when it cannot say (no answer, not
    covered, a shape that does not fit)."""
    known: dict[dt.date, Hours | bool] = {}

    def lookup(day: dt.date) -> Hours | bool | None:
        if day in known:
            return known[day]
        try:
            days = desk.calendar(state, day.isoformat(), day.isoformat())["days"]
            row = next(d for d in days if d["date"] == day.isoformat())
            opens, close = row.get("open"), row.get("close")
            answer: Hours | bool = (
                False
                if opens is None or close is None
                else (dt.datetime.fromisoformat(str(opens)), dt.datetime.fromisoformat(str(close)))
            )
        except (ApiError, StopIteration, KeyError, TypeError, ValueError):
            return None
        if len(known) > 8:
            known.clear()
        known[day] = answer
        return answer

    return lookup


def session_hours(now: dt.datetime, session: SessionLookup) -> Hours | None:
    """Today's (open, close) in New York, or None when today is not a session. When the calendar cannot say, a weekday
    is a regular session (fail toward paging) and Saturday and Sunday are not."""
    day = now.astimezone(ET).date()
    answer = session(day)
    if answer is None:
        if day.weekday() >= 5:
            return None
        return (dt.datetime.combine(day, REGULAR_OPEN, tzinfo=ET), dt.datetime.combine(day, REGULAR_CLOSE, tzinfo=ET))
    return answer if isinstance(answer, tuple) else None


def _clone_holds(row: _Snap | None) -> bool:
    clone = _clone_of(row)
    return clone is not None and bool(clone.get("positions"))


def _clone_known_flat(now: dt.datetime, a: _Account) -> bool:
    """The newest snapshot, no older than 120 s, lists the clone with an empty position list and an empty working-order
    list: what the clone itself needs to end its session early (no entering, open or exiting plan). Anything else (no
    snapshot, a stale one, the clone not listed, a list missing or not a list) is not known flat."""
    if a.newest is None or _age_s(now, a.newest) > SNAPSHOT_MAX_AGE_S:
        return False
    clone = _clone_of(a.newest)
    if clone is None:
        return False
    positions, working = clone.get("positions"), clone.get("working_orders")
    return isinstance(positions, list) and not positions and isinstance(working, list) and not working


def judge_clone(now: dt.datetime, accounts: list[_Account], session: SessionLookup) -> tuple[str | None, bool]:
    due = [a for a in accounts if a.clone_armed or _clone_holds(a.newest)]
    if not due:
        return None, False
    ny = now.astimezone(ET)
    if ny.time() < CLONE_FROM:
        return None, False
    hours = session_hours(now, session)
    if hours is None or now >= hours[1]:
        return None, False
    if now >= hours[1] - CLONE_ENDS_BEFORE_CLOSE:
        due = [a for a in due if not _clone_known_flat(now, a)]
        if not due:
            return None, False
    return (HEARTBEAT_STALE if any(_clone_heartbeat_stale(now, a) for a in due) else None), True


# ---- the watcher --------------------------------------------------------------------------------------------------


class DeskWatch:
    """Ticks every `tick_s` in its own thread and pings both checks. `tick()` is one round, for tests and the thread."""

    def __init__(
        self,
        state: AppState,
        hc: Pinger,
        tick_s: float = TICK_S,
        session: SessionLookup | None = None,
        pager: Callable[[], object] | None = None,
    ) -> None:
        self.state, self.hc, self.tick_s = state, hc, tick_s
        # Builds (or returns) the api's pager; raises ApiError when it cannot. `serve` passes the relay's `alerts_for`.
        self.pager = pager
        self.session = session or calendar_lookup(state)
        self.ticks: dict[str, collections.deque[str | None]] = {
            SLUG_DESK: collections.deque(maxlen=WINDOW),
            SLUG_CLONE: collections.deque(maxlen=WINDOW),
            SLUG_PAGES: collections.deque(maxlen=WINDOW),
        }
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock_fd: int | None = None
        self._lock_logged = False

    # -- one round

    def evaluate(self) -> Verdict:
        now = self.state.now()
        raised: set[str] = set()
        pages: str | None = None
        try:  # a file, not the database: judged first, so a database outage never holds it back
            pages = PAGE_LOST if page_lost.held(self.state.runtime.data_dir) else None
            if pages is None and self.pager is not None:
                try:
                    self.pager()
                except ApiError:  # no page can be sent at all: never a success ping while the api cannot page
                    pages = PAGER_UNAVAILABLE
        except Exception as e:  # noqa: BLE001 — nothing is sent for it; healthchecks.io's grace pages
            raised.add(SLUG_PAGES)
            log_event("desk_watch_error", level=logging.ERROR, check=SLUG_PAGES, error=type(e).__name__)
        try:
            accounts = _read(self.state, now)
        except SQLAlchemyError:
            return Verdict(DB_UNREADABLE, DB_UNREADABLE, raised=frozenset(raised), pages=pages)
        desk_reason: str | None = None
        clone_reason: str | None = None
        watching = due = False
        try:
            desk_reason, watching = judge_desk(now, accounts, self.session)
        except Exception as e:  # noqa: BLE001 — one check's fault must not silence the other
            raised.add(SLUG_DESK)
            log_event("desk_watch_error", level=logging.ERROR, check=SLUG_DESK, error=type(e).__name__)
        try:
            clone_reason, due = judge_clone(now, accounts, self.session)
        except Exception as e:  # noqa: BLE001
            raised.add(SLUG_CLONE)
            log_event("desk_watch_error", level=logging.ERROR, check=SLUG_CLONE, error=type(e).__name__)
        return Verdict(desk_reason, clone_reason, watching, due, frozenset(raised), pages)

    def tick(self) -> dict[str, tuple[str, str]]:
        """Judge once and ping. Returns what was sent per slug as `(signal, body)`; a slug left out sent nothing."""
        v = self.evaluate()
        sent: dict[str, tuple[str, str]] = {}
        for slug, reason, ok_word in (
            (SLUG_DESK, v.desk, "watching" if v.desk_watching else "quiet"),
            (SLUG_CLONE, v.clone, "watching" if v.clone_due else "not_due"),
            (SLUG_PAGES, v.pages, "none_lost"),
        ):
            if slug in v.raised:
                continue  # its judge raised: nothing is sent, and healthchecks.io's grace pages if it keeps raising
            window = self.ticks[slug]
            window.append(reason)
            bad = [r for r in window if r is not None]
            if len(bad) >= FAIL_AT:
                sent[slug] = ("fail", bad[-1])
            elif reason is None:
                sent[slug] = ("", ok_word)
            # else: a first bad tick sends nothing, never a success
        for slug, (signal, body) in sent.items():
            accepted = self.hc.ping(slug, signal, body)
            log_event(
                "desk_watch",
                check=slug,
                outcome="fail" if signal else "ok",
                code=body if signal else None,
                accepted=accepted,
            )
        held = [s for s in (SLUG_DESK, SLUG_CLONE, SLUG_PAGES) if s not in sent]
        if held:
            log_event("desk_watch", outcome="held", checks=held)
        return sent

    # -- the thread

    def _own_lock(self) -> bool:
        """One watcher per data folder: a second process on the same /data (a second worker, an overlapping deploy)
        keeps trying each tick and pings only once it holds the lock."""
        if self._lock_fd is not None:
            return True
        fd = os.open(self.state.runtime.data_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            if not self._lock_logged:
                log_event("desk_watch", outcome="not_leader", level=logging.WARNING)
                self._lock_logged = True
            return False
        self._lock_fd = fd
        return True

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            os.close(self._lock_fd)
            self._lock_fd = None

    def _run(self) -> None:
        due = _monotonic()
        while not self._stop.is_set():
            try:
                if self._own_lock():
                    self.tick()
            except Exception as e:  # noqa: BLE001 — the thread must outlive any one tick
                log_event("desk_watch_error", level=logging.ERROR, error=type(e).__name__)
            due += self.tick_s
            due = max(due, _monotonic())  # a long tick does not cause a burst of catch-up ticks
            self._stop.wait(max(due - _monotonic(), 0.0))
        self._release_lock()

    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("the desk watch is already started")
        self._thread = threading.Thread(target=self._run, name=THREAD_NAME, daemon=True)
        self._thread.start()
        log_event("desk_watch", outcome="started")

    def stop(self, timeout: float = JOIN_S) -> bool:
        """Ask the thread to end and wait at most `timeout`. True when it ended."""
        self._stop.set()
        if self._thread is None:
            return True
        self._thread.join(timeout)
        ended = not self._thread.is_alive()
        log_event("desk_watch", outcome="stopped" if ended else "stop_timeout")
        return ended
