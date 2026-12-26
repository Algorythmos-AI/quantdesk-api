"""The switch as `/control/state` says it (`auto.switch`): off, on, suspended or not known. "Suspended" is the order
service's own word on its marker (`POST /ingest/auto_suspended`); without a fresh word of its the state is not known,
and never on. Against the real app and database."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

import pytest
from quantdesk_core.kill import KillState
from sqlalchemy import text, update

from quantdesk_api import audit, contracts
from quantdesk_api.models import AuditRow
from quantdesk_api.scopes import parse_scopes
from tests.conftest import World
from tests.unit import test_standing as t
from tests.unit.test_d032 import _on
from tests.unit.test_standing import NIGHT, REF, auto, rows

SCHEMA = "quantdesk/auto_suspended@1"
PATH = "/ingest/auto_suspended"
SINCE = "2026-12-01T14:31:07+00:00"
STOPPED = {"suspended": True, "reason_code": "KILL", "since": SINCE}
NOTHING = {"reason_code": None, "since": None, "reported_at": None, "ended_by": None}


@pytest.fixture
def night(world: World) -> World:
    """A standing yes from the day before, in force; the clock at 09:48:00 New York."""
    return t.night_at(world, NIGHT)


def body(w: World, **over: Any) -> dict[str, Any]:
    """The order service's report, "not suspended" unless `over` says otherwise."""
    return {"schema": SCHEMA, "account_ref": REF, "suspended": False, "reason_code": None, "since": None,
            "ts": w.clock.t.isoformat(), **over}  # fmt: skip


def tell(w: World, key_id: str = "gateway-1", **over: Any) -> Any:
    return w.post(PATH, body(w, **over), key_id)


def told(w: World, **over: Any) -> None:
    r = tell(w, **over)
    assert r.status_code == 200 and r.json()["status"] == "stored", r.text


def switch(w: World) -> dict[str, Any]:
    out: dict[str, Any] = auto(w)["switch"]
    return out


def ago(w: World, seconds: float) -> str:
    return (w.clock.t - dt.timedelta(seconds=seconds)).isoformat()


# ---- the four states -----------------------------------------------------------------------------------------------
def test_off_when_nothing_is_granted_whatever_was_reported(world: World) -> None:
    w = t.setup(world)
    assert switch(w) == {"state": "off", **NOTHING}
    told(w)
    at = w.clock.t.isoformat()
    assert switch(w) == {"state": "off", "reason_code": None, "since": None, "reported_at": at, "ended_by": None}
    w.clock.advance(1)
    told(w, **STOPPED)
    got = switch(w)
    assert got["state"] == "off" and got["reason_code"] is None and got["since"] is None


def test_not_known_when_a_yes_stands_and_nothing_was_reported(night: World) -> None:
    assert auto(night)["granted"] is True
    assert switch(night) == {"state": "not_known", **NOTHING}


def test_on_after_a_fresh_not_suspended_report(night: World) -> None:
    told(night)
    at = night.clock.t.isoformat()
    night.clock.advance(30)
    assert switch(night) == {"state": "on", "reason_code": None, "since": None, "reported_at": at, "ended_by": None}
    owners = night.client.get("/control/state", headers=night.owner()).json()["auto"]["switch"]
    assert owners == switch(night)  # the console and the machines read one answer


def test_suspended_with_the_markers_own_reason_and_time(night: World) -> None:
    told(night, **STOPPED)
    at = night.clock.t.isoformat()
    assert switch(night) == {
        "state": "suspended",
        "reason_code": "KILL",
        "since": SINCE,
        "reported_at": at,
        "ended_by": None,
    }
    assert auto(night)["granted"] is True  # the report is a report: it stops no standing yes


def test_suspended_by_a_marker_that_cannot_be_read_has_no_since(night: World) -> None:
    told(night, suspended=True, reason_code="AUTO_MARK_UNREADABLE")
    got = switch(night)
    assert (got["state"], got["reason_code"], got["since"]) == ("suspended", "AUTO_MARK_UNREADABLE", None)


def test_suspended_with_no_reason_at_all_is_still_suspended(night: World) -> None:
    told(night, suspended=True)
    assert switch(night)["state"] == "suspended"


def test_the_newest_report_counts_both_ways(night: World) -> None:
    told(night)
    night.clock.advance(1)
    told(night, **STOPPED)
    assert switch(night)["state"] == "suspended"
    night.clock.advance(1)
    told(night)  # the marker was cleared
    assert switch(night) == {**NOTHING, "state": "on", "reported_at": night.clock.t.isoformat()}


@pytest.mark.parametrize("stop", ["revoke", "disarm", "kill"])
def test_off_once_the_yes_no_longer_stands(night: World, stop: str) -> None:
    told(night)
    assert switch(night)["state"] == "on"
    if stop == "revoke":
        assert t.revoke(night, headers=night.owner()).status_code == 200
    elif stop == "disarm":
        assert night.control("disarm", {"account_ref": REF}).status_code == 200
    else:
        assert night.control("kill", {"state": 1, "scope": "root"}).status_code == 200
    assert switch(night)["state"] == "off"


def test_a_new_yes_does_not_hide_a_suspension(night: World) -> None:
    """The order service clears its marker itself, after it read the new yes: until it says so, nothing is on."""
    told(night, **STOPPED)
    night.clock.advance(60)
    assert t.grant(night).status_code == 200
    assert switch(night)["state"] == "suspended"
    night.clock.advance(5)
    told(night)
    assert switch(night)["state"] == "on"


def test_off_on_an_api_of_the_other_environment(night: World) -> None:
    lv = _on(night, "live", [REF])
    told(lv)
    assert lv.client.get("/control/state", headers=lv.owner()).json()["auto"]["switch"]["state"] == "off"


# ---- why it is off ---------------------------------------------------------------------------------------------------
def ended(w: World) -> Any:
    got = switch(w)
    assert got["state"] == "off" and auto(w)["granted"] is False
    return got["ended_by"]


def service_disarm(w: World, reason: str) -> Any:
    doc = {"schema": "quantdesk/control@1", "type": "disarm", "account_ref": REF, "reason_code": reason,
           "actor": "execution", "ts": w.clock.t.isoformat()}  # fmt: skip
    return w.post("/ingest/disarm", doc)


def test_ended_by_the_order_services_disarm(night: World) -> None:
    told(night, **STOPPED)
    assert service_disarm(night, "LATCH").status_code == 200
    (row,) = rows(night, "disarm")
    assert ended(night) == {"action": "disarm", "reason": "LATCH", "ts": row.ts}
    got = switch(night)
    assert got["reason_code"] is None and got["since"] is None  # those are the marker's, and only for `suspended`


def test_ended_by_the_owners_disarm(night: World) -> None:
    assert night.control("disarm", {"account_ref": REF}).status_code == 200
    (row,) = rows(night, "disarm")
    assert ended(night) == {"action": "disarm", "reason": "OWNER", "ts": row.ts}


def test_ended_by_the_first_stop_after_the_yes_not_the_last(night: World) -> None:
    assert night.control("kill", {"state": 1, "scope": "root", "reason_code": "LOOKS_WRONG"}).status_code == 200
    want = {"action": "kill", "reason": "LOOKS_WRONG", "ts": rows(night, "kill")[0].ts}
    assert ended(night) == want
    night.clock.advance(60)
    assert night.control("kill_clear", {"scope": "root", "reason_code": "FIXED"}).status_code == 200
    night.clock.advance(60)
    assert service_disarm(night, "LATCH").status_code == 200
    assert ended(night) == want


def test_ended_by_a_kill_clear(night: World) -> None:
    """A kill set on the host leaves no row; its clear through the api does."""
    t.kf(night).set(KillState.NO_ENTRIES, "root", "host", "HOST", night.clock.t)
    assert ended(night) is None  # no row to read a reason from
    assert night.control("kill_clear", {"scope": "root", "reason_code": "FIXED"}).status_code == 200
    assert ended(night) == {"action": "kill_clear", "reason": "FIXED", "ts": rows(night, "kill_clear")[0].ts}


def test_not_ended_by_anything_once_the_owner_withdrew(night: World) -> None:
    assert t.revoke(night, headers=night.owner()).status_code == 200
    assert ended(night) is None
    assert night.control("disarm", {"account_ref": REF}).status_code == 200  # after the withdrawal it ended nothing
    assert ended(night) is None


def test_the_owner_withdrawing_after_a_stop_has_the_last_word(night: World) -> None:
    assert service_disarm(night, "LATCH").status_code == 200
    assert t.revoke(night, headers=night.owner()).status_code == 200
    assert ended(night) is None


def test_a_stop_before_any_yes_ended_nothing(world: World) -> None:
    w = t.setup(world)
    assert w.control("disarm", {"account_ref": REF}).status_code == 200
    assert ended(w) is None


def test_a_new_yes_leaves_the_old_stop_behind(night: World) -> None:
    assert service_disarm(night, "LATCH").status_code == 200
    assert ended(night) is not None
    night.clock.advance(60)
    assert t.grant(night).status_code == 200
    assert switch(night) == {**NOTHING, "state": "not_known"}


@pytest.mark.parametrize("stored", ["{", "[]", '{"record": null}', '{"record": {"reason_code": 7}}'])
def test_a_stop_whose_reason_cannot_be_read_is_still_named(night: World, stored: str) -> None:
    assert night.control("kill", {"state": 1, "scope": "root"}).status_code == 200
    (row,) = rows(night, "kill")
    with night.state.session_factory() as s:
        s.execute(update(AuditRow).where(AuditRow.seq == row.seq).values(payload=stored))
        s.commit()
    assert ended(night) == {"action": "kill", "reason": None, "ts": row.ts}


# ---- the age of a report -------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("age", "fresh"), [(179, True), (180, True), (181, False)])
@pytest.mark.parametrize("suspended", [False, True])
def test_a_report_counts_for_180_seconds(night: World, age: int, fresh: bool, suspended: bool) -> None:
    told(night, **(STOPPED if suspended else {}))
    at = night.clock.t.isoformat()
    night.clock.advance(age)
    got = switch(night)
    assert got["state"] == (("suspended" if suspended else "on") if fresh else "not_known")
    assert got["reported_at"] == at
    if not fresh:
        assert got["reason_code"] is None and got["since"] is None


@pytest.mark.parametrize(("later", "want"), [(80, "on"), (81, "not_known")])
def test_a_report_that_was_long_on_its_way_is_as_old_as_its_own_time(night: World, later: int, want: str) -> None:
    told(night, ts=ago(night, 100))
    night.clock.advance(later)
    assert switch(night)["state"] == want


@pytest.mark.parametrize(("later", "want"), [(180, "on"), (181, "not_known")])
def test_a_sender_whose_clock_is_ahead_buys_no_time(night: World, later: int, want: str) -> None:
    told(night, ts=ago(night, -60))
    night.clock.advance(later)
    assert switch(night)["state"] == want


def test_a_report_from_the_future_is_refused_and_changes_nothing(night: World) -> None:
    told(night, **STOPPED)
    r = tell(night, ts=ago(night, -61))
    assert r.status_code == 422 and r.json()["error"] == "AHEAD_OF_CLOCK", r.text
    assert switch(night)["state"] == "suspended"


def test_not_known_when_the_apis_clock_went_back_behind_the_report(night: World) -> None:
    told(night)
    night.clock.advance(-61)
    assert switch(night)["state"] == "not_known"


# ---- which report is held ------------------------------------------------------------------------------------------
def test_a_report_older_than_the_one_held_is_refused_and_changes_nothing(night: World) -> None:
    told(night, **STOPPED)
    at = night.clock.t.isoformat()
    night.clock.advance(1)
    r = tell(night, ts=ago(night, 2))  # sent before the stop, delivered after it
    assert r.status_code == 409 and r.json()["status"] == "older", r.text
    assert switch(night) == {
        "state": "suspended",
        "reason_code": "KILL",
        "since": SINCE,
        "reported_at": at,
        "ended_by": None,
    }


def test_two_reports_of_one_instant_the_suspended_one_stands(night: World) -> None:
    told(night)
    told(night, **STOPPED)  # the marker was written within the clock's one tick: never lost as "not later"
    assert switch(night)["state"] == "suspended"
    r = night.post(PATH, body(night), ts=night.clock.ts + 1)  # signed anew: not a replay of the first
    assert r.status_code == 409 and r.json()["status"] == "conflict", r.text
    assert switch(night)["state"] == "suspended"


def test_the_same_report_again_is_a_duplicate_and_buys_no_time(night: World) -> None:
    doc = body(night)
    assert night.post(PATH, doc).status_code == 200
    at = night.clock.t.isoformat()
    night.clock.advance(100)
    again = night.post(PATH, doc)
    assert again.status_code == 200 and again.json()["status"] == "duplicate", again.text
    assert switch(night)["reported_at"] == at
    night.clock.advance(81)
    assert switch(night)["state"] == "not_known"


def test_a_held_report_ahead_of_a_clock_that_went_back_is_replaced(night: World) -> None:
    told(night)
    night.clock.advance(-120)
    told(night, **STOPPED)
    assert switch(night)["state"] == "suspended"


def test_a_report_for_another_account_is_refused_and_changes_nothing(night: World) -> None:
    r = tell(night, account_ref="other-main")
    assert r.status_code == 422 and r.json()["error"] == "UNKNOWN_ACCOUNT_REF", r.text
    assert switch(night) == {"state": "not_known", **NOTHING}
    told(night, **STOPPED)
    night.clock.advance(1)
    assert tell(night, account_ref="other-main").status_code == 422
    assert switch(night)["state"] == "suspended"


@pytest.mark.parametrize("suspended", [False, True])
def test_after_a_restart_not_known_until_the_next_report(night: World, suspended: bool) -> None:
    """The last report is held by the running api only. A restart forgets it, which is never shown as on."""
    told(night, **(STOPPED if suspended else {}))
    again = _on(night, "paper", [REF])  # a new process on the same database
    assert switch(again) == {"state": "not_known", **NOTHING}
    again.clock.advance(5)
    told(again, **(STOPPED if suspended else {}))
    assert switch(again)["state"] == ("suspended" if suspended else "on")


# ---- the document and who may send it ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "over",
    [
        {"schema": "quantdesk/auto_suspended@2"},
        {"suspended": "false"},
        {"suspended": 0},
        {"suspended": None},
        {"suspended": True, "reason_code": "kill"},
        {"suspended": True, "reason_code": ""},
        {"suspended": True, "reason_code": "X" * 65},
        {"suspended": True, "reason_code": "KILL\n"},
        {"suspended": True, "since": "2026-12-01T14:31:07"},
        {"suspended": True, "since": "2026-12-01"},
        {"suspended": True, "since": "2026-13-01T14:31:07+00:00"},
        {"reason_code": "KILL"},  # "not suspended, because KILL" says two things: it is not read as on
        {"since": SINCE},
        {"ts": "2026-12-01T14:48:00"},
        {"ts": "2026-13-01T14:48:00+00:00"},
        {"ts": None},
        {"note": "free text"},
        {"env": "paper"},
    ],
)
def test_a_report_that_is_not_the_agreed_document_is_refused_and_changes_nothing(
    night: World, over: dict[str, Any]
) -> None:
    r = tell(night, **over)
    assert r.status_code == 422 and r.json()["error"] == "INVALID", r.text
    assert switch(night) == {"state": "not_known", **NOTHING}


@pytest.mark.parametrize("field", ["schema", "account_ref", "suspended", "reason_code", "since", "ts"])
def test_every_field_is_required(night: World, field: str) -> None:
    doc = {k: v for k, v in body(night).items() if k != field}
    r = night.post(PATH, doc)
    assert r.status_code == 422 and r.json()["error"] == "INVALID", r.text
    assert switch(night)["state"] == "not_known"


@pytest.mark.parametrize("code", ["K", "AUTO_MARK_UNREADABLE", "KILL_NOW_B_", "X" * 64])
def test_every_reason_the_order_service_can_send_is_taken(night: World, code: str) -> None:
    told(night, suspended=True, reason_code=code)
    assert switch(night)["reason_code"] == code


def test_the_scope_word_is_its_own(night: World) -> None:
    scoped = json.loads(night.runtime.scopes_path.read_text())
    for key in ("auto-arm", "console", "routine", "mdata"):
        r = tell(night, key)
        assert r.status_code == 403 and r.json()["error"] == "KEY_SCOPE", key
    scoped["keys"]["gateway-1"]["ingest"].remove("auto_suspended")  # `arm_taken` and `disarm` do not include it
    night.runtime.scopes_path.write_text(json.dumps(scoped))
    assert tell(night).status_code == 403
    assert night.client.post(PATH, json=body(night), headers=night.owner()).status_code in (401, 403)
    assert switch(night)["state"] == "not_known"
    assert not parse_scopes(
        json.dumps({"keys": {"auto-arm": {"control": ["auto_arm"], "ingest": ["auto_suspended"]}}})
    ).ok


def test_the_schema_is_local_and_not_in_the_vendored_bundle() -> None:
    assert not (contracts.contracts_dir() / "auto_suspended.schema.json").exists()
    assert contracts.errors("auto_suspended", {"schema": SCHEMA})  # incomplete: refused


# ---- a report and nothing more -------------------------------------------------------------------------------------
def test_a_report_writes_no_row_and_moves_no_arming(night: World) -> None:
    t.arm_tonight(night)
    with night.state.session_factory() as s:
        before = audit.head(s)
    for over in ({}, STOPPED, {}):
        night.clock.advance(1)
        told(night, **over)
    with night.state.session_factory() as s:
        assert audit.head(s) == before
        assert s.execute(text("SELECT count(*) FROM audit WHERE action = 'disarm'")).scalar_one() == 0
    assert t.armed(night) and len(rows(night, "arm")) == 1
