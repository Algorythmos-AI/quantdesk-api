"""After the automatic arming: the order service's take report, the withdrawal at 09:59 New York when no "taken" report
came, the audit row of a withdrawal, and `auto` in `/control/state`. Against the real app and audit chain."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from quantdesk_core.clock import ET

from quantdesk_api import audit, control
from tests.conftest import World
from tests.unit import test_standing as t
from tests.unit.test_d032 import _on
from tests.unit.test_standing import NIGHT, REF, arm_tonight, at, at_ny, auto, outcome, payload, rows, take


@pytest.fixture
def night(world: World) -> World:
    return t.night_at(world, NIGHT)


def served(w: World) -> dict[str, Any]:
    out: dict[str, Any] = t.state(w)["arms"][0]
    return out


def tonight(w: World, **flags: bool) -> dict[str, Any]:
    base = {"attempted": False, "refused": False, "armed": False, "taken": False, "judged": False}
    return {"ny_date": t.today(w).isoformat(), **base, **flags}


def withdrawn(w: World) -> list[dict[str, Any]]:
    return [payload(r) for r in rows(w, "auto_withdrawn")]


def late(w: World, r: Any, code: str, *, noted: int = 0) -> None:
    """The report is turned away with `code`: never a 200, and no `arm_taken` row beyond those noted before."""
    assert r.status_code == 422 and r.json()["error"] == code, r.text
    assert len(rows(w, "arm_taken")) == noted


# ---- the report ----------------------------------------------------------------------------------------------------
def test_a_take_report_is_one_chained_row_and_no_disarm(night: World) -> None:
    arming = arm_tonight(night)
    night.clock.advance(3)
    r = take(night, arming, True)
    assert r.status_code == 200 and r.json()["status"] == "stored", r.text
    (row,) = rows(night, "arm_taken")
    assert r.json()["audit_seq"] == row.seq and row.account_ref == REF and row.actor == "gateway-1"
    assert payload(row) == {
        "record": {"schema": t.TAKE_SCHEMA, "account_ref": REF, "ny_date": "2026-12-01",
                   "issued_at": arming["record"]["issued_at"], "taken": True, "codes": [],
                   "ts": "2026-12-01T14:48:03+00:00"},
        "arm_seq": arming["audit"]["seq"],
        "via": "gateway-1",
    }  # fmt: skip
    assert rows(night, "disarm", "auto_withdrawn") == []
    with night.state.session_factory() as s:
        assert audit.verify(s) == []


def test_the_same_report_again_is_a_duplicate(night: World) -> None:
    arming = arm_tonight(night)
    body = t.take_body(night, arming, True)
    assert night.post("/ingest/arm_taken", body).json()["status"] == "stored"
    night.clock.advance(2)
    again = night.post("/ingest/arm_taken", body)
    assert again.status_code == 200 and again.json()["status"] == "duplicate"
    assert len(rows(night, "arm_taken")) == 1


def test_a_take_sent_again_before_the_deadline_is_kept_and_changes_nothing(night: World) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, True).json()["status"] == "stored"
    night.clock.advance(5)  # the order service never saw the first answer and sends again, with its new time
    assert take(night, arming, True).json()["status"] == "stored"
    assert len(rows(night, "arm_taken")) == 2 and served(night)["armed"] is True and outcome(night) == "taken"


def test_a_take_sent_again_after_the_deadline_is_refused_and_the_noted_take_stands(night: World) -> None:
    """The api noted the take in time; what comes after 09:59 is answered as late whatever came before."""
    arming = arm_tonight(night)
    assert take(night, arming, True).status_code == 200
    at_ny(night, 9, 59, 10)
    late(night, take(night, arming, True), "NOT_TAKEN_BY_DEADLINE", noted=1)
    assert served(night)["armed"] is True and outcome(night) == "taken" and withdrawn(night) == []


@pytest.mark.parametrize(
    "over",
    [
        {"schema": "quantdesk/control@1"},
        {"schema": None},
        {"taken": "true"},
        {"taken": 1},
        {"taken": None},
        {"issued_at": "09:48"},
        {"issued_at": "2026-12-01T09:48:00"},
        {"issued_at": None},
        {"issued_at": 1764600480},
        {"ts": "now"},
        {"ts": None},
        {"account_ref": "PA1234567"},
        {"account_ref": None},
        {"arm_id": 7},
        {"ny_date": "1 Dec"},
        {"codes": "AUTO_STALE"},
        {"codes": ["not a code"]},
        {"codes": ["A"] * 17},
        {"env": "live"},
        {"actor": "execution"},
        {"record": {}},
    ],
)
def test_a_report_of_another_shape_is_refused(night: World, over: dict[str, Any]) -> None:
    arming = arm_tonight(night)
    r = night.post("/ingest/arm_taken", {**t.take_body(night, arming, True), **over})
    assert r.status_code == 422 and r.json()["error"] == "INVALID", r.text
    assert rows(night, "arm_taken") == []


@pytest.mark.parametrize("missing", ["schema", "account_ref", "ny_date", "issued_at", "taken", "codes", "ts"])
def test_a_report_needs_every_field(night: World, missing: str) -> None:
    arming = arm_tonight(night)
    body = t.take_body(night, arming, True)
    del body[missing]
    r = night.post("/ingest/arm_taken", body)
    assert r.status_code == 422 and r.json()["error"] == "INVALID" and rows(night, "arm_taken") == []


def test_only_a_key_with_the_word_may_report(night: World) -> None:
    arming = arm_tonight(night)
    for key in ("auto-arm", "console", "engine-alerts", "routine"):
        r = take(night, arming, True, key_id=key)
        assert r.status_code == 403 and r.json()["error"] == "KEY_SCOPE", (key, r.text)
    assert take(night, arming, True, key_id="nobody").status_code == 401
    body = t.take_body(night, arming, True)
    assert night.client.post("/ingest/arm_taken", json=body, headers=night.owner()).status_code == 401
    assert rows(night, "arm_taken") == [] and outcome(night) == "pending"


def test_a_report_about_no_automatic_arming_is_refused(night: World) -> None:
    arming = arm_tonight(night)
    (grant,) = rows(night, "standing_grant")
    for over in (
        {"issued_at": "2026-12-01T14:48:01+00:00"},  # one second off
        {"issued_at": payload(grant)["record"]["ts"]},
        {"ny_date": "2026-11-30"},
        {"ny_date": "2026-12-02"},
    ):
        r = take(night, arming, True, **over)
        assert r.status_code == 422 and r.json()["error"] == "NO_SUCH_ARMING", (over, r.text)
    other = take(night, arming, True, account_ref="other-main")
    assert other.status_code == 422 and other.json()["error"] == "UNKNOWN_ACCOUNT_REF"
    assert rows(night, "arm_taken") == [] and outcome(night) == "pending"


def test_the_arming_may_be_named_in_any_offset(night: World) -> None:
    arming = arm_tonight(night)
    assert arming["record"]["issued_at"] == "2026-12-01T14:48:00+00:00"
    assert take(night, arming, True, issued_at="2026-12-01T09:48:00-05:00").status_code == 200
    (row,) = rows(night, "arm_taken")
    assert payload(row)["arm_seq"] == arming["audit"]["seq"] and outcome(night) == "taken"


def test_a_report_whose_own_time_is_ahead_of_the_clock_is_refused(night: World) -> None:
    arming = arm_tonight(night)
    r = take(night, arming, True, ts=(night.clock.t + dt.timedelta(seconds=61)).isoformat())
    assert r.status_code == 422 and r.json()["error"] == "AHEAD_OF_CLOCK", r.text
    assert rows(night, "arm_taken") == [] and outcome(night) == "pending"


def test_the_deadline_is_judged_by_the_apis_clock_not_the_reports(night: World) -> None:
    arming = arm_tonight(night)
    at_ny(night, 9, 59, 0)
    early = dt.datetime(2026, 12, 1, 9, 58, 0, tzinfo=ET).isoformat()  # it says it took it a minute ago
    late(night, take(night, arming, True, ts=early), "NOT_TAKEN_BY_DEADLINE")
    assert served(night)["armed"] is False and outcome(night) == "did_not_arm"


def test_a_report_about_the_owners_own_arming_is_refused(world: World) -> None:
    w = t.setup(world)
    at(w, NIGHT)
    r = w.arm(account_ref=REF, env="paper")
    assert r.status_code == 200, r.text
    got = take(w, r.json(), False, "AUTO_STALE")
    assert got.status_code == 422 and got.json()["error"] == "NO_SUCH_ARMING"
    assert served(w)["armed"] is True and rows(w, "arm_taken", "auto_withdrawn") == []


def test_a_report_never_touches_the_owners_arming_of_the_same_second(night: World) -> None:
    """One automatic arming a night and account, so the name is unique among automatic armings; the owner's own
    arming, even issued in the very same second, is never the one a report means."""
    arming = arm_tonight(night)
    assert night.control("disarm", {"account_ref": REF}).status_code == 200
    mine = night.arm(account_ref=REF, env="paper")
    assert mine.status_code == 200, mine.text
    assert mine.json()["record"]["issued_at"] == arming["record"]["issued_at"]
    late(night, take(night, arming, True), "ARMING_WITHDRAWN")  # the automatic one is meant, and it is not served
    late(night, take(night, arming, False, "AUTO_STALE"), "ARMING_WITHDRAWN")
    at_ny(night, 10, 30)
    st = served(night)
    assert st["armed"] is True and st["seq"] == mine.json()["audit"]["seq"] and st["record"]["actor"] == "owner"
    assert [p["arm_seq"] for p in withdrawn(night)] == [arming["audit"]["seq"]]


# ---- the deadline --------------------------------------------------------------------------------------------------
def test_until_the_deadline_an_unreported_arming_is_served_and_pending(night: World) -> None:
    arming = arm_tonight(night)
    at_ny(night, 9, 58, 59)
    st = served(night)
    assert st["armed"] is True and st["seq"] == arming["audit"]["seq"] and st["record"] == arming["record"]
    assert auto(night)["night"] == tonight(night, attempted=True, armed=True)
    assert outcome(night) == "pending" and withdrawn(night) == []


def test_at_the_deadline_an_unreported_arming_is_withdrawn(night: World) -> None:
    arming = arm_tonight(night)
    at_ny(night, 9, 59, 0)
    assert served(night) == {"account_ref": REF, "armed": False, "record": None, "seq": None}
    assert auto(night)["night"] == tonight(night, attempted=True, judged=True)
    assert outcome(night) == "did_not_arm"
    (row,) = rows(night, "auto_withdrawn")
    assert row.actor == "auto.standing" and row.account_ref == REF
    assert payload(row) == {
        "arm_seq": arming["audit"]["seq"],
        "ny_date": "2026-12-01",
        "codes": ["NOT_TAKEN_BY_DEADLINE"],
        "withdrawn_at": "2026-12-01T14:59:00+00:00",
    }
    assert rows(night, "disarm") == []  # a withdrawal is a row of its own kind
    night.clock.advance(30)
    assert served(night)["armed"] is False and len(rows(night, "auto_withdrawn")) == 1  # written once
    with night.state.session_factory() as s:
        assert audit.verify(s) == []


def test_a_take_one_second_before_the_deadline_keeps_the_arming(night: World) -> None:
    arming = arm_tonight(night)
    at_ny(night, 9, 58, 59)
    assert take(night, arming, True).status_code == 200
    at_ny(night, 9, 59, 0)
    assert served(night)["armed"] is True and outcome(night) == "taken"
    assert auto(night)["night"] == tonight(night, attempted=True, armed=True, taken=True, judged=True)
    at_ny(night, 15, 59, 59)
    assert served(night)["armed"] is True and withdrawn(night) == []


def test_a_take_one_second_before_the_deadline_is_noted(night: World) -> None:
    arming = arm_tonight(night)
    at_ny(night, 9, 58, 59)
    r = take(night, arming, True)
    assert r.status_code == 200 and r.json() == {"status": "stored", "audit_seq": rows(night, "arm_taken")[0].seq}
    assert served(night)["armed"] is True and outcome(night) == "taken"


def test_a_take_at_the_deadline_is_refused_and_leaves_no_row(night: World) -> None:
    arming = arm_tonight(night)
    at_ny(night, 9, 59, 0)
    late(night, take(night, arming, True), "NOT_TAKEN_BY_DEADLINE")
    assert served(night)["armed"] is False and outcome(night) == "did_not_arm"
    assert [p["codes"] for p in withdrawn(night)] == [["NOT_TAKEN_BY_DEADLINE"]]


def test_a_refusal_after_the_deadline_is_answered_as_late_too(night: World) -> None:
    arming = arm_tonight(night)
    at_ny(night, 9, 59, 0)
    late(night, take(night, arming, False, "AUTO_STALE"), "NOT_TAKEN_BY_DEADLINE")
    assert [p["codes"] for p in withdrawn(night)] == [["NOT_TAKEN_BY_DEADLINE"]]


def test_a_late_take_never_brings_a_withdrawn_arming_back(night: World) -> None:
    arming = arm_tonight(night)
    at_ny(night, 9, 59, 30)
    assert served(night)["armed"] is False
    late(night, take(night, arming, True), "NOT_TAKEN_BY_DEADLINE")
    at_ny(night, 10, 15)
    assert served(night) == {"account_ref": REF, "armed": False, "record": None, "seq": None}
    assert outcome(night) == "did_not_arm" and len(withdrawn(night)) == 1


def test_a_refused_take_withdraws_the_arming_at_once(night: World) -> None:
    arming = arm_tonight(night)
    night.clock.advance(20)
    assert take(night, arming, False, "AUTO_STALE").status_code == 200
    assert served(night) == {"account_ref": REF, "armed": False, "record": None, "seq": None}
    assert outcome(night) == "did_not_arm"
    assert auto(night)["night"] == tonight(night, attempted=True)  # before 09:59: not judged yet, and not armed
    (w,) = withdrawn(night)
    assert w["codes"] == ["TAKE_REFUSED"] and w["arm_seq"] == arming["audit"]["seq"]
    assert w["withdrawn_at"] == "2026-12-01T14:48:20+00:00"
    assert rows(night, "disarm") == []


def test_a_take_after_a_refused_take_is_answered_withdrawn(night: World) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, False, "KILL_IN_FORCE").status_code == 200
    night.clock.advance(5)
    late(night, take(night, arming, True), "ARMING_WITHDRAWN", noted=1)
    late(night, take(night, arming, False, "KILL_IN_FORCE"), "ARMING_WITHDRAWN", noted=1)
    assert served(night)["armed"] is False and outcome(night) == "did_not_arm"
    at_ny(night, 10, 0)
    assert served(night)["armed"] is False and len(withdrawn(night)) == 1


def _revoked(w: World) -> None:
    assert t.revoke(w).status_code == 200


def _owner_disarmed(w: World) -> None:
    assert w.control("disarm", {"account_ref": REF}).status_code == 200


def _killed(w: World) -> None:
    assert w.control("kill", {"state": 1, "scope": "root"}).status_code == 200


def _killed_on_the_host_and_cleared(w: World) -> None:
    from quantdesk_core.kill import KillState

    t.kf(w).set(KillState.NO_ENTRIES, "root", "host", "HOST", w.clock.t)
    t.kf(w).clear("root", "host", "HOST", w.clock.t, seen=t.kf(w).look("root").seen)
    t.touch(w, w.clock.t)


@pytest.mark.parametrize("stop", [_revoked, _owner_disarmed, _killed, _killed_on_the_host_and_cleared])
def test_a_take_of_an_arming_whose_ground_is_gone_is_answered_withdrawn(night: World, stop: Any) -> None:
    """A revoke, a disarm or a kill between the arming and the take: the api notes no take of it, so the arming is
    never kept past 09:59."""
    arming = arm_tonight(night)
    night.clock.advance(30)
    stop(night)
    night.clock.advance(5)
    late(night, take(night, arming, True), "ARMING_WITHDRAWN")
    at_ny(night, 9, 59, 0)
    assert served(night)["armed"] is False and outcome(night) == "did_not_arm"
    assert [p["arm_seq"] for p in withdrawn(night)] == [arming["audit"]["seq"]]


@pytest.mark.parametrize("stop", [_revoked, _killed])
def test_a_refusal_is_still_noted_after_a_revoke_or_a_kill(night: World, stop: Any) -> None:
    """Told that the order service refused it, the api withdraws at once: that word is never turned away while the
    arming is still served."""
    arming = arm_tonight(night)
    stop(night)
    assert take(night, arming, False, "KILL_IN_FORCE").status_code == 200
    assert served(night)["armed"] is False and [p["codes"] for p in withdrawn(night)] == [["TAKE_REFUSED"]]


def test_a_refused_take_after_a_take_withdraws_the_arming(night: World) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, True).status_code == 200
    assert served(night)["armed"] is True and outcome(night) == "taken"
    night.clock.advance(5)
    assert take(night, arming, False, "AUTO_STALE").status_code == 200
    assert served(night)["armed"] is False and outcome(night) == "taken"  # it was taken, and then let go
    assert [p["codes"] for p in withdrawn(night)] == [["TAKE_REFUSED"]]


def test_a_take_of_last_nights_arming_does_not_keep_tonights(night: World) -> None:
    first = arm_tonight(night)
    assert take(night, first, True).status_code == 200
    at(night, NIGHT + dt.timedelta(days=1))
    t.ready(night)
    second = arm_tonight(night)
    late(
        night, take(night, first, True, ny_date="2026-12-01"), "NOT_TAKEN_BY_DEADLINE", noted=1
    )  # yesterday's, re-sent
    r = take(night, first, True)  # yesterday's arming under today's date
    assert r.status_code == 422 and r.json()["error"] == "NO_SUCH_ARMING"
    at_ny(night, 9, 59, 0)
    assert served(night)["armed"] is False and outcome(night) == "did_not_arm"
    assert [p["arm_seq"] for p in withdrawn(night)] == [second["audit"]["seq"]]


def test_the_deadline_is_new_yorks_in_summer_too(world: World) -> None:
    w = t.night_at(world, dt.datetime(2026, 7, 7, 9, 48, tzinfo=ET))
    arm_tonight(w)
    at_ny(w, 9, 58, 59)
    assert served(w)["armed"] is True
    at_ny(w, 9, 59, 0)
    assert served(w)["armed"] is False
    assert withdrawn(w)[0]["withdrawn_at"] == "2026-07-07T13:59:00+00:00"


def test_the_owners_own_arming_needs_no_take_report(world: World) -> None:
    w = t.setup(world)
    at(w, NIGHT)
    assert w.arm(account_ref=REF, env="paper").status_code == 200
    at_ny(w, 10, 30)
    st = served(w)
    assert st["armed"] is True and st["record"]["actor"] == "owner"
    assert rows(w, "auto_withdrawn") == [] and outcome(w) == "did_not_arm"  # no automatic arming tonight


def test_a_withdrawn_arming_reads_withdrawn_to_every_reader_of_the_armed_state(night: World) -> None:
    arm_tonight(night)
    with night.state.session_factory() as s:
        assert control.arm_state(night.state, s, REF, NIGHT.replace(minute=58, second=59))["armed"] is True
        late = control.arm_state(
            night.state, s, REF, NIGHT.replace(minute=59, second=0)
        )  # no row written: the time alone decides
        assert late == {"account_ref": REF, "armed": False, "record": None, "seq": None}
    assert rows(night, "auto_withdrawn") == []


def test_a_withdrawal_that_cannot_be_recorded_is_still_served(night: World, monkeypatch: pytest.MonkeyPatch) -> None:
    arm_tonight(night)
    at_ny(night, 9, 59, 5)
    real = audit.append

    def broken(s: Any, **kw: Any) -> Any:
        if kw["action"] == "auto_withdrawn":
            raise audit.AuditError("x")
        return real(s, **kw)

    monkeypatch.setattr(audit, "append", broken)
    assert served(night)["armed"] is False and outcome(night) == "did_not_arm" and withdrawn(night) == []
    monkeypatch.setattr(audit, "append", real)
    assert served(night)["armed"] is False and len(withdrawn(night)) == 1  # the next read records it


def test_an_automatic_arming_the_owner_disarmed_is_recorded_as_not_taken(night: World) -> None:
    arming = arm_tonight(night)
    night.clock.advance(60)
    assert night.control("disarm", {"account_ref": REF}).status_code == 200
    at_ny(night, 9, 59, 1)
    assert served(night)["armed"] is False and outcome(night) == "did_not_arm"
    assert [p["arm_seq"] for p in withdrawn(night)] == [arming["audit"]["seq"]]


# ---- the owner and the grant after a night that did not arm --------------------------------------------------------
def test_the_owner_arms_by_hand_after_a_withdrawal_and_the_grant_stands(night: World) -> None:
    arm_tonight(night)
    at_ny(night, 9, 59, 0)
    assert served(night)["armed"] is False
    r = night.arm(account_ref=REF, env="paper")
    assert r.status_code == 200, r.text
    assert served(night)["record"]["actor"] == "owner" and outcome(night) == "did_not_arm"
    assert auto(night)["night"]["armed"] is False and auto(night)["granted"] is True
    assert rows(night, "disarm") == []
    at(night, NIGHT + dt.timedelta(days=1))
    t.ready(night)
    assert t.ask(night).status_code == 200  # the owner's arming of yesterday has ended, and the grant still stands


def test_until_the_deadline_the_owners_arm_meets_the_automatic_one(night: World) -> None:
    arm_tonight(night)
    night.clock.advance(60)
    r = night.arm(account_ref=REF, env="paper")
    assert r.status_code == 422 and "ALREADY_ARMED" in r.json()["codes"]


def test_a_take_report_does_not_stop_the_grant(night: World) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, False, "AUTO_STALE").status_code == 200
    assert auto(night)["granted"] is True
    at(night, NIGHT + dt.timedelta(days=1))
    t.ready(night)
    assert t.ask(night).status_code == 200


# ---- `auto` in /control/state --------------------------------------------------------------------------------------
def test_state_without_a_grant(world: World) -> None:
    w = t.setup(world)
    at(w, NIGHT)
    off = {"state": "off", "reason_code": None, "since": None, "reported_at": None, "ended_by": None}
    assert auto(w) == {"granted": False, "granted_at": None, "grant_figures_sha256": None, "grant_figures": None,
                       "figures_match": None, "figures_checked_at": None, "night": tonight(w), "attempt_code": None, "outcome": "pending", "switch": off}  # fmt: skip
    assert w.client.get("/control/state", headers=w.owner()).json()["auto"] == auto(w)


def test_state_names_the_grant(night: World) -> None:
    (g,) = rows(night, "standing_grant")
    a = auto(night)
    assert a["granted"] is True and a["grant_figures_sha256"] == payload(g)["record"]["figures_sha256"]
    assert a["granted_at"] == payload(g)["record"]["ts"] == "2026-11-30T15:00:00+00:00"
    assert a["night"] == tonight(night) and a["outcome"] == "pending"


def test_a_new_standing_yes_while_one_stands_gets_a_new_granted_at(night: World) -> None:
    before = auto(night)
    night.clock.advance(120)
    r = t.grant(night, max_positions=1)
    assert r.status_code == 200, r.text
    after = auto(night)
    assert after["granted"] is True and after["granted_at"] == "2026-12-01T14:50:00+00:00" > before["granted_at"]
    assert after["grant_figures_sha256"] == r.json()["record"]["figures_sha256"] != before["grant_figures_sha256"]
    assert len(rows(night, "standing_grant")) == 2 and rows(night, "standing_revoke") == []


@pytest.mark.parametrize("stop", ["revoke", "disarm", "kill"])
def test_state_says_not_granted_once_the_yes_no_longer_stands(night: World, stop: str) -> None:
    if stop == "revoke":
        assert t.revoke(night).status_code == 200
    elif stop == "disarm":
        assert night.control("disarm", {"account_ref": REF}).status_code == 200
    else:
        assert night.control("kill", {"state": 1, "scope": "root"}).status_code == 200
    a = auto(night)
    assert (a["granted"], a["granted_at"], a["grant_figures_sha256"]) == (False, None, None)


def test_state_on_a_live_api_never_says_granted(night: World) -> None:
    lv = _on(night, "live", [REF])
    a = lv.client.get("/control/state", headers=lv.owner()).json()["auto"]
    assert (a["granted"], a["granted_at"], a["grant_figures_sha256"]) == (False, None, None)


def test_state_of_a_refused_night(night: World) -> None:
    assert t.ask(night, figures_sha256="0" * 64).status_code == 422
    assert auto(night)["night"] == tonight(night, attempted=True, refused=True)
    assert outcome(night) == "did_not_arm"
    at_ny(night, 9, 59, 0)
    assert auto(night)["night"] == tonight(night, attempted=True, refused=True, judged=True)
    assert outcome(night) == "did_not_arm" and withdrawn(night) == []


def test_state_of_a_night_nobody_asked(night: World) -> None:
    at_ny(night, 9, 58, 59)
    assert outcome(night) == "pending" and auto(night)["night"] == tonight(night)
    at_ny(night, 9, 59, 0)
    assert outcome(night) == "did_not_arm" and auto(night)["night"] == tonight(night, judged=True)


def test_state_starts_each_new_york_day_afresh(night: World) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, True).status_code == 200
    at_ny(night, 16, 0, 0)
    assert served(night)["armed"] is False and outcome(night) == "taken"  # the session is over; the night was taken
    assert auto(night)["night"] == tonight(night, attempted=True, taken=True, judged=True)
    at(night, dt.datetime(2026, 12, 2, 0, 0, 1, tzinfo=ET))
    assert auto(night)["night"] == {"ny_date": "2026-12-02", "attempted": False, "refused": False, "armed": False,
                                    "taken": False, "judged": False}  # fmt: skip
    assert outcome(night) == "pending" and auto(night)["granted"] is True


# ---- the read that records the withdrawal --------------------------------------------------------------------------
def head(w: World) -> int:
    with w.state.session_factory() as s:
        return audit.head(s)[0]


def test_a_read_before_the_deadline_writes_nothing(night: World) -> None:
    arm_tonight(night)
    before = head(night)
    for hh, mm, ss in ((9, 48, 1), (9, 55, 0), (9, 58, 59)):
        at_ny(night, hh, mm, ss)
        assert served(night)["armed"] is True
        assert night.client.get("/control/state", headers=night.owner()).json()["arms"][0]["armed"] is True
    assert head(night) == before and rows(night, "auto_withdrawn") == []


def test_a_read_of_a_taken_arming_never_writes(night: World) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, True).status_code == 200
    before = head(night)
    for hh, mm in ((9, 59), (12, 0), (16, 0), (20, 0)):
        at_ny(night, hh, mm)
        t.state(night)
    assert head(night) == before and rows(night, "auto_withdrawn") == []


@pytest.mark.parametrize("round_", range(5))
def test_reads_at_the_same_moment_write_one_withdrawal(night: World, round_: int) -> None:
    import threading

    arming = arm_tonight(night)
    at_ny(night, 9, 59, 0)
    n, got = 8, []
    gate = threading.Barrier(n)

    def go(i: int) -> None:
        gate.wait()
        r = night.get("/control/state", "auto-arm", ts=night.clock.ts + i)
        got.append((r.status_code, r.json()["arms"][0]["armed"], r.json()["auto"]["outcome"]))

    threads = [threading.Thread(target=go, args=(i,)) for i in range(n)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert got == [(200, False, "did_not_arm")] * n  # every reader is told the same, whoever wrote the row
    assert [p["arm_seq"] for p in withdrawn(night)] == [arming["audit"]["seq"]]
    assert len(withdrawn(night)) == 1 and served(night)["armed"] is False
    with night.state.session_factory() as s:
        assert audit.verify(s) == []


@pytest.mark.parametrize("second", [58 * 60 + 59, 59 * 60], ids=["before_the_deadline", "at_the_deadline"])
def test_a_read_and_a_refused_take_at_the_same_moment_write_one_withdrawal(night: World, second: int) -> None:
    import threading

    arming = arm_tonight(night)
    at_ny(night, 9, second // 60, second % 60)
    gate, reads, reports = threading.Barrier(4), [], []

    def read(i: int) -> None:
        gate.wait()
        reads.append(night.get("/control/state", "auto-arm", ts=night.clock.ts + i).status_code)

    def report() -> None:
        gate.wait()
        reports.append(take(night, arming, False, "AUTO_STALE").status_code)

    threads = [threading.Thread(target=read, args=(i,)) for i in range(3)] + [threading.Thread(target=report)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    if night.engine.dialect.name == "postgresql":  # the unit double has one writer at a time and may turn one away
        assert reads == [200] * 3 and reports == [200 if second < 59 * 60 else 422]
    assert len(withdrawn(night)) == 1 and served(night)["armed"] is False
    with night.state.session_factory() as s:
        assert audit.verify(s) == []


def test_the_withdrawal_is_written_once_across_a_restart(night: World) -> None:
    arming = arm_tonight(night)
    at_ny(night, 9, 59, 5)
    assert served(night)["armed"] is False and len(withdrawn(night)) == 1
    again = _on(night, "paper", [REF])  # a new process on the same database
    again.clock.advance(60)
    st = again.client.get("/control/state", headers=again.owner()).json()
    assert st["arms"][0] == {"account_ref": REF, "armed": False, "record": None, "seq": None}
    assert st["auto"]["outcome"] == "did_not_arm"
    assert [p["arm_seq"] for p in withdrawn(again)] == [arming["audit"]["seq"]]


def test_a_restart_before_the_first_read_still_writes_it_once(night: World) -> None:
    arming = arm_tonight(night)
    again = _on(night, "paper", [REF])  # the process ended before 09:59 and nobody had read the state
    at_ny(again, 9, 59, 5)
    for _ in range(3):
        st = again.client.get("/control/state", headers=again.owner()).json()
        assert st["arms"][0]["armed"] is False and st["auto"]["outcome"] == "did_not_arm"
        again.clock.advance(20)
    assert [p["arm_seq"] for p in withdrawn(again)] == [arming["audit"]["seq"]]
    with again.state.session_factory() as s:
        assert audit.verify(s) == []
