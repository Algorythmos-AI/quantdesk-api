"""The desk watch: two dead-man checks on healthchecks.io, judged every 60 s from what the api already holds.

    qd-api-desk-watch        the desk is watched while any account is armed by the api's own record (the audit chain,
                             as `GET /control/state` serves it to execution) or its newest snapshot holds a position.
                             While watched it fails `SNAPSHOT_STALE` when the account's newest snapshot is older than
                             120 s (or there is none), and `POSITION_UNPROTECTED` when a position has shown
                             `protected_at_broker: false` in at least two snapshots in a row, the first of them more
                             than 60 s ago, up to the newest. Not watched (disarmed and flat, a weekend): success.
    qd-api-clone-heartbeat   on a session day from 09:25 New York to the close, while options_clone is armed (it has
                             a budget in an unexpired arm record) or holds a position: fails `HEARTBEAT_STALE` when
                             the clone's `slo.heartbeat_age_s` in the newest snapshot is null or over 30 s, when the
                             newest snapshot does not list the clone, or is itself older than 120 s. Otherwise success.

A database the watcher cannot read is `DB_UNREADABLE` on both checks. A check fails when 2 of its last 3 ticks were
bad; a bad tick that has not reached that sends no ping at all, never a success, so a slow query does not page and an
outage is never reported as healthy (healthchecks.io's grace covers the skipped ping). An exception inside a tick is
logged with its class only, sends nothing, and the next tick runs.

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

from quantdesk_api import control, desk
from quantdesk_api.errors import ApiError
from quantdesk_api.logs import log_event
from quantdesk_api.models import Snapshot
from quantdesk_api.state import AppState

SLUG_DESK: Final = "qd-api-desk-watch"
SLUG_CLONE: Final = "qd-api-clone-heartbeat"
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
REGULAR_CLOSE: Final = dt.time(16, 0)  # the close assumed when the calendar cannot say (fail toward paging)
HISTORY: Final = dt.timedelta(minutes=10)  # snapshots read back for the unprotected rule (well over 60 s)
HISTORY_ROWS: Final = 300  # rows per account per tick: 5 min at execution's fastest publish (1 s, EVENT_PUBLISH_MIN_S)
READ_TIMEOUT_MS: Final = 5000  # Postgres statement timeout of every read here: a hung query becomes DB_UNREADABLE
WINDOW: Final = 3  # ticks remembered per check
FAIL_AT: Final = 2  # bad ticks among them that fail the check
JOIN_S: Final = 15.0  # a tick is at most a 5 s read, a 3 s calendar call and two 5 s pings
LOCK_FILE: Final = "desk-watch.lock"
THREAD_NAME: Final = "qd-desk-watch"


class Pinger(Protocol):
    def ping(self, slug: str, signal: str = "", body: str = "") -> bool: ...


@dataclass(frozen=True)
class Verdict:
    """One tick's judgement: a reason word per check, None when it is healthy (or not due)."""

    desk: str | None
    clone: str | None
    desk_watching: bool = False
    clone_due: bool = False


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


def _age_s(now: dt.datetime, row: _Snap) -> float:
    """As `reads._age_s`: as old as the older of its as_of and its arrival (#26), so a late flush is never current."""
    return (now - min(row.as_of, row.received_at)).total_seconds()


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
            arm = control.arm_state(s, ref, now)
            # Newest first by the (account_ref, id) index, a bounded number of rows: a time filter in SQL would make
            # Postgres walk the account's whole history whenever fewer rows than the limit match it.
            rows = [
                _Snap.of(r)
                for r in s.execute(
                    select(Snapshot).where(Snapshot.account_ref == ref).order_by(Snapshot.id.desc()).limit(HISTORY_ROWS)
                ).scalars()
            ]
            newest = rows[0] if rows else None
            history = [r for r in rows if r.as_of >= now - HISTORY]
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
    """The positions shown unprotected, keyed in memory only (the key is never logged or sent)."""
    keys = set()
    for e in _engines(row):
        for p in e.get("positions") or []:
            if isinstance(p, dict) and p.get("protected_at_broker") is not True:
                keys.add((*(str(p.get(k)) for k in ("asset_class", "symbol", "occ")), str(e.get("engine"))))
    return keys


def _unprotected_too_long(now: dt.datetime, history: list[_Snap], truncated: bool = False) -> bool:
    """A position unprotected in the newest snapshot and every one before it back to one more than 60 s ago, across
    at least two snapshots. `history` is newest first. A run that reaches the last row read when the row bound cut
    the list may be longer than it shows: it counts as too long (fail toward paging)."""
    if len(history) < 2:
        return False
    for key in _unprotected(history[0]):
        first, seen = history[0], 1
        for row in history[1:]:
            if key not in _unprotected(row):
                break
            first, seen = row, seen + 1
        if seen >= 2 and (
            (now - first.as_of).total_seconds() > UNPROTECTED_MAX_S or (truncated and seen == len(history))
        ):
            return True
    return False


def judge_desk(now: dt.datetime, accounts: list[_Account]) -> tuple[str | None, bool]:
    watching, stale, unprotected = False, False, False
    for a in accounts:
        if not (a.armed or _holds(a.newest)):
            continue
        watching = True
        if a.newest is None or _age_s(now, a.newest) > SNAPSHOT_MAX_AGE_S:
            stale = True
        elif _unprotected_too_long(now, a.history, a.truncated):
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


SessionLookup = Callable[[dt.date], "tuple[bool, dt.datetime | None] | None"]


def calendar_lookup(state: AppState) -> SessionLookup:
    """`(is a session, its close)` for a New York date from market-data's calendar, kept per date once known; None when
    the calendar cannot say (no answer, not covered, a shape that does not fit)."""
    known: dict[dt.date, tuple[bool, dt.datetime | None]] = {}

    def lookup(day: dt.date) -> tuple[bool, dt.datetime | None] | None:
        if day in known:
            return known[day]
        try:
            days = desk.calendar(state, day.isoformat(), day.isoformat())["days"]
            row = next(d for d in days if d["date"] == day.isoformat())
            close = row.get("close")
            answer = (False, None) if close is None else (True, dt.datetime.fromisoformat(str(close)))
        except (ApiError, StopIteration, KeyError, TypeError, ValueError):
            return None
        if len(known) > 8:
            known.clear()
        known[day] = answer
        return answer

    return lookup


def _clone_holds(row: _Snap | None) -> bool:
    clone = _clone_of(row)
    return clone is not None and bool(clone.get("positions"))


def judge_clone(now: dt.datetime, accounts: list[_Account], session: SessionLookup) -> tuple[str | None, bool]:
    due = [a for a in accounts if a.clone_armed or _clone_holds(a.newest)]
    if not due:
        return None, False
    ny = now.astimezone(ET)
    if ny.time() < CLONE_FROM:
        return None, False
    answer = session(ny.date())
    if answer is None:  # cannot tell while armed or holding: a session, to the regular close
        close = dt.datetime.combine(ny.date(), REGULAR_CLOSE, tzinfo=ET)
    elif not answer[0] or answer[1] is None:
        return None, False
    else:
        close = answer[1]
    if now >= close:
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
    ) -> None:
        self.state, self.hc, self.tick_s = state, hc, tick_s
        self.session = session or calendar_lookup(state)
        self.ticks: dict[str, collections.deque[str | None]] = {
            SLUG_DESK: collections.deque(maxlen=WINDOW),
            SLUG_CLONE: collections.deque(maxlen=WINDOW),
        }
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock_fd: int | None = None
        self._lock_logged = False

    # -- one round

    def evaluate(self) -> Verdict:
        now = self.state.now()
        try:
            accounts = _read(self.state, now)
        except SQLAlchemyError:
            return Verdict(DB_UNREADABLE, DB_UNREADABLE)
        desk_reason, watching = judge_desk(now, accounts)
        clone_reason, due = judge_clone(now, accounts, self.session)
        return Verdict(desk_reason, clone_reason, watching, due)

    def tick(self) -> dict[str, tuple[str, str]]:
        """Judge once and ping. Returns what was sent per slug as `(signal, body)`; a slug left out sent nothing."""
        v = self.evaluate()
        sent: dict[str, tuple[str, str]] = {}
        for slug, reason, ok_word in (
            (SLUG_DESK, v.desk, "watching" if v.desk_watching else "quiet"),
            (SLUG_CLONE, v.clone, "watching" if v.clone_due else "not_due"),
        ):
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
        held = [s for s in (SLUG_DESK, SLUG_CLONE) if s not in sent]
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
        due = time.monotonic()
        while not self._stop.is_set():
            try:
                if self._own_lock():
                    self.tick()
            except Exception as e:  # noqa: BLE001 — the thread must outlive any one tick
                log_event("desk_watch_error", level=logging.ERROR, error=type(e).__name__)
            due += self.tick_s
            due = max(due, time.monotonic())  # a long tick does not cause a burst of catch-up ticks
            self._stop.wait(max(due - time.monotonic(), 0.0))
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
