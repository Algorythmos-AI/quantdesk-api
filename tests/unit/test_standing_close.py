"""The end of an automatic arming: the close of the session the night's decision names (13:00 New York on a half day),
never later than 16:00 New York."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from quantdesk_core.clock import ET
from quantdesk_core.safety import ArmingRecord

from tests.conftest import World
from tests.unit import test_standing as t
from tests.unit.test_standing import arm_tonight, at_ny, decide, decision, take

HALF = dt.date(2026, 11, 27)  # the day after Thanksgiving: the session closes at 13:00 New York


def ends_of(arming: dict[str, Any]) -> dt.datetime:
    return dt.datetime.fromisoformat(arming["record"]["expires_at"])


def at_day(world: World, day: dt.date) -> World:
    return t.night_at(world, dt.datetime.combine(day, dt.time(9, 48), tzinfo=ET))


def at_ny_day(w: World, day: dt.date) -> World:
    """The same world, in the window of a later day."""
    t.at(w, dt.datetime.combine(day, dt.time(9, 48), tzinfo=ET))
    t.ready(w)
    return w


def test_on_a_full_day_the_arming_ends_at_the_sessions_close(world: World) -> None:
    w = at_day(world, dt.date(2026, 12, 1))
    arming = arm_tonight(w)
    assert (
        ends_of(arming) == dt.datetime(2026, 12, 1, 16, 0, tzinfo=ET) == dt.datetime(2026, 12, 1, 21, 0, tzinfo=dt.UTC)
    )
    assert take(w, arming, True).status_code == 200
    at_ny(w, 15, 59, 59)
    assert t.armed(w)
    at_ny(w, 16, 0, 0)
    assert not t.armed(w)


def test_on_a_half_day_a_taken_arming_is_armed_to_1300_and_not_after(world: World) -> None:
    w = at_day(world, HALF)
    arming = arm_tonight(w)
    assert ends_of(arming) == dt.datetime(2026, 11, 27, 13, 0, tzinfo=ET)
    ArmingRecord.from_dict(arming["record"])
    assert take(w, arming, True).status_code == 200
    at_ny(w, 12, 59, 59)
    assert t.armed(w) and t.outcome(w) == "taken"
    at_ny(w, 13, 0, 0)
    assert not t.armed(w) and t.outcome(w) == "taken"
    at_ny(w, 15, 0, 0)
    assert not t.armed(w)


def test_in_summer_the_close_is_new_yorks_1600(world: World) -> None:
    w = at_day(world, dt.date(2026, 7, 7))
    assert ends_of(arm_tonight(w)) == dt.datetime(2026, 7, 7, 20, 0, tzinfo=dt.UTC)  # daylight time


def test_the_arming_ends_at_whatever_close_the_decision_and_the_calendar_both_name(world: World) -> None:
    w = at_day(world, dt.date(2026, 12, 1))
    close = "2026-12-01T12:00:00-05:00"  # an early close of another hour
    t.market(w, close=close, half_day=True)
    decide(w, decision(w, session_kind="half", session_close=close))
    assert ends_of(arm_tonight(w)) == dt.datetime(2026, 12, 1, 12, 0, tzinfo=ET)


def test_the_close_may_be_written_in_any_offset(world: World) -> None:
    w = at_day(world, HALF)
    decide(w, decision(w, session_close="2026-11-27T18:00:00+00:00"))  # 13:00 New York, as UTC
    assert ends_of(arm_tonight(w)) == dt.datetime(2026, 11, 27, 13, 0, tzinfo=ET)


def both_say(w: World, close: str, **day: Any) -> None:
    """The decision and the api's own calendar name the same close, so nothing but the close itself can refuse."""
    t.market(w, close=close, **day)
    decide(w, decision(w, session_close=close))


def test_a_close_of_exactly_1600_new_york_is_accepted(world: World) -> None:
    w = at_day(world, dt.date(2026, 12, 1))
    both_say(w, "2026-12-01T16:00:00-05:00")
    assert ends_of(arm_tonight(w)) == dt.datetime(2026, 12, 1, 16, 0, tzinfo=ET)


@pytest.mark.parametrize(
    "close",
    [
        "2026-12-01T16:00:01-05:00",  # one second after the latest end
        "2026-12-01T21:00:01+00:00",  # the same instant, written as UTC
        "2026-12-01T16:15:00-05:00",
        "2026-12-01T23:59:59-05:00",
    ],
)
def test_a_close_later_than_1600_new_york_is_refused_not_shortened(world: World, close: str) -> None:
    w = at_day(world, dt.date(2026, 12, 1))
    both_say(w, close)  # the calendar agrees: only the limit can refuse
    r = t.ask(w)
    assert r.status_code == 422 and t.codes(r) == ["DECISION_RED"], r.text
    assert t.rows(w, "arm") == [] and not t.armed(w)
    (attempt,) = t.rows(w, "auto_attempt")
    assert t.payload(attempt)["codes"] == ["DECISION_RED"]


def test_in_summer_the_limit_is_1600_new_york_too(world: World) -> None:
    w = at_day(world, dt.date(2026, 7, 7))
    both_say(w, "2026-07-07T20:00:01+00:00")  # 16:00:01 daylight time
    r = t.ask(w)
    assert r.status_code == 422 and t.codes(r) == ["DECISION_RED"] and t.rows(w, "arm") == []


def test_on_a_half_day_a_close_of_1300_is_accepted_and_one_past_1600_is_not(world: World) -> None:
    w = at_day(world, HALF)
    both_say(w, "2026-11-27T13:00:00-05:00", half_day=True)
    assert ends_of(arm_tonight(w)) == dt.datetime(2026, 11, 27, 13, 0, tzinfo=ET)
    nxt = at_ny_day(w, dt.date(2026, 12, 24))
    both_say(nxt, "2026-12-24T16:00:01-05:00", half_day=True)
    r = t.ask(nxt)
    assert r.status_code == 422 and "DECISION_RED" in t.codes(r) and len(t.rows(nxt, "arm")) == 1


def test_the_reader_gives_no_close_for_one_past_the_limit() -> None:
    """The limit is in the reading of the decision itself: a late close is no close, so no record can be built."""
    import json
    import tempfile
    from pathlib import Path

    from quantdesk_api import standing

    day, now = dt.date(2026, 12, 1), dt.datetime(2026, 12, 1, 9, 48, tzinfo=ET)
    doc = {"schema": standing.DECISION_SCHEMA, "ny_date": "2026-12-01", "account_ref": t.REF,
           "ts": (now - dt.timedelta(minutes=8)).isoformat(),
           "green": True, "red": [], "items": dict.fromkeys(standing.ITEMS, True), "figures_sha256": "a" * 64,
           "session_kind": "full"}  # fmt: skip
    with tempfile.TemporaryDirectory() as tmp:
        for close, ok in (("2026-12-01T16:00:00-05:00", True), ("2026-12-01T16:00:01-05:00", False)):
            (Path(tmp) / "2026-12-01.json").write_text(json.dumps({**doc, "session_close": close}))
            seen, codes = standing.read_decision(Path(tmp), day, now, t.REF)
            assert seen is not None and (seen.close is not None) is ok and (codes == []) is ok, (close, codes)
            assert ok or codes == ["DECISION_RED"]


@pytest.mark.parametrize(
    ("kind", "close", "want"),
    [
        ("full", "2026-11-27T16:00:00-05:00", "DECISION_SESSION_DIFFERS"),  # a half day decided as a full one
        ("half", "2026-11-27T16:00:00-05:00", "DECISION_SESSION_DIFFERS"),
        ("full", "2026-11-27T13:00:00-05:00", "DECISION_SESSION_DIFFERS"),
        ("half", "2026-11-28T13:00:00-05:00", "DECISION_RED"),
    ],
)
def test_on_a_half_day_a_decision_that_names_another_session_never_arms(
    world: World, kind: str, close: str, want: str
) -> None:
    w = at_day(world, HALF)
    decide(w, decision(w, session_kind=kind, session_close=close))
    r = t.ask(w)
    assert r.status_code == 422 and want in t.codes(r), r.text
    assert t.rows(w, "arm") == [] and not t.armed(w)


def test_the_record_that_is_served_ends_at_the_close_too(world: World) -> None:
    w = at_day(world, HALF)
    arming = arm_tonight(w)
    served = t.state(w)["arms"][0]["record"]
    assert served == arming["record"] and served["expires_at"] == "2026-11-27T18:00:00+00:00"
    (row,) = t.rows(w, "arm")
    assert t.payload(row)["record"]["expires_at"] == served["expires_at"]
