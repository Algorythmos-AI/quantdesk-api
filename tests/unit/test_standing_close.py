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


def test_an_arming_never_ends_later_than_1600_new_york(world: World) -> None:
    w = at_day(world, dt.date(2026, 12, 1))
    close = "2026-12-01T16:15:00-05:00"
    t.market(w, close=close)
    decide(w, decision(w, session_close=close))  # the decision and the calendar agree on a later close
    arming = arm_tonight(w)
    assert ends_of(arming) == dt.datetime(2026, 12, 1, 16, 0, tzinfo=ET)
    assert take(w, arming, True).status_code == 200
    at_ny(w, 16, 0, 0)
    assert not t.armed(w)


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
