"""The order service letting an arming go: a refusal (`arm_taken` with `taken: false`) about the automatic arming the api
still lets stand is noted at any time up to the session's close, after 09:59 New York and after a noted take too. It
withdraws the arming, so the owner's own arm is not blocked. Against the real app and audit chain."""

from __future__ import annotations

import datetime as dt
import threading
from collections.abc import Callable
from typing import Any

import pytest
from quantdesk_core.clock import ET

from quantdesk_api import audit
from tests.conftest import World
from tests.unit import test_standing as t
from tests.unit.test_standing import NIGHT, REF, arm_tonight, at, at_ny, auto, outcome, payload, rows, take
from tests.unit.test_standing_take import late, served, tonight, withdrawn

GONE = {"account_ref": REF, "armed": False, "record": None, "seq": None}


@pytest.fixture
def night(world: World) -> World:
    return t.night_at(world, NIGHT)


def taken_tonight(w: World) -> dict[str, Any]:
    """Tonight's automatic arming, taken at 09:48:03 and noted."""
    arming = arm_tonight(w)
    w.clock.advance(3)
    assert take(w, arming, True).status_code == 200
    assert served(w)["armed"] is True and outcome(w) == "taken"
    return arming


def chain_holds(w: World) -> None:
    with w.state.session_factory() as s:
        assert audit.verify(s) == []


# ---- at any time up to the close -----------------------------------------------------------------------------------
@pytest.mark.parametrize("when", [(9, 58, 59), (9, 59, 0), (9, 59, 1), (12, 30, 0), (15, 59, 59)], ids=str)
def test_a_refusal_after_a_noted_take_is_noted_until_the_close(night: World, when: tuple[int, int, int]) -> None:
    arming = taken_tonight(night)
    at_ny(night, *when)
    r = take(night, arming, False, "AUTO_RESTART")
    assert r.status_code == 200 and r.json()["status"] == "stored", r.text
    assert served(night) == GONE
    (gone,) = withdrawn(night)
    assert gone == {"arm_seq": arming["audit"]["seq"], "ny_date": "2026-12-01", "codes": ["TAKE_REFUSED"],
                    "withdrawn_at": night.clock.t.isoformat()}  # fmt: skip
    (_, noted), (row,) = rows(night, "arm_taken"), rows(night, "auto_withdrawn")
    assert r.json()["audit_seq"] == noted.seq == row.seq - 1  # one transaction: the word, then the withdrawal
    assert rows(night, "disarm") == [] and auto(night)["granted"] is True
    chain_holds(night)


def test_a_refusal_at_the_close_is_too_late(night: World) -> None:
    arming = taken_tonight(night)
    at_ny(night, 16, 0, 0)
    late(night, take(night, arming, False, "AUTO_RESTART"), "NOT_TAKEN_BY_DEADLINE", noted=1)
    assert withdrawn(night) == [] and outcome(night) == "taken"


def test_on_a_half_day_the_close_is_at_one(world: World) -> None:
    w = t.night_at(world, dt.datetime(2026, 12, 24, 9, 48, tzinfo=ET))
    arming = taken_tonight(w)
    at_ny(w, 13, 0, 0)
    late(w, take(w, arming, False, "AUTO_RESTART"), "NOT_TAKEN_BY_DEADLINE", noted=1)
    at_ny(w, 12, 59, 59)
    assert take(w, arming, False, "AUTO_RESTART").status_code == 200 and served(w) == GONE


def test_a_take_keeps_its_own_deadline(night: World) -> None:
    """Only a refusal is heard late: a second "taken" at 09:59 is turned away as ever, and changes nothing."""
    arming = taken_tonight(night)
    at_ny(night, 9, 59, 0)
    late(night, take(night, arming, True), "NOT_TAKEN_BY_DEADLINE", noted=1)
    assert served(night)["armed"] is True and withdrawn(night) == [] and outcome(night) == "taken"


def test_a_refusal_after_the_deadline_with_no_take_noted_is_turned_away(night: World) -> None:
    """The api withdrew it by itself at 09:59: there is nothing left to withdraw."""
    arming = arm_tonight(night)
    at_ny(night, 9, 59, 0)
    late(night, take(night, arming, False, "AUTO_UNCONFIRMED"), "NOT_TAKEN_BY_DEADLINE")
    assert [p["codes"] for p in withdrawn(night)] == [["NOT_TAKEN_BY_DEADLINE"]] and outcome(night) == "did_not_arm"


@pytest.mark.parametrize("ground", ["revoke", "kill"])
def test_a_refusal_is_noted_late_whatever_became_of_the_yes(night: World, ground: str) -> None:
    arming = taken_tonight(night)
    at_ny(night, 11, 0)
    if ground == "revoke":
        assert t.revoke(night, headers=night.owner()).status_code == 200
    else:
        assert night.control("kill", {"state": 1, "scope": "root"}).status_code == 200
    assert served(night)["armed"] is (ground == "revoke")  # a kill has ended the night already
    assert take(night, arming, False, "KILL_IN_FORCE").status_code == 200
    assert served(night) == GONE and len(withdrawn(night)) == 1


# ---- what the night came to ----------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("why", "want"),
    [
        (["AUTO_UNCONFIRMED"], "did_not_arm"),
        (["ARM_EXPIRED", "AUTO_UNCONFIRMED"], "did_not_arm"),
        (["AUTO_RESTART"], "taken"),
        (["AUTO_TAKE_UNREPORTED"], "taken"),
        ([], "taken"),
    ],
    ids=str,
)
@pytest.mark.parametrize("when", [(9, 50, 0), (9, 59, 0)], ids=str)
def test_the_outcome_after_a_take_that_was_let_go(
    night: World, why: list[str], want: str, when: tuple[int, int, int]
) -> None:
    arming = taken_tonight(night)
    at_ny(night, *when)
    assert take(night, arming, False, *why).status_code == 200
    judged = when >= (9, 59, 0)
    for _ in range(2):  # the same at once and at the end of the day
        assert outcome(night) == want
        assert auto(night)["night"] == tonight(night, attempted=True, taken=want == "taken", judged=judged)
        at_ny(night, 17, 0)
        judged = True


@pytest.mark.parametrize("why", ["AUTO_UNCONFIRMED", "AUTO_RESTART"])
def test_a_refusal_with_no_take_noted_is_a_night_that_did_not_arm(night: World, why: str) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, False, why).status_code == 200
    assert outcome(night) == "did_not_arm" and auto(night)["night"] == tonight(night, attempted=True)


# ---- the owner, the yes and the next night -------------------------------------------------------------------------
def test_the_owner_arms_by_hand_after_a_late_refusal_and_the_yes_stands(night: World) -> None:
    arming = taken_tonight(night)
    at_ny(night, 10, 0)
    blocked = night.arm(account_ref=REF, env="paper")
    assert blocked.status_code == 422 and "ALREADY_ARMED" in blocked.json()["codes"]
    assert take(night, arming, False, "AUTO_UNCONFIRMED").status_code == 200
    mine = night.arm(account_ref=REF, env="paper")
    assert mine.status_code == 200, mine.text
    night.clock.advance(5)
    late(night, take(night, arming, False, "AUTO_UNCONFIRMED"), "NOT_TAKEN_BY_DEADLINE", noted=2)  # not the owner's
    st = served(night)
    assert st["armed"] is True and st["seq"] == mine.json()["audit"]["seq"] and st["record"]["actor"] == "owner"
    assert len(withdrawn(night)) == 1 and rows(night, "disarm") == []
    at(night, NIGHT + dt.timedelta(days=1))
    t.ready(night)
    assert t.ask(night).status_code == 200


@pytest.mark.parametrize(("when", "code"), [((9, 50, 0), "ARMING_WITHDRAWN"), ((10, 0, 0), "NOT_TAKEN_BY_DEADLINE")])
def test_a_refusal_of_an_arming_the_owner_disarmed_is_turned_away(
    night: World, when: tuple[int, int, int], code: str
) -> None:
    arming = taken_tonight(night)
    at_ny(night, *when)
    assert night.control("disarm", {"account_ref": REF}).status_code == 200
    late(night, take(night, arming, False, "AUTO_RESTART"), code, noted=1)
    assert withdrawn(night) == [] and len(rows(night, "disarm")) == 1


def test_a_refusal_about_last_nights_arming_leaves_tonights_alone(night: World) -> None:
    first = taken_tonight(night)
    at(night, NIGHT + dt.timedelta(days=1))
    t.ready(night)
    second = taken_tonight(night)
    for clock in ((9, 50, 0), (11, 0, 0)):
        at_ny(night, *clock)
        r = take(night, first, False, "AUTO_RESTART", ny_date="2026-12-01")
        late(night, r, "NOT_TAKEN_BY_DEADLINE", noted=2)
        r = take(night, first, False, "AUTO_RESTART")  # last night's name under today's date
        late(night, r, "NO_SUCH_ARMING", noted=2)
    st = served(night)
    assert st["armed"] is True and st["seq"] == second["audit"]["seq"]
    assert withdrawn(night) == [] and outcome(night) == "taken"


# ---- sent twice, and at the same moment as something else ----------------------------------------------------------
def test_the_same_refusal_sent_twice_is_one_row_and_one_withdrawal(night: World) -> None:
    arming = taken_tonight(night)
    at_ny(night, 10, 0)
    doc = t.take_body(night, arming, False, "AUTO_RESTART")
    assert night.post("/ingest/arm_taken", doc).status_code == 200
    night.clock.advance(5)  # the answer was lost: the same words, signed anew
    late(night, night.post("/ingest/arm_taken", doc), "NOT_TAKEN_BY_DEADLINE", noted=2)
    assert len(withdrawn(night)) == 1 and served(night) == GONE and outcome(night) == "taken"


def together(*calls: Callable[[], Any]) -> list[Any]:
    gate, out = threading.Barrier(len(calls)), [None] * len(calls)

    def go(i: int) -> None:
        gate.wait()
        out[i] = calls[i]()

    threads = [threading.Thread(target=go, args=(i,)) for i in range(len(calls))]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    return out


def strict(w: World) -> bool:
    """The unit double has one writer at a time and may turn one away; Postgres must answer every call."""
    return w.engine.dialect.name == "postgresql"


@pytest.mark.parametrize("round_", range(4))
def test_the_same_refusal_twice_at_the_same_moment(night: World, round_: int) -> None:
    arming = taken_tonight(night)
    at_ny(night, 10, 0)
    doc, ts = t.take_body(night, arming, False, "AUTO_RESTART"), night.clock.ts
    got = together(*(lambda i=i: night.post("/ingest/arm_taken", doc, ts=ts + i) for i in range(2)))
    if strict(night):
        assert sorted(r.status_code for r in got) == [200, 422]
    assert [payload(r)["record"]["taken"] for r in rows(night, "arm_taken")] == [True, False]
    assert len(withdrawn(night)) == 1 and served(night) == GONE
    chain_holds(night)


@pytest.mark.parametrize("round_", range(4))
def test_a_refusal_and_the_owners_arm_at_the_same_moment(night: World, round_: int) -> None:
    arming = taken_tonight(night)
    at_ny(night, 10, 0)
    refusal, mine = together(
        lambda: take(night, arming, False, "AUTO_RESTART"), lambda: night.arm(account_ref=REF, env="paper")
    )
    if strict(night):
        assert refusal.status_code == 200, refusal.text  # nothing of the owner's could have replaced it before
        assert mine.status_code == 200 or mine.json()["codes"] == ["ALREADY_ARMED"], mine.text
    if refusal.status_code == 200:
        assert len(withdrawn(night)) == 1
        if mine.status_code != 200:
            night.clock.advance(30)
            mine = night.arm(account_ref=REF, env="paper")  # told he was too early, he asks again
            assert mine.status_code == 200, mine.text
        assert served(night)["seq"] == mine.json()["audit"]["seq"] and served(night)["record"]["actor"] == "owner"
    chain_holds(night)


@pytest.mark.parametrize("round_", range(4))
def test_a_refusal_and_a_disarm_at_the_same_moment(night: World, round_: int) -> None:
    arming = taken_tonight(night)
    at_ny(night, 10, 0)
    refusal, stop = together(
        lambda: take(night, arming, False, "AUTO_RESTART"),
        lambda: night.control("disarm", {"account_ref": REF}),
    )
    if strict(night):
        assert stop.status_code == 200 and refusal.status_code in (200, 422), refusal.text
    if refusal.status_code == 200 or stop.status_code == 200:
        assert served(night)["armed"] is False
    assert len(withdrawn(night)) == (1 if refusal.status_code == 200 else 0)
    assert len(rows(night, "disarm")) == (1 if stop.status_code == 200 else 0)
    chain_holds(night)


@pytest.mark.parametrize("clock", [(9, 58, 59), (9, 59, 0)], ids=str)
@pytest.mark.parametrize("round_", range(3))
def test_a_refusal_and_the_late_first_take_at_the_same_moment(
    night: World, clock: tuple[int, int, int], round_: int
) -> None:
    arming = arm_tonight(night)
    at_ny(night, *clock)
    refusal, first = together(lambda: take(night, arming, False, "AUTO_RESTART"), lambda: take(night, arming, True))
    if strict(night):
        in_time = clock < (9, 59, 0)
        assert refusal.status_code == (200 if in_time else 422), refusal.text
        assert first.status_code in ((200, 422) if in_time else (422,)), first.text
    if refusal.status_code == 200 or clock == (9, 59, 0):
        assert served(night) == GONE and len(withdrawn(night)) == 1
        assert outcome(night) == ("taken" if first.status_code == 200 else "did_not_arm")
    chain_holds(night)
