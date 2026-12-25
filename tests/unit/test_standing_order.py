"""What a kill, a disk that is full, a damaged row or a lock held by another does to the nightly arming: a kill ends the
night, a kill that cannot be written ends the yes, a read never waits, an attempt that cannot be read says so and how the
nights open again. Against the real app, audit chain and kill files."""

from __future__ import annotations

import datetime as dt
import json
import os
import threading
import zlib
from collections.abc import Callable
from typing import Any

import pytest
from quantdesk_core.kill import KillError, KillFiles, KillState
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from quantdesk_api import audit, control, desk_watch, standing
from quantdesk_api.config import StartupError, load_config
from tests.conftest import World
from tests.unit import test_standing as t
from tests.unit.test_standing import NIGHT, REF, arm_tonight, ask, at, at_ny, auto, codes, outcome, payload, rows, take
from tests.unit.test_standing_figures import policy
from tests.unit.test_standing_ground import (
    GONE,
    host_killed,
    host_killed_and_cleared,
    killed,
    killed_and_cleared,
    new_yes,
    revoked,
)
from tests.unit.test_standing_take import late, served, tonight, withdrawn
from tests.unit.test_standing_wrong_edits import write


@pytest.fixture
def night(world: World) -> World:
    return t.night_at(world, NIGHT)


def damage(w: World, action: str, doc: str = "{") -> None:
    with w.engine.begin() as c:
        c.execute(text("UPDATE audit SET payload=:p WHERE action=:a"), {"p": doc, "a": action})


# ---- a read never waits for the audit lock --------------------------------------------------------------------------
def test_a_read_that_does_not_get_the_lock_answers_and_leaves_the_row(
    night: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    arming = arm_tonight(night)
    at_ny(night, 9, 59)
    monkeypatch.setattr(standing, "try_lock", lambda s, name: False)
    assert served(night) == GONE and outcome(night) == "did_not_arm" and withdrawn(night) == []
    monkeypatch.undo()
    assert served(night) == GONE
    assert [p["arm_seq"] for p in withdrawn(night)] == [arming["audit"]["seq"]]


@pytest.mark.postgres
@pytest.mark.parametrize("when", [(9, 50), (9, 59)], ids=str)
def test_a_read_does_not_wait_while_another_holds_the_lock(night: World, when: tuple[int, int]) -> None:
    if night.engine.dialect.name != "postgresql":
        pytest.skip("the lock is Postgres's")
    arm_tonight(night)
    at_ny(night, *when)
    late_ = when == (9, 59)
    out: list[Any] = []
    with night.engine.connect() as c:
        c.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": zlib.crc32(b"audit") - 2**31})
        th = threading.Thread(target=lambda: out.append(t.state(night)))
        th.start()
        th.join(20)
        held = th.is_alive()
        c.rollback()
    th.join(60)
    assert not held
    assert out[0]["arms"][0]["armed"] is not late_
    assert out[0]["auto"]["outcome"] == ("did_not_arm" if late_ else "pending")
    assert withdrawn(night) == []  # nobody had the lock to write it
    t.state(night)
    assert len(withdrawn(night)) == (1 if late_ else 0)


# ---- a kill ends tonight's automatic arming, taken or not -----------------------------------------------------------
def engine_killed(w: World) -> None:
    assert w.control("kill", {"state": 1, "scope": "engine", "engine": "options_clone"}).status_code == 200


def killed_and_cleared_on_a_folder_that_looks_the_same(w: World) -> None:
    """The kill's row is in the chain and the folder looks as it did at the yes: the row alone must do."""
    before = w.runtime.control_dir.stat()
    killed_and_cleared(w)
    os.utime(w.runtime.control_dir, ns=(before.st_atime_ns, before.st_mtime_ns))


KILLS = [killed, killed_and_cleared, engine_killed, host_killed, host_killed_and_cleared,
         killed_and_cleared_on_a_folder_that_looks_the_same]  # fmt: skip


@pytest.mark.parametrize("noted", [False, True], ids=["no take yet", "taken"])
@pytest.mark.parametrize("stop", KILLS)
def test_a_kill_ends_the_nights_automatic_arming_for_good(
    night: World, stop: Callable[[World], None], noted: bool
) -> None:
    arming = arm_tonight(night)
    night.clock.advance(3)
    if noted:
        assert take(night, arming, True).status_code == 200 and served(night)["armed"] is True
    stop(night)
    for clock in ((9, 58, 59), (12, 0, 0), (15, 59, 59)):
        at_ny(night, *clock)
        assert served(night) == GONE and auto(night)["night"]["armed"] is False
        (seen,) = desk_watch._read(night.state, night.clock.t)
        assert seen.armed is False
    assert outcome(night) == ("taken" if noted else "did_not_arm")  # what the night was, as before
    assert auto(night)["granted"] is False


def test_a_kill_in_force_that_left_no_trace_ends_a_taken_arming_while_it_is_there(night: World) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, True).status_code == 200
    before = night.runtime.control_dir.stat()
    t.kf(night).set(KillState.NO_ENTRIES, "root", "host", "HOST", night.clock.t)
    os.utime(night.runtime.control_dir, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert served(night) == GONE


def test_a_new_yes_after_the_kill_does_not_bring_a_taken_arming_back(night: World) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, True).status_code == 200
    killed_and_cleared(night)
    new_yes(night)
    assert served(night) == GONE
    at_ny(night, 11, 0)
    assert served(night) == GONE
    assert take(night, arming, False, "OWNER").status_code == 200  # the order service's word is still heard


def test_after_the_clear_the_owner_arms_by_hand_and_a_kill_does_not_hide_his_own(night: World) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, True).status_code == 200
    killed_and_cleared(night)
    night.clock.advance(31)
    mine = night.arm(account_ref=REF, env="paper")
    assert mine.status_code == 200, mine.text
    night.clock.advance(31)
    killed_and_cleared(night)  # as at the base: the kill is served beside the owner's own arming
    st = served(night)
    assert st["armed"] is True and st["seq"] == mine.json()["audit"]["seq"]


def test_a_kill_before_the_yes_ends_nothing(world: World) -> None:
    w = t.setup(world)
    killed_and_cleared(w)
    w.clock.advance(31)
    t.touch(w, w.clock.t)
    r = t.grant(w)
    assert r.status_code == 200
    w.scopes["sha"] = r.json()["record"]["figures_sha256"]
    at(w, NIGHT)
    t.ready(w)
    arming = arm_tonight(w)
    assert take(w, arming, True).status_code == 200
    at_ny(w, 12, 0)
    assert served(w)["armed"] is True


@pytest.mark.parametrize("seq", [None, "1", True, 10_000])
def test_a_taken_arming_whose_yes_cannot_be_found_is_not_served(night: World, seq: Any) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, True).status_code == 200
    doc = payload(rows(night, "arm")[0])
    doc["auto"]["grant_seq"] = seq
    damage(night, "arm", json.dumps(doc))
    assert served(night) == GONE


# ---- a kill that could not be written -------------------------------------------------------------------------------
@pytest.fixture
def no_write(night: World, monkeypatch: pytest.MonkeyPatch) -> World:
    """The disk is full: core cannot write the kill file, and the folder stays as it was."""

    def full(*_a: Any, **_k: Any) -> Any:
        raise KillError("KILL_WRITE_FAILED", "OSError")

    monkeypatch.setattr(KillFiles, "set", full)
    return night


STOP = {"state": 3, "scope": "root"}


def test_a_kill_that_cannot_be_written_ends_the_yes(no_write: World) -> None:
    w = no_write
    assert auto(w)["granted"] is True
    r = w.control("kill", STOP)
    assert r.status_code == 500 and r.json()["error"] == "KILL_WRITE_FAILED"
    assert codes(r) == ["KILL_WRITE_FAILED", "STANDING_YES_ENDED"]
    (row,) = rows(w, "standing_revoke")
    assert row.account_ref == REF and row.actor == "owner" and payload(row)["cause"] == "KILL_WRITE_FAILED"
    assert rows(w, "kill") == [] and auto(w)["granted"] is False
    a = ask(w)
    assert a.status_code == 422 and codes(a) == ["NO_GRANT"] and rows(w, "arm") == []


def test_a_kill_that_cannot_be_written_ends_a_pending_arming(no_write: World) -> None:
    arm_tonight(no_write)
    assert no_write.control("kill", STOP).status_code == 500
    assert served(no_write) == GONE


def test_when_the_yes_cannot_be_ended_either_the_answer_says_so(
    no_write: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = no_write

    def lost(*_a: Any, **_k: Any) -> Any:
        raise OperationalError("lost", {}, Exception("lost"))

    monkeypatch.setattr(audit, "append", lost)
    r = w.control("kill", STOP)
    assert r.status_code == 500 and r.json()["error"] == "KILL_WRITE_FAILED"
    assert codes(r) == ["KILL_WRITE_FAILED", "STANDING_YES_NOT_ENDED"]
    (said,) = r.json()["errors"]
    assert "still stands" in said and "Disarm" in said
    monkeypatch.undo()
    assert auto(w)["granted"] is True and rows(w, "standing_revoke") == []
    assert w.control("disarm", {"account_ref": REF}).status_code == 200 and auto(w)["granted"] is False


def test_a_kill_that_cannot_be_written_with_no_yes_is_answered_as_before(no_write: World) -> None:
    revoked(no_write)
    before = len(rows(no_write, "standing_revoke"))
    r = no_write.control("kill", STOP)
    assert r.status_code == 500 and codes(r) == ["KILL_WRITE_FAILED"] and "errors" not in r.json()
    assert len(rows(no_write, "standing_revoke")) == before


def test_a_kill_that_is_refused_ends_no_yes(night: World) -> None:
    r = night.control("kill", {"state": 1, "scope": "engine", "engine": "nobody"})
    assert r.status_code == 422 and codes(r) == ["UNKNOWN_ENGINE"] and auto(night)["granted"] is True


# ---- an attempt that cannot be read, or is dated ahead --------------------------------------------------------------
UNREADABLE, AHEAD = ["ALREADY_ATTEMPTED", "ATTEMPT_UNREADABLE"], ["ALREADY_ATTEMPTED", "ATTEMPT_AHEAD"]


def next_night(w: World, days: int = 1) -> None:
    at(w, NIGHT + dt.timedelta(days=days))
    t.ready(w)


def yes_on_the_day_of(w: World, days: int) -> None:
    at(w, NIGHT + dt.timedelta(days=days, hours=-1))
    r = t.grant(w)
    assert r.status_code == 200, r.text


def shut(w: World, want: list[str]) -> None:
    r = ask(w)
    assert r.status_code == 409 and r.json()["error"] == "ALREADY_ATTEMPTED" and codes(r) == want, r.text
    assert payload(rows(w, "auto_refused")[-1])["codes"] == want


@pytest.mark.parametrize("doc", ["{", "[]", '{"ny_date": 7}', '{"ny_date": "today"}'])
def test_an_attempt_that_cannot_be_read_says_so_until_a_new_yes(night: World, doc: str) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, True).status_code == 200
    damage(night, "auto_attempt", doc)
    next_night(night)
    shut(night, UNREADABLE)
    a = auto(night)
    assert a["attempt_code"] == "ATTEMPT_UNREADABLE" and a["outcome"] == "did_not_arm"
    assert a["night"] == tonight(night, attempted=True, refused=True)  # nothing of last night's arming in it
    yes_on_the_day_of(night, 2)
    next_night(night, 2)
    assert auto(night)["attempt_code"] is None and auto(night)["night"] == tonight(night)
    assert ask(night).status_code == 200 and auto(night)["night"]["armed"] is True
    next_night(night, 3)
    assert ask(night).status_code == 200  # and every night after it


def test_an_attempt_dated_ahead_says_so_until_a_new_yes(night: World) -> None:
    next_night(night, 30)
    assert ask(night, figures_sha256="0" * 64).status_code == 422
    next_night(night, 0)
    shut(night, AHEAD)
    a = auto(night)
    assert a["attempt_code"] == "ATTEMPT_AHEAD" and a["night"] == tonight(night)
    yes_on_the_day_of(night, 1)
    next_night(night, 1)
    assert auto(night)["attempt_code"] is None
    assert ask(night).status_code == 200
    next_night(night, 2)
    assert ask(night).status_code == 200


@pytest.mark.parametrize("how", ["tonight only", "with one ahead after it", "with one unreadable after it"])
def test_a_readable_attempt_for_tonight_counts_whatever_yes_came_after(night: World, how: str) -> None:
    assert ask(night, figures_sha256="0" * 64).status_code == 422
    if how != "tonight only":
        write(night, "auto_attempt", {"ny_date": "2026-12-24" if "ahead" in how else None}, "auto.standing")
    new_yes(night)
    t.ready(night)
    r = ask(night)
    assert r.status_code == 409 and codes(r) == ["ALREADY_ATTEMPTED"] and rows(night, "arm") == []
    assert auto(night)["attempt_code"] is None and auto(night)["night"]["attempted"] is True


def test_with_no_yes_in_force_a_bad_attempt_still_counts(night: World) -> None:
    write(night, "auto_attempt", {"ny_date": None}, "auto.standing")
    new_yes(night)
    assert auto(night)["attempt_code"] is None
    night.clock.advance(5)
    revoked(night)
    assert auto(night)["attempt_code"] == "ATTEMPT_UNREADABLE"
    shut(night, UNREADABLE)
    new_yes(night)
    night.clock.advance(5)
    assert night.control("disarm", {"account_ref": REF}).status_code == 200
    shut(night, UNREADABLE)


def test_a_bad_attempt_under_a_newer_one_that_can_be_read_counts_too(night: World) -> None:
    write(night, "auto_attempt", {"ny_date": None}, "auto.standing")
    write(night, "auto_attempt", {"ny_date": "2026-11-30"}, "auto.standing")
    shut(night, UNREADABLE)


def test_with_no_bad_attempt_the_state_says_none(night: World) -> None:
    assert auto(night)["attempt_code"] is None
    arm_tonight(night)
    assert auto(night)["attempt_code"] is None


# ---- the owner's own arm --------------------------------------------------------------------------------------------
def refused_as_armed(w: World, r: Any, before: int) -> None:
    assert r.status_code == 422 and codes(r) == ["ALREADY_ARMED"], r.text
    assert [x.actor for x in rows(w, "arm")] == ["auto.standing"] and served(w)["armed"] is True
    assert payload(rows(w, "arm_refused")[0])["codes"] == ["ALREADY_ARMED"]
    assert t.counter(w) == before  # the code is not spent
    with w.state.session_factory() as s:
        assert audit.verify(s) == []


def test_the_owners_arm_looks_again_before_it_writes(night: World, monkeypatch: pytest.MonkeyPatch) -> None:
    arm_tonight(night)
    real, looks = control.arm_state, []

    def before_the_other(*a: Any) -> dict[str, Any]:
        looks.append(a)
        return {**GONE} if len(looks) == 1 else real(*a)

    before = t.counter(night)
    monkeypatch.setattr(control, "arm_state", before_the_other)
    r = night.arm(account_ref=REF, env="paper")
    monkeypatch.undo()
    refused_as_armed(night, r, before)


@pytest.mark.postgres
def test_the_owners_arm_and_the_nightly_request_at_the_same_moment(
    night: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The nightly request arms between the owner's first look and his row."""
    if night.engine.dialect.name != "postgresql":
        pytest.skip("two writers at once are Postgres's")
    real, got = control._consume_step_up, []

    def slow(*a: Any) -> bool:
        got.append(ask(night).status_code)
        return real(*a)

    before = t.counter(night)
    monkeypatch.setattr(control, "_consume_step_up", slow)
    r = night.arm(account_ref=REF, env="paper")
    monkeypatch.undo()
    assert got == [200]
    refused_as_armed(night, r, before)


@pytest.mark.parametrize(
    ("name", "ok"), [("auto.standing", False), ("auto.x", False), ("auto", True), ("autumn", True)]
)
def test_an_owners_label_that_looks_automatic_is_refused_at_the_start(world: World, name: str, ok: bool) -> None:
    p = world.runtime.config_path
    doc = json.loads(p.read_text())
    doc["access"]["owner_actor"] = name
    p.write_text(json.dumps(doc))
    if ok:
        assert load_config(p).access.owner_actor == name
        return
    with pytest.raises(StartupError) as e:
        load_config(p)
    assert e.value.code == "CONFIG_INVALID"


# ---- what no test held ----------------------------------------------------------------------------------------------
def _no_block(doc: dict[str, Any]) -> str | None:
    doc.pop("auto")
    return None


def _no_block_and_another_actor(doc: dict[str, Any]) -> str | None:
    doc.pop("auto")
    return "owner"  # the row's own actor; the record still says who it was


def _word(doc: dict[str, Any]) -> str | None:
    doc["auto"] = "x"
    return None


def _word_and_other_actors(doc: dict[str, Any]) -> str | None:
    doc["auto"] = "x"
    doc["record"]["actor"] = "owner"
    return "owner"


DAMAGE = [_no_block, _no_block_and_another_actor, _word, _word_and_other_actors]


@pytest.mark.parametrize("change", DAMAGE)
def test_a_damaged_automatic_arming_never_reads_as_the_owners_own(
    night: World, change: Callable[[dict[str, Any]], str | None]
) -> None:
    """The owner's own arming needs no take and stands to its end: a damaged automatic one must not pass for it."""
    arm_tonight(night)
    doc = payload(rows(night, "arm")[0])
    actor = change(doc) or "auto.standing"
    with night.engine.begin() as c:
        c.execute(text("UPDATE audit SET payload=:p, actor=:a WHERE action='arm'"), {"p": json.dumps(doc), "a": actor})
    for clock in ((9, 50, 0), (11, 0, 0)):
        at_ny(night, *clock)
        assert t.owner_state(night)["arms"] == [GONE]
    mine = night.arm(account_ref=REF, env="paper", expires_at=NIGHT.replace(hour=16, minute=0).isoformat())
    assert mine.status_code == 200, mine.text  # and it does not stand in his way


def test_a_row_damaged_after_the_yes_arms_nothing(night: World) -> None:
    assert ask(night, ny_date="2026-11-30").status_code == 422  # a row after the yes: a refusal that uses nothing
    damage(night, "auto_refused", "{}")
    night.clock.advance(5)
    r = ask(night)
    assert r.status_code == 422 and codes(r) == ["AUDIT_BROKEN"] and rows(night, "arm") == []


def test_no_yes_is_given_when_the_kill_folders_time_cannot_be_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = t.setup(world)
    monkeypatch.setattr(standing, "folder_time", lambda state: None)
    r = t.grant(w)
    assert r.status_code == 422 and codes(r) == ["KILL_IN_FORCE"] and rows(w, "standing_grant") == []


@pytest.mark.parametrize(("broken", "want"), [(9, True), (10, None)])
def test_the_ten_newest_decisions_are_looked_through(night: World, broken: int, want: bool | None) -> None:
    good = t.decision(night)
    t.decide(night, None)
    first = NIGHT.date() - dt.timedelta(days=broken)
    ts = (NIGHT - dt.timedelta(days=broken)).isoformat()
    t.decide(night, {**good, "ny_date": first.isoformat(), "ts": ts}, first)
    for back in range(broken):
        t.decide(night, "{", NIGHT.date() - dt.timedelta(days=back))
    assert auto(night)["figures_match"] is want


def test_tonights_attempt_is_found_under_many_newer_ones(night: World) -> None:
    assert ask(night, figures_sha256="0" * 64).status_code == 422
    for i in range(29):
        day = dt.date(2026, 10, 1) + dt.timedelta(days=i)
        write(night, "auto_attempt", {"ny_date": day.isoformat()}, "auto.standing")
    night.clock.advance(5)
    r = ask(night)
    assert r.status_code == 409 and codes(r) == ["ALREADY_ATTEMPTED"]
    assert auto(night)["night"]["attempted"] is True


def test_an_arming_of_another_attempt_is_not_tonights(night: World) -> None:
    assert ask(night, figures_sha256="0" * 64).status_code == 422
    (tried,) = rows(night, "auto_attempt")
    issued = night.clock.t
    figures = payload(rows(night, "standing_grant")[0])["record"]
    rec = standing.arm_record(REF, figures, issued, issued + dt.timedelta(hours=6))
    block = {"ny_date": "2026-12-01", "grant_seq": 1, "attempt_seq": tried.seq + 100, "decision_sha256": None}
    write(night, "arm", {"record": rec, "via": "auto-arm", "auto": block}, "auto.standing")
    a = auto(night)
    assert a["night"] == tonight(night, attempted=True, refused=True) and a["outcome"] == "did_not_arm"


def test_a_named_revoke_says_what_that_account_had(night: World) -> None:
    """`was_granted` speaks of the account named, not of any account."""
    with night.engine.begin() as c:
        c.execute(text("UPDATE audit SET account_ref='former-paper' WHERE action='standing_grant'"))
    r = t.revoke(night)
    assert r.status_code == 200 and r.json()["was_granted"] is False


def test_the_disarm_of_another_account_ends_no_yes(night: World) -> None:
    write(night, "disarm", {"record": {"reason_code": "OWNER"}}, "owner", ref="other-main")
    assert auto(night)["granted"] is True and ask(night).status_code == 200


def test_the_nightly_route_answers_a_stranger_alike_when_the_keys_are_gone(night: World) -> None:
    (night.runtime.secrets_dir / "qd_ingest_keys").unlink()
    r = night.client.post("/control/auto_arm", json={}, headers=night.owner())
    assert r.status_code == 401 and r.json()["error"] == "UNAUTHORIZED"


def test_a_late_take_after_a_kill_is_turned_away_and_the_noted_one_stays(night: World) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, True).status_code == 200
    night.clock.advance(5)
    killed(night)
    late(night, take(night, arming, True), "ARMING_WITHDRAWN", noted=1)
    assert outcome(night) == "taken" and served(night) == GONE


def test_ceilings_lowered_between_the_arming_and_its_take_leave_that_arming_alone(night: World) -> None:
    """Stated in the README: the new ceilings count from the next arming on."""
    arming = arm_tonight(night)
    policy(night, per_day_max_loss_usd=1)
    assert served(night)["armed"] is True and auto(night)["figures_match"] is False
    assert take(night, arming, True).status_code == 200
    assert served(night)["armed"] is True and outcome(night) == "taken"
