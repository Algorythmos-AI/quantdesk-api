"""The desk watch (B2): two dead-man checks judged from the api's own arm record and execution's snapshots.

Driven through the real ingest and arm routes on the test database; `tick()` is one round, and the thread tests wait
on events, never on sleeps.
"""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import datetime as dt
import json
import secrets as pysecrets
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from quantdesk_core.clock import ET
from sqlalchemy import create_engine, event

from quantdesk_api import audit, desk_watch
from quantdesk_api.app import create_app
from quantdesk_api.db import make_sessionmaker
from quantdesk_api.desk_watch import (
    DB_UNREADABLE,
    HEARTBEAT_STALE,
    HISTORY,
    POSITION_UNPROTECTED,
    SLUG_CLONE,
    SLUG_DESK,
    SLUG_PAGES,
    SNAPSHOT_STALE,
    DeskWatch,
    Verdict,
)
from tests.conftest import World, engine_state, iso, snapshot

# Every body a ping may carry: one fixed word (core adds "host api").
WORDS = {
    "watching",
    "quiet",
    "not_due",
    "none_lost",
    "PAGE_LOST",
    "PAGER_UNAVAILABLE",
    SNAPSHOT_STALE,
    POSITION_UNPROTECTED,
    HEARTBEAT_STALE,
    DB_UNREADABLE,
}


class _HC:
    """Records pings; checks each body is a fixed word. `gate` (when set) holds every ping until it is opened."""

    def __init__(self) -> None:
        self.pings: list[tuple[str, str, str]] = []
        self.threads: list[tuple[str, bool]] = []
        self.pinged = threading.Event()
        self.gate: threading.Event | None = None

    def ping(self, slug: str, signal: str = "", body: str = "") -> bool:
        assert body in WORDS, body
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        self.threads.append((threading.current_thread().name, on_loop))
        if self.gate is not None:
            self.gate.wait(10)
        self.pings.append((slug, signal, body))
        self.pinged.set()
        return True


def _session(close_ny: dt.time | None = dt.time(16, 0)) -> Any:
    """A calendar that says every day is a session from 09:30 to `close_ny` (None: every day closed)."""

    def lookup(day: dt.date) -> tuple[dt.datetime, dt.datetime] | bool:
        if close_ny is None:
            return False
        return (dt.datetime.combine(day, dt.time(9, 30), tzinfo=ET), dt.datetime.combine(day, close_ny, tzinfo=ET))

    return lookup


def _weekdays(day: dt.date) -> tuple[dt.datetime, dt.datetime] | bool:
    """A calendar with a regular session every weekday and none at the weekend."""
    if day.weekday() >= 5:
        return False
    return (dt.datetime.combine(day, dt.time(9, 30), tzinfo=ET), dt.datetime.combine(day, dt.time(16, 0), tzinfo=ET))


def _unknown(_day: dt.date) -> None:
    """A calendar that cannot say."""
    return None


def _watch(world: World, hc: _HC | None = None, **kw: Any) -> DeskWatch:
    kw.setdefault("session", _session())
    return DeskWatch(world.state, hc or _HC(), **kw)


def _pos(protected: bool = True, symbol: str = "AAA") -> dict[str, Any]:
    return {
        "asset_class": "stock",
        "symbol": symbol,
        "occ": None,
        "qty": 1,
        "avg_price": 10.5,
        "protected_at_broker": protected,
        "stop_order_ids": ["b-1"] if protected else [],
    }


def _clone(hb: float | None = 1, positions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    slo = {"order_ack_p95_ms": 120, "journal_lag_ms": 3, "quote_age_ms": 200, "heartbeat_age_s": hb}
    return engine_state("options_clone", positions=positions or [], slo=slo)


def _flat() -> list[dict[str, Any]]:
    return [engine_state(positions=[]), _clone()]


def _post(world: World, engines: list[dict[str, Any]], armed: bool = True) -> None:
    r = world.post("/ingest/snapshot", snapshot(as_of=iso(world.clock.t), engines=engines, armed=armed))
    assert r.status_code == 200, r.text


def _arm(world: World, **over: Any) -> None:
    r = world.arm(**over)
    assert r.status_code == 200, r.text


def _at_ny(world: World, day: dt.date, t: dt.time) -> None:
    world.clock.t = dt.datetime.combine(day, t, tzinfo=ET).astimezone(dt.UTC)


def _twice(w: DeskWatch) -> dict[str, tuple[str, str]]:
    w.tick()
    return w.tick()


# ---- qd-api-desk-watch ----------------------------------------------------------------------------------------------


def test_api_watch_uses_its_own_arm_record_not_the_stale_snapshot(world: World) -> None:
    # The snapshot still says armed, the api's record does not (never armed) and the desk is flat: not watched.
    _post(world, _flat(), armed=True)
    world.clock.advance(600)
    v = _watch(world).evaluate()
    assert (v.desk, v.desk_watching) == (None, False)
    # The api's record is armed while the snapshot says disarmed: watched, so a stale snapshot fails.
    _arm(world)
    _post(world, _flat(), armed=False)
    world.clock.advance(121)
    v = _watch(world).evaluate()
    assert (v.desk, v.desk_watching) == (SNAPSHOT_STALE, True)


@pytest.mark.parametrize(("age", "reason"), [(120, None), (121, SNAPSHOT_STALE)])
def test_armed_with_a_snapshot_older_than_120_s_fails_snapshot_stale(world: World, age: int, reason: str) -> None:
    _arm(world)
    _post(world, _flat())
    world.clock.advance(age)
    assert _watch(world).evaluate().desk == reason


def test_armed_with_no_snapshot_at_all_is_stale_not_quiet(world: World) -> None:
    _arm(world)
    assert _watch(world).evaluate().desk == SNAPSHOT_STALE


def test_holding_while_disarmed_is_watched(world: World) -> None:
    _post(world, [engine_state(positions=[_pos()])], armed=False)
    world.clock.advance(121)
    assert _watch(world).evaluate().desk == SNAPSHOT_STALE


@pytest.mark.parametrize(("gap", "reason"), [(60, None), (61, POSITION_UNPROTECTED)])
def test_a_position_unprotected_for_61_s_across_two_snapshots_fails(world: World, gap: int, reason: str) -> None:
    _post(world, [engine_state(positions=[_pos(protected=False)])])
    world.clock.advance(gap)
    _post(world, [engine_state(positions=[_pos(protected=False)])])
    assert _watch(world).evaluate().desk == reason


def test_an_unprotected_run_cut_by_the_row_bound_fails(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A burst of event-driven snapshots that fills the row bound inside 60 s must not hide a longer run."""
    monkeypatch.setattr(desk_watch, "HISTORY_ROWS", 3)
    for _ in range(4):
        _post(world, [engine_state(positions=[_pos(protected=False)])])
        world.clock.advance(10)
    assert _watch(world).evaluate().desk == POSITION_UNPROTECTED


def test_a_snapshot_stamped_ahead_of_our_clock_ages_from_its_arrival(world: World) -> None:
    """Age is the older of as_of and arrival (#26): a sender's clock that runs ahead does not keep a snapshot fresh."""
    _arm(world)
    ahead = world.clock.t + dt.timedelta(seconds=50)
    r = world.post("/ingest/snapshot", snapshot(as_of=iso(ahead), engines=_flat()))
    assert r.status_code == 200, r.text
    world.clock.advance(121)  # 71 s after its as_of, 121 s after it arrived
    assert _watch(world).evaluate().desk == SNAPSHOT_STALE


def test_a_broker_position_outside_any_engine_is_held(world: World) -> None:
    doc = snapshot(as_of=iso(world.clock.t), engines=_flat(), armed=False)
    doc["broker_position_count"] = 1
    assert world.post("/ingest/snapshot", doc).status_code == 200
    world.clock.advance(121)
    assert _watch(world).evaluate().desk == SNAPSHOT_STALE


def test_one_unprotected_snapshot_does_not_fail(world: World) -> None:
    _post(world, [engine_state(positions=[_pos(protected=True)])])
    world.clock.advance(30)
    _post(world, [engine_state(positions=[_pos(protected=False)])])  # only the newest is unprotected
    world.clock.advance(61)
    assert _watch(world).evaluate().desk is None
    # ...and a streak broken by a protected snapshot starts again.
    _post(world, [engine_state(positions=[_pos(protected=True)])])
    world.clock.advance(1)
    _post(world, [engine_state(positions=[_pos(protected=False)])])
    world.clock.advance(61)
    assert _watch(world).evaluate().desk is None


def test_disarmed_flat_on_a_weekend_never_fails(world: World) -> None:
    _post(world, _flat(), armed=False)  # Friday's last snapshot, then silence
    hc = _HC()
    w = _watch(world, hc, session=_session(None))
    _at_ny(world, dt.date(2026, 12, 5), dt.time(0, 0))  # Saturday
    for _ in range(48 * 60 // 30):
        w.tick()
        world.clock.advance(30 * 60)
    assert hc.pings and {(s, sig, b) for s, sig, b in hc.pings} == {
        (SLUG_DESK, "", "quiet"),
        (SLUG_CLONE, "", "not_due"),
        (SLUG_PAGES, "", "none_lost"),
    }


# ---- qd-api-clone-heartbeat ----------------------------------------------------------------------------------------


def test_clone_heartbeat_lapse_while_holding_trips_the_api_check(world: World) -> None:
    _post(world, [_clone(hb=45, positions=[_pos(symbol="ZZZ")])], armed=False)  # not armed by the api: holding
    hc = _HC()
    sent = _twice(_watch(world, hc))
    assert sent[SLUG_CLONE] == ("fail", HEARTBEAT_STALE)
    assert all("ZZZ" not in b for _s, _sig, b in hc.pings)


@pytest.mark.parametrize(("hb", "reason"), [(30, None), (30.5, HEARTBEAT_STALE), (31, HEARTBEAT_STALE)])
def test_clone_heartbeat_edges_at_30_and_31_s(world: World, hb: float, reason: str | None) -> None:
    _arm(world)
    _post(world, [engine_state(positions=[]), _clone(hb=hb)])
    assert _watch(world).evaluate().clone == reason


def test_clone_heartbeat_null_fails(world: World) -> None:
    _arm(world)
    _post(world, [engine_state(positions=[]), _clone(hb=None)])
    assert _watch(world).evaluate().clone == HEARTBEAT_STALE


def test_clone_missing_or_its_snapshot_stale_fails(world: World) -> None:
    _arm(world)
    _post(world, [engine_state(positions=[])])  # the clone is not listed
    assert _watch(world).evaluate().clone == HEARTBEAT_STALE
    world.clock.advance(1)
    _post(world, _flat())
    assert _watch(world).evaluate().clone is None
    world.clock.advance(121)  # a frozen heartbeat_age_s of 1 cannot vouch for anything
    assert _watch(world).evaluate().clone == HEARTBEAT_STALE


def test_clone_heartbeat_ignored_when_only_another_engine_is_armed(world: World) -> None:
    _arm(world, budgets=[{"engine": "gap_hunter", "usd": 50}])
    _post(world, [engine_state(positions=[]), _clone(hb=None)])
    v = _watch(world).evaluate()
    assert (v.clone, v.clone_due) == (None, False)


@pytest.mark.parametrize(
    ("at", "close", "due"),
    [
        (dt.time(9, 24, 59), dt.time(16, 0), False),
        (dt.time(9, 25), dt.time(16, 0), True),
        (dt.time(15, 59, 59), dt.time(16, 0), True),
        (dt.time(16, 0), dt.time(16, 0), False),
        (dt.time(13, 0), dt.time(13, 0), False),  # a half day's close, from the calendar
        (dt.time(12, 59), dt.time(13, 0), True),
    ],
)
def test_clone_heartbeat_not_checked_before_0925_or_after_the_close(
    world: World, at: dt.time, close: dt.time, due: bool
) -> None:
    """Holding, so the clone's early end does not apply: judged from 09:25 to the close."""
    day = dt.date(2026, 12, 1)
    _at_ny(world, day, dt.time(9, 0))
    _arm(world, expires_at=dt.datetime.combine(day, dt.time(16, 25), tzinfo=ET).isoformat())
    _at_ny(world, day, at)
    _post(world, [engine_state(positions=[]), _clone(hb=None, positions=[_pos()])])
    v = _watch(world, session=_session(close)).evaluate()
    assert (v.clone, v.clone_due) == ((HEARTBEAT_STALE, True) if due else (None, False))


def _late(world: World, at: dt.time, close: dt.time = dt.time(16, 0)) -> dt.date:
    """Armed for the clone through the close, the clock at `at` New York."""
    day = dt.date(2026, 12, 23)
    _at_ny(world, day, dt.time(9, 0))
    _arm(world, expires_at=dt.datetime.combine(day, close, tzinfo=ET).isoformat())
    _at_ny(world, day, at)
    return day


@pytest.mark.parametrize(
    ("at", "close", "due"),
    [
        (dt.time(15, 19, 59), dt.time(16, 0), True),
        (dt.time(15, 20), dt.time(16, 0), False),
        (dt.time(15, 25), dt.time(16, 0), False),
        (dt.time(12, 19, 59), dt.time(13, 0), True),
        (dt.time(12, 20), dt.time(13, 0), False),
        (dt.time(12, 25), dt.time(13, 0), False),
    ],
)
def test_clone_flat_after_its_verify_flat_time_is_not_judged(
    world: World, at: dt.time, close: dt.time, due: bool
) -> None:
    """The clone ends its session flat at the close minus 40 min and stops its heartbeat: no false HEARTBEAT_STALE
    from then to the close. Before it the rule is as it was."""
    _late(world, at, close)
    _post(world, [engine_state(positions=[]), _clone(hb=None)])
    v = _watch(world, session=_session(close)).evaluate()
    assert (v.clone, v.clone_due) == ((HEARTBEAT_STALE, True) if due else (None, False))


def test_clone_flat_at_1525_pings_not_due(world: World) -> None:
    _late(world, dt.time(15, 25))
    _post(world, [engine_state(positions=[]), _clone(hb=300)])
    assert _twice(_watch(world))[SLUG_CLONE] == ("", "not_due")


@pytest.mark.parametrize(("close", "at"), [(dt.time(16, 0), dt.time(15, 25)), (dt.time(13, 0), dt.time(12, 25))])
def test_clone_holding_after_its_verify_flat_time_is_still_judged(world: World, close: dt.time, at: dt.time) -> None:
    _late(world, at, close)
    _post(world, [engine_state(positions=[]), _clone(hb=300, positions=[_pos()])])
    w = _watch(world, session=_session(close))
    assert (w.evaluate().clone, _twice(w)[SLUG_CLONE]) == (HEARTBEAT_STALE, ("fail", HEARTBEAT_STALE))


def test_clone_working_order_after_its_verify_flat_time_is_still_judged(world: World) -> None:
    """An entering or exiting plan with only a working order keeps the clone running: not known flat."""
    _late(world, dt.time(15, 25))
    order = {
        "client_order_id": "qd-options_clone-20261223-0123456789abcdef-x1",
        "broker_order_id": "b-9",
        "kind": "exit",
        "side": "sell",
        "type": "limit",
        "qty": 1,
        "limit_price": 1.5,
        "stop_price": None,
        "broker_status": "new",
    }
    clone = {**_clone(hb=300), "working_orders": [order]}
    _post(world, [engine_state(positions=[]), clone])
    assert _watch(world).evaluate().clone == HEARTBEAT_STALE


def test_clone_stale_or_missing_snapshot_after_its_verify_flat_time_is_still_judged(world: World) -> None:
    """Flat cannot be read from a snapshot older than 120 s, from none, or from one without the clone: the account
    stays judged and fails HEARTBEAT_STALE, as before the cutoff."""
    _late(world, dt.time(15, 25))
    w = _watch(world)
    assert w.evaluate().clone == HEARTBEAT_STALE  # armed, no snapshot at all
    _post(world, [engine_state(positions=[])])  # the clone is not listed
    assert w.evaluate().clone == HEARTBEAT_STALE
    world.clock.advance(1)
    _post(world, [engine_state(positions=[]), _clone(hb=1)])
    assert w.evaluate().clone is None
    world.clock.advance(121)  # that flat snapshot is now too old to vouch for flat
    assert w.evaluate().clone == HEARTBEAT_STALE


def test_a_clone_entry_without_readable_lists_is_not_known_flat() -> None:
    now = dt.datetime(2026, 12, 23, 20, 25, tzinfo=dt.UTC)  # 15:25 New York
    ok = {"engine": "options_clone", "positions": [], "working_orders": [], "slo": {"heartbeat_age_s": None}}

    def acct(clone: dict[str, Any]) -> desk_watch._Account:
        row = _snap({"engines": [clone]}, now)
        return desk_watch._Account("live-main", True, True, row, [row])

    assert desk_watch._clone_known_flat(now, acct(ok))
    for bad in ({"positions": None}, {"working_orders": None}, {"positions": "x"}):
        assert not desk_watch._clone_known_flat(now, acct({**ok, **bad}))
    cut = {k: v for k, v in ok.items() if k != "working_orders"}
    assert not desk_watch._clone_known_flat(now, acct(cut))
    assert desk_watch.judge_clone(now, [acct({**ok, "positions": None})], _session()) == (HEARTBEAT_STALE, True)


def test_clone_heartbeat_not_checked_on_a_closed_day(world: World) -> None:
    _arm(world)
    _post(world, [engine_state(positions=[]), _clone(hb=None)])
    assert _watch(world, session=_session(None)).evaluate().clone is None


def _market_data(world: World, status: int, body: dict[str, Any] | None = None) -> list[str]:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url.params))
        return httpx.Response(status, json=body or {"error": {"codes": ["CALENDAR_NO_SOURCE"]}})

    object.__setattr__(world.state, "calendar_transport", httpx.MockTransport(handler))
    return seen


def test_unknown_session_day_while_armed_counts_as_session(world: World) -> None:
    _arm(world)
    _post(world, [engine_state(positions=[]), _clone(hb=None)])
    seen = _market_data(world, 503)
    w = DeskWatch(world.state, _HC())  # the real calendar lookup
    v = w.evaluate()
    assert (v.clone, v.clone_due) == (HEARTBEAT_STALE, True) and seen
    w.evaluate()
    assert len(seen) == 2, "an unknown answer is asked again next tick, never kept"


def test_the_calendar_close_is_read_and_kept_for_the_day(world: World) -> None:
    body = {
        "covers": {"start": "2026-11-20", "end": "2027-12-31"},
        "fetched_at": "2026-11-30T10:00:00+00:00",
        "sessions": [
            {"date": "2026-12-01", "open": "2026-12-01T09:30:00-05:00", "close": "2026-12-01T13:00:00-05:00", "half_day": True}
        ],
    }  # fmt: skip
    seen = _market_data(world, 200, body)
    _arm(world)
    _post(world, [engine_state(positions=[]), _clone(hb=None)])
    w = DeskWatch(world.state, _HC())
    assert w.evaluate().clone == HEARTBEAT_STALE  # 10:00 New York, before the 13:00 close
    _at_ny(world, dt.date(2026, 12, 1), dt.time(13, 0))
    _post(world, [engine_state(positions=[]), _clone(hb=None)])
    assert w.evaluate().clone is None
    assert len(seen) == 1


def test_no_calendar_call_when_the_clone_is_neither_armed_nor_holding(world: World) -> None:
    seen = _market_data(world, 503)
    _post(world, _flat(), armed=False)
    DeskWatch(world.state, _HC()).evaluate()
    assert seen == []


# ---- unreadable data, exceptions, debounce --------------------------------------------------------------------------


def test_an_unreadable_database_fails_both_checks_never_succeeds(world: World, tmp_path: Path) -> None:
    broken = create_engine(f"sqlite:///{tmp_path / 'missing' / 'no.db'}")
    state = dataclasses.replace(world.state, session_factory=make_sessionmaker(broken))
    hc = _HC()
    w = DeskWatch(state, hc, session=_session())
    # the page-lost check reads a file, not the database: it goes on (test_page_lost.py)
    assert w.tick() == {SLUG_PAGES: ("", "none_lost")}, "a first unreadable tick sends nothing, never success"
    assert w.tick() == {
        SLUG_DESK: ("fail", DB_UNREADABLE),
        SLUG_CLONE: ("fail", DB_UNREADABLE),
        SLUG_PAGES: ("", "none_lost"),
    }
    for _ in range(5):
        w.tick()
    db = [(sig, b) for s, sig, b in hc.pings if s != SLUG_PAGES]
    assert db and all(sig == "fail" and b == DB_UNREADABLE for sig, b in db)


def _scripted(w: DeskWatch, monkeypatch: pytest.MonkeyPatch, reasons: list[str | None]) -> None:
    it = iter(reasons)
    monkeypatch.setattr(w, "evaluate", lambda: Verdict((r := next(it)), r, True, True))


def test_a_flapping_desk_fails(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    w = _watch(world)
    _scripted(w, monkeypatch, [SNAPSHOT_STALE, None] * 4)
    sent = [w.tick().get(SLUG_DESK) for _ in range(8)]
    assert sent[0] is None, "the first bad tick is held"
    assert ("fail", SNAPSHOT_STALE) in sent


def test_one_slow_tick_does_not_page_and_two_of_three_do(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    w = _watch(world)
    _scripted(w, monkeypatch, [None, DB_UNREADABLE, None, None, SNAPSHOT_STALE, SNAPSHOT_STALE])
    sent = [w.tick().get(SLUG_DESK) for _ in range(6)]
    assert sent == [
        ("", "watching"),
        None,  # held: neither a success nor a page
        ("", "watching"),
        ("", "watching"),
        None,
        ("fail", SNAPSHOT_STALE),  # the second bad tick
    ]


def test_a_watcher_exception_is_logged_and_the_next_tick_runs(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    logged: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(desk_watch, "log_event", lambda ev, **kw: logged.append((ev, kw)))
    hc = _HC()
    w = _watch(world, hc, tick_s=0.01)
    real, calls = w.evaluate, [0]

    def evaluate() -> Verdict:
        calls[0] += 1
        if calls[0] == 1:
            raise RuntimeError("a message with AAA 123.45 in it")
        return real()

    monkeypatch.setattr(w, "evaluate", evaluate)
    w.start()
    try:
        assert hc.pinged.wait(10), "the tick after the exception never ran"
    finally:
        assert w.stop()
    errors = [kw for ev, kw in logged if ev == "desk_watch_error"]
    assert errors and errors[0]["error"] == "RuntimeError"
    assert "AAA" not in json.dumps(logged, default=str)


# ---- lifecycle ------------------------------------------------------------------------------------------------------


def test_the_watcher_runs_off_the_event_loop(world: World) -> None:
    hc = _HC()
    hc.gate = threading.Event()  # every ping hangs until released: the api must still answer
    w = _watch(world, hc, tick_s=0.01)
    with TestClient(create_app(world.state, w)) as client:
        assert w.alive()
        assert client.get("/livez").status_code == 200, "a hung ping must not block the event loop"
        hc.gate.set()
        assert hc.pinged.wait(10)
    assert not w.alive(), "shutdown stops the thread"
    assert hc.threads and all(name == desk_watch.THREAD_NAME and not loop for name, loop in hc.threads)


def test_stop_is_a_bounded_join(world: World) -> None:
    hc = _HC()
    hc.gate = threading.Event()  # the first ping hangs
    w = _watch(world, hc, tick_s=0.01)
    w.start()
    try:
        assert not w.stop(timeout=0.05), "stop returns when the bound is reached, not when the ping ends"
    finally:
        hc.gate.set()
        assert w.stop()


def test_the_pings_go_out_through_cores_client_with_one_fixed_word(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core's slug and signal checks and its page scrubber are on the path: each body reaches the wire unchanged."""
    from pydantic import SecretStr
    from quantdesk_core.hc import KEY_PLACEHOLDER, HealthChecks

    key = pysecrets.token_hex(8)
    wire: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        wire.append((req.url.path, req.content.decode()))
        return httpx.Response(200)

    hc = HealthChecks(SecretStr(key), "api", transport=httpx.MockTransport(handler))
    w = DeskWatch(world.state, hc, session=_session())
    words = ["watching", "quiet", "not_due", SNAPSHOT_STALE, POSITION_UNPROTECTED, HEARTBEAT_STALE, DB_UNREADABLE]
    for word in words:
        bad = word.isupper()
        verdict = Verdict(word if bad else None, word if bad else None, word == "watching", word == "watching")
        monkeypatch.setattr(w, "evaluate", lambda v=verdict: v)
        w.ticks = {s: collections.deque(maxlen=3) for s in (SLUG_DESK, SLUG_CLONE, SLUG_PAGES)}
        for _ in range(2 if bad else 1):
            w.tick()
        if word == "not_due":
            want = {(f"/{key}/{SLUG_CLONE}", "host api not_due")}
        elif word == "quiet":
            want = {(f"/{key}/{SLUG_DESK}", "host api quiet")}
        else:
            tail = "/fail" if bad else ""
            want = {(f"/{key}/{slug}{tail}", f"host api {word}") for slug in (SLUG_DESK, SLUG_CLONE)}
        assert want <= set(wire), (word, wire[-2:])
    assert (f"/{key}/{SLUG_PAGES}", "host api none_lost") in set(wire)
    monkeypatch.setattr(w, "evaluate", lambda: Verdict(None, None, pages="PAGE_LOST"))
    w.tick()
    w.tick()
    assert (f"/{key}/{SLUG_PAGES}/fail", "host api PAGE_LOST") in set(wire)
    assert all(KEY_PLACEHOLDER not in path for path, _b in wire)


def test_no_watcher_runs_unless_one_is_given(world: World) -> None:
    with TestClient(create_app(world.state)) as client:
        assert client.app.state.desk_watch is None  # type: ignore[attr-defined]
        assert desk_watch.THREAD_NAME not in {t.name for t in threading.enumerate()}


def test_only_one_watcher_pings_per_data_folder(world: World) -> None:
    a, b = _HC(), _HC()
    wa, wb = _watch(world, a, tick_s=0.01), _watch(world, b, tick_s=0.01)
    wa.start()
    try:
        assert a.pinged.wait(10)
        wb.start()
        a.pinged.clear()
        assert a.pinged.wait(10)
        assert b.pings == [], "a second watcher on the same data folder must not ping"
    finally:
        assert wa.stop() and wb.stop()


def test_serve_starts_the_desk_watch_with_the_existing_ping_key(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from quantdesk_api import __main__ as entry

    captured: dict[str, Any] = {}
    monkeypatch.setattr(entry, "build_state", lambda _env, _rt: world.state)
    monkeypatch.setattr("quantdesk_api.migrate.ahead_of_image", lambda _e: False)
    monkeypatch.setattr("quantdesk_api.migrate.upgrade", lambda _e: None)
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: captured.update(app=app, kw=kw))
    (world.runtime.secrets_dir / "qd_hc_ping_key").write_text(pysecrets.token_urlsafe(16))
    assert entry.main(["serve"]) == 0
    assert isinstance(captured["app"].state.desk_watch, DeskWatch)
    assert "workers" not in captured["kw"]
    (world.runtime.secrets_dir / "qd_hc_ping_key").unlink()
    assert entry.build_watch(world.state) is None, "no key: the api still serves, and healthchecks.io pages"


@pytest.fixture
def statements(world: World) -> Iterator[list[str]]:
    seen: list[str] = []

    def record(_conn: Any, _cur: Any, statement: str, *_a: Any) -> None:
        seen.append(statement.strip().split(None, 1)[0].upper())

    event.listen(world.engine, "before_cursor_execute", record)
    yield seen
    event.remove(world.engine, "before_cursor_execute", record)


def test_the_watcher_only_reports(world: World, statements: list[str]) -> None:
    _arm(world)
    _post(world, [engine_state(positions=[_pos(protected=False)]), _clone(hb=None, positions=[_pos()])])
    world.clock.advance(61)
    _post(world, [engine_state(positions=[_pos(protected=False)]), _clone(hb=None, positions=[_pos()])])
    with world.state.session_factory() as s:
        head = audit.head(s)
    control = sorted(p.name for p in world.runtime.control_dir.iterdir())
    statements.clear()
    w = _watch(world)
    for _ in range(3):
        w.tick()
        world.clock.advance(60)
    assert statements and set(statements) <= {"SELECT", "BEGIN", "SET", "ROLLBACK"}, set(statements)
    with world.state.session_factory() as s:
        assert audit.head(s) == head
    assert sorted(p.name for p in world.runtime.control_dir.iterdir()) == control


# ---- review fixes: the session gate, the sender's clock, the guards --------------------------------------------------


def _hold_through(world: World, w: DeskWatch, until: dt.datetime, step_s: int = 300) -> None:
    """Post a fresh, unprotected snapshot every `step_s` and tick 30 s after each, up to `until`: every tick must ping
    the desk check's success."""
    n = 0
    while world.clock.t < until:
        _post(world, [engine_state(positions=[_pos(protected=False)])], armed=False)
        world.clock.advance(30)
        assert w.tick().get(SLUG_DESK) == ("", "watching"), world.clock.t.astimezone(ET).isoformat()
        world.clock.advance(step_s - 30)
        n += 1
    assert n > 100


def test_overnight_hold_does_not_fail(world: World) -> None:
    _at_ny(world, dt.date(2026, 12, 1), dt.time(16, 0))  # Tuesday's close: the day stops have lapsed
    _hold_through(world, _watch(world, session=_weekdays), dt.datetime(2026, 12, 2, 9, 29, tzinfo=ET))


def test_weekend_hold_does_not_fail(world: World) -> None:
    _at_ny(world, dt.date(2026, 12, 4), dt.time(15, 59))  # Friday, one minute before the close
    w = _watch(world, session=_unknown)  # and the calendar cannot say: weekday hours, no weekend session
    _hold_through(world, w, dt.datetime(2026, 12, 7, 9, 29, tzinfo=ET))


def test_an_overnight_unprotected_run_does_not_page_at_the_open(world: World) -> None:
    day = dt.date(2026, 12, 2)
    _at_ny(world, day, dt.time(9, 25))
    _post(world, [engine_state(positions=[_pos(protected=False)])], armed=False)  # unprotected since before the open
    w = _watch(world, session=_weekdays)
    assert w.evaluate().desk is None, "before the open a hold needs only freshness"
    seen = []
    for at in (dt.time(9, 30, 30), dt.time(9, 31), dt.time(9, 31, 1)):
        _at_ny(world, day, at)
        world.clock.advance(-1)
        _post(world, [engine_state(positions=[_pos(protected=False)])], armed=False)
        world.clock.advance(1)
        seen.append(w.evaluate().desk)
    assert seen == [None, None, POSITION_UNPROTECTED], "60 s from the open for execution to place the day's stops"


def test_unknown_calendar_on_a_saturday_is_not_due(world: World) -> None:
    _at_ny(world, dt.date(2026, 12, 5), dt.time(10, 0))  # Saturday
    _post(world, [_clone(hb=None, positions=[_pos()])], armed=False)
    v = _watch(world, session=_unknown).evaluate()
    assert (v.clone, v.clone_due) == (None, False)
    _at_ny(world, dt.date(2026, 12, 7), dt.time(10, 0))  # Monday: a weekday fails toward paging
    _post(world, [_clone(hb=None, positions=[_pos()])], armed=False)
    v = _watch(world, session=_unknown).evaluate()
    assert (v.clone, v.clone_due) == (HEARTBEAT_STALE, True)


def test_a_sender_clock_ahead_does_not_delay_the_unprotected_page(world: World) -> None:
    for _ in range(2):
        ahead = snapshot(
            as_of=iso(world.clock.t + dt.timedelta(seconds=50)), engines=[engine_state(positions=[_pos(False)])]
        )
        assert world.post("/ingest/snapshot", ahead).status_code == 200
        world.clock.advance(31)
    # 62 s since the first arrived, 12 s after its as_of
    assert _watch(world).evaluate().desk == POSITION_UNPROTECTED


def test_a_late_backlog_flush_reads_as_old_as_its_as_of(world: World) -> None:
    _arm(world)
    as_of = world.clock.t
    world.clock.advance(100)
    assert world.post("/ingest/snapshot", snapshot(as_of=iso(as_of), engines=_flat())).status_code == 200
    world.clock.advance(21)  # 21 s after it arrived, 121 s after its as_of
    assert _watch(world).evaluate().desk == SNAPSHOT_STALE


def _snap(doc: dict[str, Any], at: dt.datetime) -> desk_watch._Snap:
    return desk_watch._Snap(at, at, doc)


@pytest.mark.parametrize("flag", ["missing", None, "yes"])
def test_a_protection_flag_that_is_not_true_counts_as_unprotected(flag: Any) -> None:
    p = _pos(protected=True)
    if flag == "missing":
        del p["protected_at_broker"]
    else:
        p["protected_at_broker"] = flag
    assert desk_watch._unprotected(_snap({"engines": [engine_state(positions=[p])]}, NOW_))


NOW_ = dt.datetime(2026, 12, 1, 15, 0, tzinfo=dt.UTC)


def test_a_boolean_heartbeat_age_is_not_an_age() -> None:
    doc = {"engines": [_clone(hb=None)]}
    doc["engines"][0]["slo"]["heartbeat_age_s"] = True  # bool is an int in Python; never a number of seconds here
    a = desk_watch._Account("live-main", True, True, _snap(doc, NOW_), [])
    assert desk_watch._clone_heartbeat_stale(NOW_, a)


def test_an_arm_record_without_a_readable_budget_list_counts_the_clone_armed() -> None:
    assert desk_watch._clone_budgeted({"budgets": "x"}) and desk_watch._clone_budgeted(None)
    assert desk_watch._clone_budgeted({"budgets": [{"engine": "options_clone", "usd": 1}]})
    assert not desk_watch._clone_budgeted({"budgets": [{"engine": "gap_hunter", "usd": 1}]})


def test_the_history_read_is_bounded_by_rows_and_by_time(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(desk_watch, "HISTORY_ROWS", 3)
    for _ in range(5):
        _post(world, _flat())
        world.clock.advance(60)
    (a,) = desk_watch._read(world.state, world.clock.t)
    assert len(a.history) == 3 and a.truncated
    world.clock.advance(HISTORY.total_seconds() - 3 * 60 + 1)  # the oldest of the three falls out of the window
    (a,) = desk_watch._read(world.state, world.clock.t)
    assert len(a.history) == 2 and not a.truncated and a.newest is not None


def test_a_long_tick_does_not_cause_a_burst_of_catch_up_ticks(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(desk_watch, "_monotonic", lambda: clock[0])
    w = _watch(world, tick_s=0.05)
    ticks: list[int] = []
    done = threading.Event()

    def evaluate() -> Verdict:
        ticks.append(1)
        if len(ticks) == 1:
            clock[0] += 3600.0  # the first tick took an hour
        if len(ticks) == 3:
            done.set()
        return Verdict(None, None)

    monkeypatch.setattr(w, "evaluate", evaluate)
    w.start()
    try:
        assert done.wait(10)
        done.clear()
        assert not done.wait(0.02), "ticks keep their spacing after a long one"
    finally:
        assert w.stop()
    assert len(ticks) <= 4, len(ticks)


@pytest.mark.postgres
def test_a_slow_statement_ends_in_db_unreadable(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    if world.engine.dialect.name != "postgresql":
        pytest.skip("the statement timeout is set on Postgres only")
    from sqlalchemy import text

    from quantdesk_api import control

    real = control.arm_state
    monkeypatch.setattr(desk_watch, "READ_TIMEOUT_MS", 100)

    def slow(state: Any, s: Any, ref: str, now: dt.datetime) -> dict[str, Any]:
        s.execute(text("SELECT pg_sleep(2)"))
        out: dict[str, Any] = real(state, s, ref, now)
        return out

    monkeypatch.setattr("quantdesk_api.control.arm_state", slow)
    assert _watch(world).evaluate() == Verdict(DB_UNREADABLE, DB_UNREADABLE)


def test_an_exception_in_one_check_does_not_silence_the_other(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    logged: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(desk_watch, "log_event", lambda ev, **kw: logged.append((ev, kw)))

    def boom(*_a: Any) -> Any:
        raise KeyError("AAA")

    monkeypatch.setattr(desk_watch, "judge_clone", boom)
    w = _watch(world)
    assert w.tick() == {SLUG_DESK: ("", "quiet"), SLUG_PAGES: ("", "none_lost")}
    monkeypatch.undo()
    monkeypatch.setattr(desk_watch, "log_event", lambda ev, **kw: logged.append((ev, kw)))
    monkeypatch.setattr(desk_watch, "judge_desk", boom)
    assert w.tick() == {SLUG_CLONE: ("", "not_due"), SLUG_PAGES: ("", "none_lost")}
    errors = [(kw["check"], kw["error"]) for ev, kw in logged if ev == "desk_watch_error"]
    assert errors == [(SLUG_CLONE, "KeyError"), (SLUG_DESK, "KeyError")]
    assert "AAA" not in json.dumps(logged, default=str)
