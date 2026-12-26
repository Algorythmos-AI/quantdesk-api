"""An automatic arming is served, and its take noted, only where and when it was made: while the api runs as the paper
account's, and not on a clock that stands before the arming's own `issued_at`. The owner's own arming is as before."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

import pytest
from sqlalchemy import text

from tests.conftest import World
from tests.unit import test_standing as t
from tests.unit.test_d032 import _on
from tests.unit.test_standing import NIGHT, REF, arm_tonight, ask, at, rows, take
from tests.unit.test_standing_take import late, served, withdrawn

DAY = dt.timedelta(days=1)
S = dt.timedelta(seconds=1)
NOTHING = {"account_ref": REF, "armed": False, "record": None, "seq": None}


@pytest.fixture
def night(world: World) -> World:
    return t.night_at(world, NIGHT)


def restarted(w: World, env: str) -> World:
    """The api started again over the same database, with `api.json` naming `env` and the same account label."""
    return _on(w, env, [REF])


@pytest.mark.parametrize("noted", [False, True], ids=["no take yet", "taken"])
def test_an_arming_made_on_paper_is_not_served_by_an_api_that_runs_as_live(night: World, noted: bool) -> None:
    arming = arm_tonight(night)
    if noted:
        assert take(night, arming, True).status_code == 200
    n = len(rows(night, "arm_taken"))
    night.clock.advance(5)
    live = restarted(night, "live")
    assert served(live) == NOTHING
    late(live, take(live, arming, True), "ARMING_WITHDRAWN", noted=n)
    paper = restarted(live, "paper")  # nothing was withdrawn: it was the wrong api to ask
    assert served(paper)["armed"] is True and withdrawn(paper) == []


def test_the_record_of_an_ended_arming_is_not_served_by_an_api_that_runs_as_live_either(night: World) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, True).status_code == 200
    at(night, NIGHT.replace(hour=17))
    assert served(night)["record"] is not None and served(restarted(night, "live")) == NOTHING


def test_a_refusal_is_still_heard_by_an_api_that_runs_as_live(night: World) -> None:
    arming = arm_tonight(night)
    live = restarted(night, "live")
    assert take(live, arming, False, "AUTO_STALE").status_code == 200
    assert served(restarted(live, "paper")) == NOTHING


@pytest.mark.parametrize("noted", [False, True], ids=["no take yet", "taken"])
def test_an_arming_made_on_a_later_day_gives_none_once_the_clock_is_put_back(night: World, noted: bool) -> None:
    at(night, NIGHT + DAY)
    t.ready(night)
    arming = arm_tonight(night)
    if noted:
        assert take(night, arming, True).status_code == 200
    n = len(rows(night, "arm_taken"))
    at(night, NIGHT + 120 * S)
    assert served(night) == NOTHING
    report = {**t.take_body(night, arming, True), "ny_date": (NIGHT + DAY).date().isoformat()}
    late(night, night.post("/ingest/arm_taken", report), "ARMING_WITHDRAWN", noted=n)
    for when in (NIGHT.replace(hour=12), NIGHT.replace(hour=16, minute=1), (NIGHT + DAY).replace(hour=9, minute=0)):
        at(night, when)
        assert served(night) == NOTHING, when
    at(night, NIGHT + 3 * S)
    t.ready(night)
    assert ask(night).status_code == 409 and len(rows(night, "arm")) == 1  # and no second one is made on that day


@pytest.mark.parametrize(("back", "armed"), [(60, True), (61, False)])
def test_the_clock_tolerance_is_the_one_every_service_has(night: World, back: int, armed: bool) -> None:
    arming = arm_tonight(night)
    issued = dt.datetime.fromisoformat(arming["record"]["issued_at"])
    at(night, issued - back * S)
    assert served(night)["armed"] is armed
    r = take(night, {**arming}, True)
    assert (r.status_code == 200) is armed, r.text


@pytest.mark.parametrize("issued", ["then", "2026-12-01T09:50:00", None, 5])
def test_an_arming_whose_time_cannot_be_read_is_not_served(night: World, issued: Any) -> None:
    arm_tonight(night)
    doc = t.payload(rows(night, "arm")[0])
    doc["record"]["issued_at"] = issued
    with night.engine.begin() as c:
        c.execute(text("UPDATE audit SET payload=:p WHERE action='arm'"), {"p": json.dumps(doc)})
    assert served(night) == NOTHING


def test_the_owners_own_arming_is_served_as_before(world: World) -> None:
    w = t.night_at(world, NIGHT + DAY)
    assert w.arm(account_ref=REF, env="paper").status_code == 200
    at(w, NIGHT + DAY - 120 * S)
    assert served(w)["armed"] is True
    assert served(restarted(w, "live"))["armed"] is True
