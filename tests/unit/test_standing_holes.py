"""The holes found in the first sketch of the automatic arming, each pinned by a test that failed until it was closed.

Hole A   the api armed on account, date and figures hash alone: it must read the night's decision itself.
Hole C2  the api said `armed` until 16:00 for an arming the order service refused or never took: with no take report
         by 09:59 New York it must withdraw the arming and say the night did not arm.
Hole D   no calendar: a holiday armed, a half day ended at 16:00.
Hole E   a request outside the window used up the night's one attempt.

The seams: the decision is `<New York date>.json` in the decisions folder the api is given read-only; the calendar is
market-data's `/calendar` through `desk.calendar`; the take is the order service's signed `arm_taken` report; the
night's outcome is `auto.outcome` in `/control/state`. Every helper sets up a night on which all of these are green,
so that each test turns exactly one of them."""

from __future__ import annotations

import datetime as dt
from typing import Any

import httpx
import pytest
from quantdesk_core.clock import ET

from tests.conftest import World
from tests.unit import test_standing as proto

NIGHT = proto.NIGHT  # Tue 1 Dec 2026, 09:48 New York: the first second of the window
HOLIDAY = dt.datetime(2026, 12, 25, 9, 48, tzinfo=ET)  # a Friday with no session
DECISION_MAX_AGE = dt.timedelta(minutes=15)
NO_DECISION = "NO_DECISION"  # no file, or one that cannot be read
DECISION_STALE = "DECISION_STALE"  # older than DECISION_MAX_AGE, or from the future
DECISION_NOT_TODAY = "DECISION_NOT_TODAY"  # its `ny_date` is not this New York day
DECISION_RED = "DECISION_RED"  # an item is not exactly true, or is missing
DECISION_FIGURES = "DECISION_FIGURES_DIFFER"  # its figures hash is not the grant's
NO_SESSION = "NO_SESSION_TODAY"


@pytest.fixture
def night(world: World) -> World:
    return proto.night_at(world, NIGHT)


# ---- hole A: the api reads the decision itself ------------------------------------------------------------------------
def _refused(w: World, want: str) -> None:
    r = proto.ask(w)
    assert r.status_code == 422, r.text
    assert want in proto.codes(r)
    assert proto.rows(w, "arm") == [] and not proto.armed(w)


@pytest.mark.parametrize("doc", [None, "", "{", "[]"])
def test_hole_a_no_decision_the_api_can_read_is_refused(night: World, doc: str | None) -> None:
    proto.decide(night, doc)
    _refused(night, NO_DECISION)


@pytest.mark.parametrize(
    "age", [DECISION_MAX_AGE + dt.timedelta(seconds=1), dt.timedelta(hours=24), dt.timedelta(minutes=-1)]
)
def test_hole_a_a_stale_decision_is_refused(night: World, age: dt.timedelta) -> None:
    proto.decide(night, proto.decision(night, ts=(night.clock.t - age).isoformat()))
    _refused(night, DECISION_STALE)


@pytest.mark.parametrize("item", ["account_flat", "previous_reconcile_ok"])
@pytest.mark.parametrize("value", [False, "true", "absent"])
def test_hole_a_a_red_decision_is_refused(night: World, item: str, value: Any) -> None:
    doc = proto.decision(night)
    doc["items"][item] = value
    if value == "absent":
        del doc["items"][item]
    proto.decide(night, doc)
    _refused(night, DECISION_RED)


def test_hole_a_a_decision_for_another_date_is_refused(night: World) -> None:
    proto.decide(night, proto.decision(night, ny_date="2026-11-30"))  # written this minute, but for yesterday
    _refused(night, DECISION_NOT_TODAY)


def test_hole_a_a_decision_on_other_figures_is_refused(night: World) -> None:
    proto.decide(night, proto.decision(night, figures_sha256="f" * 64))  # the request still carries the grant's hash
    _refused(night, DECISION_FIGURES)


# ---- hole D: the calendar ---------------------------------------------------------------------------------------------
def test_hole_d_a_request_on_a_market_holiday_is_refused(world: World) -> None:
    w = proto.night_at(
        world, HOLIDAY
    )  # a weekday, inside the window, the decision file green: only the calendar says no
    r = proto.ask(w)
    assert r.status_code == 422, r.text
    assert NO_SESSION in proto.codes(r) and proto.rows(w, "arm") == []


NOT_COVERED = {"covers": {"start": "2026-12-02", "end": "2026-12-31"}, "fetched_at": "2026-12-01T09:00:00+00:00",
               "sessions": []}  # fmt: skip


@pytest.mark.parametrize(
    ("answer", "want"),
    [
        (httpx.Response(503, json={"error": {"codes": ["CALENDAR_UNAVAILABLE"]}}), "CALENDAR_UNAVAILABLE"),
        (httpx.Response(200, json=NOT_COVERED), "CALENDAR_NOT_COVERED"),
    ],
)
def test_hole_d_a_calendar_that_cannot_say_is_refused(night: World, answer: httpx.Response, want: str) -> None:
    """Fail closed: a session nobody could confirm is not a session."""
    proto.market(night, answer)
    r = proto.ask(night)
    assert r.status_code == 422, r.text
    assert want in proto.codes(r) and proto.rows(night, "arm") == []


# ---- hole E: one request a night --------------------------------------------------------------------------------------
@pytest.mark.parametrize(("hh", "mm", "ss"), [(0, 5, 0), (9, 47, 59)])
def test_hole_e_a_request_outside_the_window_does_not_use_up_the_night(world: World, hh: int, mm: int, ss: int) -> None:
    w = proto.night_at(world, NIGHT.replace(hour=hh, minute=mm, second=ss))
    early = proto.ask(w)
    assert early.status_code == 422 and "AUTO_WINDOW" in proto.codes(early), early.text
    proto.at(w, NIGHT)
    proto.ready(w)
    r = proto.ask(w)
    assert r.status_code == 200, r.text
    assert len(proto.rows(w, "arm")) == 1 and proto.armed(w)
