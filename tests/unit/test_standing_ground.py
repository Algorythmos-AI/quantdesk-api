"""What an automatic arming stands on, checked again wherever it is used: the very yes it was made under, the policy file
as it is on disk, the kill folder as it was at the yes, one attempt a night whatever the clock does, and the clock after
the wait for the lock. Against the real app, audit chain and kill files."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import threading
import time
import zlib
from collections.abc import Callable
from typing import Any

import pytest
from quantdesk_core.kill import KillState
from sqlalchemy import text

from quantdesk_api import audit, desk_watch, standing
from quantdesk_api.db import lock
from tests.conftest import World
from tests.unit import test_standing as t
from tests.unit.test_standing import NIGHT, REF, arm_tonight, ask, at, at_ny, auto, codes, outcome, payload, rows, take
from tests.unit.test_standing_take import late, served, tonight, withdrawn

GONE = {"account_ref": REF, "armed": False, "record": None, "seq": None}
SMALLER = {"per_trade_max_loss_usd": 1, "per_day_max_loss_usd": 1, "per_week_max_loss_usd": 1, "max_positions": 1}


@pytest.fixture
def night(world: World) -> World:
    return t.night_at(world, NIGHT)


def new_yes(w: World, **over: Any) -> None:
    """A yes given now, on a kill folder that last changed now."""
    w.clock.advance(31)
    t.touch(w, w.clock.t)
    r = t.grant(w, **over)
    assert r.status_code == 200, r.text
    assert auto(w)["granted"] is True


def revoked(w: World) -> None:
    assert t.revoke(w).status_code == 200


def owner_disarmed(w: World) -> None:
    assert w.control("disarm", {"account_ref": REF}).status_code == 200


def service_disarmed(w: World) -> None:
    doc = {"schema": "quantdesk/control@1", "type": "disarm", "account_ref": REF, "reason_code": "LATCH",
           "actor": "execution", "ts": w.clock.t.isoformat()}  # fmt: skip
    assert w.post("/ingest/disarm", doc).status_code == 200


def killed(w: World) -> None:
    assert w.control("kill", {"state": 1, "scope": "root"}).status_code == 200


def killed_and_cleared(w: World) -> None:
    killed(w)
    w.clock.advance(31)
    assert w.control("kill_clear", {"scope": "root", "reason_code": "DONE"}).status_code == 200


def host_killed(w: World) -> None:
    t.kf(w).set(KillState.FLATTEN, "root", "host", "HOST", w.clock.t)
    t.touch(w, w.clock.t)


def host_killed_and_cleared(w: World) -> None:
    host_killed(w)
    t.kf(w).clear("root", "host", "HOST", w.clock.t)
    t.touch(w, w.clock.t)


def said_again(w: World) -> None:
    new_yes(w)


STOPS = [revoked, owner_disarmed, service_disarmed, killed, killed_and_cleared, host_killed, host_killed_and_cleared]


# ---- a take is noted under the arming's own yes only ----------------------------------------------------------------
@pytest.mark.parametrize("over", [SMALLER, {}], ids=["smaller", "the_same_figures"])
@pytest.mark.parametrize("stop", [revoked, killed_and_cleared, host_killed_and_cleared, None])
def test_sa1_a_take_under_another_yes_is_not_noted(
    night: World, stop: Callable[[World], None] | None, over: dict[str, Any]
) -> None:
    arming = arm_tonight(night)
    night.clock.advance(5)
    if stop is not None:
        stop(night)
    new_yes(night, **over)
    late(night, take(night, arming, True), "ARMING_WITHDRAWN")
    assert served(night) == GONE
    at_ny(night, 12, 0)
    assert served(night) == GONE and outcome(night) == "did_not_arm"
    assert [p["codes"] for p in withdrawn(night)] == [["NOT_TAKEN_BY_DEADLINE"]]
    assert auto(night)["granted"] is True


def test_sa1_a_take_under_its_own_yes_is_noted(night: World) -> None:
    arming = arm_tonight(night)
    (yes,) = rows(night, "standing_grant")
    assert payload(rows(night, "arm")[0])["auto"]["grant_seq"] == yes.seq
    assert take(night, arming, True).status_code == 200 and served(night)["armed"] is True


@pytest.mark.parametrize("stop", [revoked, host_killed])
def test_sa1_a_second_take_is_not_noted_once_the_yes_is_gone(night: World, stop: Callable[[World], None]) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, True).status_code == 200
    night.clock.advance(5)
    stop(night)
    late(night, take(night, arming, True), "ARMING_WITHDRAWN", noted=1)
    assert served(night)["armed"] is True  # the first one stands


# ---- an arming with no noted take is served only while its own yes stands ------------------------------------------
@pytest.mark.parametrize("stop", [*STOPS, said_again])
def test_sa2_a_pending_arming_is_not_served_once_its_yes_is_gone(night: World, stop: Callable[[World], None]) -> None:
    arm_tonight(night)
    night.clock.advance(5)
    assert served(night)["armed"] is True
    stop(night)
    gone = served(night)  # after a disarm the state serves the disarm's own record, as ever: never the arming's
    assert gone == GONE or (gone["armed"] is False and gone["record"]["type"] == "disarm")
    assert auto(night)["night"] == tonight(night, attempted=True) and outcome(night) == "pending"
    (seen,) = desk_watch._read(night.state, night.clock.t)
    assert seen.armed is False
    assert rows(night, "auto_withdrawn") == []  # no new reason and no new row before the deadline
    at_ny(night, 9, 58, 59)
    assert served(night) == gone and rows(night, "auto_withdrawn") == []
    at_ny(night, 9, 59, 0)
    assert served(night) == gone and outcome(night) == "did_not_arm"
    assert [p["codes"] for p in withdrawn(night)] == [["NOT_TAKEN_BY_DEADLINE"]]


@pytest.mark.parametrize("stop", [revoked, killed_and_cleared, host_killed_and_cleared])
def test_sa2_a_new_yes_does_not_bring_it_back(night: World, stop: Callable[[World], None]) -> None:
    arm_tonight(night)
    night.clock.advance(5)
    stop(night)
    assert served(night) == GONE
    new_yes(night)
    assert served(night) == GONE


def test_sa2_the_owner_arms_by_hand_once_the_yes_is_gone(night: World) -> None:
    arming = arm_tonight(night)
    night.clock.advance(5)
    revoked(night)
    mine = night.arm(account_ref=REF, env="paper")
    assert mine.status_code == 200, mine.text
    late(night, take(night, arming, True), "ARMING_WITHDRAWN")
    at_ny(night, 10, 30)
    st = served(night)
    assert st["armed"] is True and st["seq"] == mine.json()["audit"]["seq"] and st["record"]["actor"] == "owner"


def test_sa2_a_refusal_is_still_noted_for_an_arming_no_longer_served(night: World) -> None:
    arming = arm_tonight(night)
    night.clock.advance(5)
    revoked(night)
    assert served(night) == GONE
    assert take(night, arming, False, "KILL_IN_FORCE").status_code == 200
    assert [p["codes"] for p in withdrawn(night)] == [["TAKE_REFUSED"]] and outcome(night) == "did_not_arm"


@pytest.mark.parametrize("stop", [revoked, killed, host_killed, host_killed_and_cleared, said_again])
def test_sa2_an_arming_whose_take_was_noted_is_not_touched(night: World, stop: Callable[[World], None]) -> None:
    arming = arm_tonight(night)
    night.clock.advance(3)
    assert take(night, arming, True).status_code == 200
    stop(night)
    for clock in ((9, 58, 59), (12, 0, 0), (15, 59, 59)):
        at_ny(night, *clock)
        assert served(night)["seq"] == arming["audit"]["seq"] and outcome(night) == "taken"
    assert withdrawn(night) == []


def test_sa2_a_kill_in_force_hides_a_pending_arming_whatever_the_folders_time_says(night: World) -> None:
    arming = arm_tonight(night)
    before = night.runtime.control_dir.stat()
    t.kf(night).set(KillState.NO_ENTRIES, "root", "host", "HOST", night.clock.t)
    os.utime(night.runtime.control_dir, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert auto(night)["granted"] is True  # the yes alone does not see it
    assert served(night) == GONE
    late(night, take(night, arming, True), "ARMING_WITHDRAWN")


def test_sa2_the_owners_own_arming_needs_no_yes(world: World) -> None:
    w = t.setup(world)
    at(w, NIGHT)
    assert w.arm(account_ref=REF, env="paper").status_code == 200
    host_killed(w)
    assert served(w)["armed"] is True  # as before: the kill is served beside it


# ---- the policy file, read again ------------------------------------------------------------------------------------
def _edit(w: World, change: Callable[[dict[str, Any]], object]) -> None:
    p = w.runtime.config_path
    doc = json.loads(p.read_text())
    change(doc)
    p.write_text(json.dumps(doc))


def _directory(w: World) -> None:
    w.runtime.config_path.unlink()
    w.runtime.config_path.mkdir()


def _pipe(w: World) -> None:
    w.runtime.config_path.unlink()
    os.mkfifo(w.runtime.config_path)


CHANGES: dict[str, Callable[[World], object]] = {
    "gone": lambda w: w.runtime.config_path.unlink(),
    "cut": lambda w: w.runtime.config_path.write_text(w.runtime.config_path.read_text()[:-2]),
    "not_text": lambda w: w.runtime.config_path.write_bytes(b"\xff\xfe\x00"),
    "directory": _directory,
    "pipe": _pipe,
    "lower": lambda w: _edit(w, lambda d: d["ceilings"].update(per_day_max_loss_usd=1)),
    "higher": lambda w: _edit(w, lambda d: d["ceilings"].update(max_positions=100)),
    "another_account": lambda w: _edit(w, lambda d: d.update(account_refs=["paper-two"])),
    "live": lambda w: _edit(w, lambda d: d.update(env="live")),
    "another_owner": lambda w: _edit(w, lambda d: d["access"].update(owner_actor="someone")),
    "an_unknown_key": lambda w: _edit(w, lambda d: d.update(extra=1)),
}


@pytest.mark.parametrize("change", CHANGES.values(), ids=list(CHANGES))
def test_sa3_a_policy_file_that_is_not_the_loaded_one_arms_nothing(night: World, change: Any) -> None:
    assert auto(night)["figures_match"] is True
    before = night.state.config
    change(night)
    a = auto(night)
    assert a["granted"] is True and a["figures_match"] is False
    r = ask(night)
    assert r.status_code == 422 and codes(r) == ["SETTINGS_CHANGED"], r.text
    assert payload(rows(night, "auto_attempt")[0])["codes"] == ["SETTINGS_CHANGED"] and rows(night, "arm") == []
    assert night.state.config is before  # never the new values without a restart


def test_sa3_figures_do_not_match_with_no_decision_either(night: World) -> None:
    t.decide(night, None)
    assert auto(night)["figures_match"] is None
    CHANGES["lower"](night)
    assert auto(night)["figures_match"] is False


def test_sa3_the_same_settings_in_another_spelling_arm(night: World) -> None:
    p = night.runtime.config_path
    p.write_text(json.dumps(json.loads(p.read_text()), indent=4, sort_keys=True) + "\n")
    assert auto(night)["figures_match"] is True and ask(night).status_code == 200


def test_sa3_the_owners_own_arm_does_not_read_the_file_again(night: World) -> None:
    CHANGES["lower"](night)
    assert night.arm(account_ref=REF, env="paper").status_code == 200


# ---- a pipe in the decision's place ---------------------------------------------------------------------------------
@pytest.mark.parametrize("what", ["ask", "state"])
def test_sa4_a_pipe_in_the_decisions_place_holds_nobody(night: World, what: str) -> None:
    p = t.decision_path(night)
    p.unlink()
    os.mkfifo(p)
    out: list[Any] = []
    calls: dict[str, Callable[[], Any]] = {"ask": lambda: ask(night), "state": lambda: t.state(night)}
    th = threading.Thread(target=lambda: out.append(calls[what]()), daemon=True)
    th.start()
    th.join(20)
    held = th.is_alive()
    while th.is_alive():  # let a held reader go, so that the test ends
        with contextlib.suppress(OSError):
            os.close(os.open(p, os.O_WRONLY | os.O_NONBLOCK))
        time.sleep(0.05)
    assert not held
    if what == "ask":
        assert out[0].status_code == 422 and codes(out[0]) == ["NO_DECISION"]
    else:
        assert out[0]["auto"]["figures_match"] is None


# ---- the kill folder as it was at the yes ---------------------------------------------------------------------------
def test_sa5_the_yes_keeps_the_folders_time_beside_its_record(night: World) -> None:
    (row,) = rows(night, "standing_grant")
    p = payload(row)
    assert p["control_mtime_ns"] == night.runtime.control_dir.stat().st_mtime_ns
    assert set(p) == {"record", "via", "control_mtime_ns"} and "control_mtime_ns" not in p["record"]


def test_sa5_a_yes_stamped_ahead_does_not_outlive_a_host_kill(world: World) -> None:
    """The clock ran five minutes fast at the yes: a kill set and cleared after it is stamped before it."""
    w = t.setup(world)
    at(w, t.EVE + dt.timedelta(minutes=5))
    r = t.grant(w)
    assert r.status_code == 200
    w.scopes["sha"] = r.json()["record"]["figures_sha256"]
    at(w, t.EVE + dt.timedelta(minutes=2))
    assert auto(w)["granted"] is True
    host_killed_and_cleared(w)
    assert auto(w)["granted"] is False
    at(w, NIGHT)
    t.ready(w)
    r = ask(w)
    assert r.status_code == 422 and "KILL_SINCE_GRANT" in codes(r)


def test_sa5_a_folder_time_set_back_does_not_bring_the_yes_back(night: World) -> None:
    host_killed_and_cleared(night)
    assert auto(night)["granted"] is False
    t.touch(night, t.EVE - dt.timedelta(days=2))
    assert auto(night)["granted"] is False
    r = ask(night)
    assert r.status_code == 422 and codes(r) == ["KILL_SINCE_GRANT"]


def test_sa5_a_folder_time_later_than_the_yes_never_stands(world: World) -> None:
    w = t.setup(world)
    t.touch(w, t.EVE + dt.timedelta(seconds=1))
    assert t.grant(w).status_code == 200
    assert auto(w)["granted"] is False


@pytest.mark.parametrize("value", ["absent", None, True, "text", 1.5, 0])
def test_sa5_a_yes_without_the_folders_time_does_not_stand(night: World, value: Any) -> None:
    old = payload(rows(night, "standing_grant")[0])
    if value == "absent":
        old.pop("control_mtime_ns", None)
    else:
        old["control_mtime_ns"] = str(old.get("control_mtime_ns")) if value == "text" else value
    with night.state.session_factory() as s:
        audit.append(s, now=night.clock.t, actor="owner", action="standing_grant", payload=old, account_ref=REF)
        s.commit()
    assert auto(night)["granted"] is False
    r = ask(night)
    assert r.status_code == 422 and codes(r) == ["KILL_SINCE_GRANT"]


# ---- one attempt a night, whatever the clock does -------------------------------------------------------------------
def test_sa6_a_night_already_asked_for_is_not_asked_again_after_the_clock_went_on_and_back(night: World) -> None:
    assert ask(night, figures_sha256="0" * 64).status_code == 422
    at(night, NIGHT + dt.timedelta(days=1))
    t.ready(night)
    assert ask(night, figures_sha256="0" * 64).status_code == 422
    at(night, NIGHT + dt.timedelta(minutes=2))
    t.ready(night)
    r = ask(night)
    assert r.status_code == 409 and codes(r) == ["ALREADY_ATTEMPTED"] and rows(night, "arm") == []
    assert auto(night)["night"]["attempted"] is True and outcome(night) == "did_not_arm"  # tonight's own attempt


def test_sa6_no_night_before_the_newest_attempt_is_asked_for(night: World) -> None:
    at(night, NIGHT + dt.timedelta(days=1))
    t.ready(night)
    assert ask(night, figures_sha256="0" * 64).status_code == 422
    at(night, NIGHT)
    t.ready(night)
    r = ask(night)
    assert r.status_code == 409 and codes(r) == ["ALREADY_ATTEMPTED"] and rows(night, "arm") == []
    assert auto(night)["night"] == tonight(night) and outcome(night) == "pending"  # the state speaks of tonight only


def test_sa6_any_of_the_newest_attempts_counts_not_only_the_last(night: World) -> None:
    assert ask(night, figures_sha256="0" * 64).status_code == 422
    old = {**payload(rows(night, "auto_attempt")[0]), "ny_date": "2026-11-30"}
    with night.state.session_factory() as s:
        audit.append(s, now=night.clock.t, actor="auto.standing", action="auto_attempt", payload=old, account_ref=REF)
        s.commit()
    night.clock.advance(5)
    assert ask(night).status_code == 409 and rows(night, "arm") == []
    assert auto(night)["night"]["attempted"] is True


def test_sa6_the_next_night_is_open_after_a_night_that_was_asked_for(night: World) -> None:
    assert ask(night, figures_sha256="0" * 64).status_code == 422
    at(night, NIGHT + dt.timedelta(days=1))
    t.ready(night)
    assert ask(night).status_code == 200


# ---- the clock after the wait for the lock --------------------------------------------------------------------------
def waits_until(w: World, monkeypatch: pytest.MonkeyPatch, then: dt.datetime) -> None:
    """The request gets the audit chain's lock only at `then`."""

    def slow(s: Any, name: str) -> None:
        lock(s, name)
        at(w, then)

    monkeypatch.setattr(standing, "lock", slow)


@pytest.mark.parametrize(
    "then",
    [NIGHT.replace(minute=55, second=1), NIGHT.replace(hour=16, minute=1), NIGHT + dt.timedelta(days=1),
     NIGHT - dt.timedelta(seconds=1)],
    ids=["after_the_window", "after_the_close", "the_next_day", "before_the_window"],
)  # fmt: skip
def test_sa7_a_request_that_waited_out_of_its_window_is_refused_as_if_asked_then(
    night: World, monkeypatch: pytest.MonkeyPatch, then: dt.datetime
) -> None:
    waits_until(night, monkeypatch, then)
    r = ask(night)
    assert r.status_code == 422 and codes(r) == ["AUTO_WINDOW"], r.text
    assert rows(night, "auto_attempt", "arm") == [] and len(rows(night, "auto_refused")) == 1


def test_sa7_a_decision_that_grew_too_old_while_waiting_is_stale(night: World, monkeypatch: pytest.MonkeyPatch) -> None:
    t.decide(night, t.decision(night, ts=(NIGHT - dt.timedelta(minutes=14)).isoformat()))
    waits_until(night, monkeypatch, NIGHT + dt.timedelta(minutes=1, seconds=1))
    r = ask(night)
    assert r.status_code == 422 and codes(r) == ["DECISION_STALE"]
    assert payload(rows(night, "auto_attempt")[0])["codes"] == ["DECISION_STALE"] and rows(night, "arm") == []


def test_sa7_the_arming_is_issued_at_the_later_time(night: World, monkeypatch: pytest.MonkeyPatch) -> None:
    then = NIGHT.replace(minute=55)  # the last second of the window
    waits_until(night, monkeypatch, then)
    r = ask(night)
    assert r.status_code == 200, r.text
    assert dt.datetime.fromisoformat(r.json()["record"]["issued_at"]) == then
    assert {dt.datetime.fromisoformat(x.ts) for x in rows(night, "auto_attempt", "arm")} == {then}


@pytest.mark.postgres
def test_sa7_a_request_really_held_by_the_lock(night: World) -> None:
    if night.engine.dialect.name != "postgresql":
        pytest.skip("the lock is Postgres's")
    key, out = zlib.crc32(b"audit") - 2**31, []
    with night.engine.connect() as c:
        c.execute(text("SELECT pg_advisory_lock(:k)"), {"k": key})
        c.commit()
        th = threading.Thread(target=lambda: out.append(ask(night)))
        th.start()
        waiting: Any = 0
        for _ in range(1500):
            waiting = c.execute(
                text("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND NOT granted")
            ).scalar()
            c.commit()
            if waiting:
                break
            time.sleep(0.02)
        at_ny(night, 9, 57)
        c.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
        c.commit()
    th.join(60)
    assert waiting == 1 and out[0].status_code == 422 and codes(out[0]) == ["AUTO_WINDOW"]
    assert rows(night, "auto_attempt", "arm") == []


# ---- a time outside the calendar ------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "value", ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00", "0001-01-01T00:00:00+00:00"]
)
@pytest.mark.parametrize(("field", "want"), [("ts", "DECISION_STALE"), ("session_close", "DECISION_RED")])
def test_sa8_a_time_that_overflows_is_no_time(night: World, field: str, want: str, value: str) -> None:
    t.decide(night, t.decision(night, **{field: value}))
    r = night.get("/control/state", "auto-arm")
    assert r.status_code == 200, r.text
    assert r.json()["auto"]["figures_match"] is (None if field == "ts" else True)
    r = ask(night)
    assert r.status_code == 422 and codes(r) == [want], r.text


# ---- a take with reasons --------------------------------------------------------------------------------------------
def test_sa9_a_take_that_carries_a_reason_is_invalid(night: World) -> None:
    arming = arm_tonight(night)
    r = take(night, arming, True, "AUTO_STALE")
    assert r.status_code == 422 and r.json()["error"] == "INVALID", r.text
    assert rows(night, "arm_taken") == [] and outcome(night) == "pending" and served(night)["armed"] is True
    assert take(night, arming, True).status_code == 200


def test_sa9_a_refusal_with_or_without_a_reason_is_as_before(night: World) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, False).status_code == 200 and outcome(night) == "did_not_arm"
