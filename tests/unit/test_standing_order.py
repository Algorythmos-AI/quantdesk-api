"""What a kill, a disk that is full, a damaged row or a lock held by another does to the nightly arming: a kill ends the
night, a kill that cannot be written ends the yes, a read never waits, an attempt that cannot be read says so and how the
nights open again. Against the real app, audit chain and kill files."""

from __future__ import annotations

import datetime as dt
import errno
import fcntl
import json
import logging
import os
import threading
import time
import zlib
from collections.abc import Callable
from typing import Any

import pytest
from quantdesk_core import kill
from quantdesk_core.kill import KillFiles, KillState
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from quantdesk_api import audit, contracts, control, desk_watch, standing, standing_yes
from quantdesk_api.config import StartupError, load_config
from quantdesk_api.timeutil import iso_utc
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
    owner_disarmed,
    revoked,
    said_again,
    service_disarmed,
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


@pytest.mark.postgres
def test_the_lock_a_read_took_is_given_back_with_its_row(night: World) -> None:
    """`try_lock` ends with its transaction: another connection has the lock while the reader's own is still open."""
    if night.engine.dialect.name != "postgresql":
        pytest.skip("the lock is Postgres's")
    arm_tonight(night)
    at_ny(night, 9, 59)
    with night.engine.connect() as other, night.state.session_factory() as s:
        other.execute(text("SELECT 1"))  # a connection of its own before the reader takes one
        standing.settle(night.state, s, night.state.now())
        s.execute(text("SELECT 1"))  # the reader goes on, in its next transaction
        q = text("SELECT pg_try_advisory_xact_lock(:k)")
        assert other.execute(q, {"k": zlib.crc32(b"audit") - 2**31}).scalar_one() is True
        other.rollback()
    assert len(withdrawn(night)) == 1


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
STOP = {"state": 3, "scope": "root"}
NOT_WRITTEN, NONE_THERE = "KILL_WRITE_FAILED", "NO_KILL_IN_FORCE"
YES_OVER, YES_LEFT = "STANDING_YES_ENDED", "STANDING_YES_NOT_ENDED"
ARMING_OVER, ARMING_LEFT = "ARMING_ENDED", "ARMING_NOT_ENDED"


def read_only(mp: pytest.MonkeyPatch) -> None:
    """The folder takes no new file: core does not get as far as its lock file, and the folder stays as it was."""
    real: Callable[..., int] = os.open

    def refused(path: Any, *a: Any, **k: Any) -> int:
        if str(path).endswith(kill.LOCK_FILE):
            raise OSError(errno.EROFS, "read-only")
        return real(path, *a, **k)

    mp.setattr(os, "open", refused)


def no_lock(mp: pytest.MonkeyPatch) -> None:
    """The folder's lock cannot be had: core does not wrap this one."""
    real = fcntl.flock

    def refused(fd: int, op: int) -> None:
        if op == fcntl.LOCK_EX:
            raise OSError(errno.ENOLCK, "no locks")
        real(fd, op)

    mp.setattr(fcntl, "flock", refused)


def no_space(mp: pytest.MonkeyPatch) -> None:
    """Core's temporary file is made, and then there is no space: it is taken away and the old file stays."""

    def full(_fd: int) -> None:
        raise OSError(errno.ENOSPC, "no space")

    mp.setattr(os, "fsync", full)


def not_synced(mp: pytest.MonkeyPatch) -> None:
    """The kill file is in its place; only the folder could not be synced after the rename."""

    def lost(_d: Any) -> None:
        raise OSError(errno.EIO, "io")

    mp.setattr(kill, "_fsync_dir", lost)


def no_row(mp: pytest.MonkeyPatch) -> None:
    """The database is there to be read and takes no row."""

    def lost(*_a: Any, **_k: Any) -> Any:
        raise OperationalError("lost", {}, Exception("lost"))

    mp.setattr(audit, "append", lost)


Fault = Callable[[pytest.MonkeyPatch], None]
CHANGED: list[tuple[Fault, str]] = [(no_space, NONE_THERE), (not_synced, "KILL_3_IN_FORCE")]  # the folder's time moves
FAULTS: list[tuple[Fault, str]] = [(read_only, NONE_THERE), (no_lock, NONE_THERE), *CHANGED]


def stop(w: World, *faults: Fault, **over: Any) -> Any:
    """He presses Stop while `faults` are there."""
    w.clock.advance(5)
    with pytest.MonkeyPatch.context() as mp:
        for f in faults:
            f(mp)
        r = w.control("kill", {**STOP, **over})
    assert r.status_code == 500 and r.json()["error"] == NOT_WRITTEN, r.text
    return r


def his_own_arming(w: World) -> None:
    r = w.arm(account_ref=REF, env="paper", expires_at=NIGHT.replace(hour=16, minute=0).isoformat())
    assert r.status_code == 200, r.text


def noted(w: World) -> None:
    assert take(w, arm_tonight(w), True).status_code == 200


def disarmed_by_the_kill(w: World) -> None:
    """One row, the owner's disarm as his Disarm writes it, with the cause beside the record."""
    (row,) = rows(w, "disarm")
    p = payload(row)
    assert (row.account_ref, row.actor, p["cause"], p["via"]) == (REF, "owner", NOT_WRITTEN, "access")
    assert contracts.errors("control", p["record"]) == []
    assert {k: p["record"][k] for k in ("type", "account_ref", "reason_code", "actor")} == {
        "type": "disarm", "account_ref": REF, "reason_code": "OWNER", "actor": "owner"}  # fmt: skip
    assert rows(w, "standing_revoke") == [] and rows(w, "kill") == []
    with w.state.session_factory() as s:
        assert audit.verify(s) == []


@pytest.mark.parametrize(("fault", "there"), FAULTS)
def test_a_kill_that_cannot_be_written_ends_the_yes(night: World, fault: Fault, there: str) -> None:
    assert auto(night)["granted"] is True
    r = stop(night, fault)
    assert codes(r) == [NOT_WRITTEN, there, YES_OVER] and "errors" not in r.json()
    disarmed_by_the_kill(night)
    assert auto(night)["granted"] is False
    a = ask(night)
    assert a.status_code == 422 and "GRANT_STOPPED" in codes(a) and rows(night, "arm") == []


@pytest.mark.parametrize(("fault", "there"), FAULTS)
@pytest.mark.parametrize("made", [arm_tonight, noted])
def test_a_kill_that_cannot_be_written_ends_tonights_arming_noted_or_not(
    night: World, made: Callable[[World], Any], fault: Fault, there: str
) -> None:
    made(night)
    r = stop(night, fault)
    assert codes(r) == [NOT_WRITTEN, there, YES_OVER, ARMING_OVER] and "errors" not in r.json()
    disarmed_by_the_kill(night)
    a = served(night)
    assert a["armed"] is False and a["record"]["type"] == "disarm" and auto(night)["granted"] is False


@pytest.mark.parametrize(("fault", "there"), FAULTS)
def test_a_kill_that_cannot_be_written_ends_his_own_arming(world: World, fault: Fault, there: str) -> None:
    """With no yes there is nothing to say of one."""
    w = t.setup(world)
    at(w, NIGHT)
    his_own_arming(w)
    assert codes(stop(w, fault)) == [NOT_WRITTEN, there, ARMING_OVER]
    disarmed_by_the_kill(w)
    assert served(w)["armed"] is False


def test_an_engines_kill_that_cannot_be_written_ends_it_all_too(night: World) -> None:
    noted(night)
    r = stop(night, no_space, state=1, scope="engine", engine="options_clone")
    assert codes(r) == [NOT_WRITTEN, NONE_THERE, YES_OVER, ARMING_OVER]
    disarmed_by_the_kill(night)


def test_a_former_accounts_yes_is_ended_with_a_row_of_its_own(night: World) -> None:
    with night.engine.begin() as c:
        c.execute(text("UPDATE audit SET account_ref='former-paper' WHERE action='standing_grant'"))
    his_own_arming(night)
    assert codes(stop(night, no_space)) == [NOT_WRITTEN, NONE_THERE, YES_OVER, ARMING_OVER]
    assert [r.account_ref for r in rows(night, "disarm")] == ["former-paper", REF]
    assert [payload(r)["record"]["account_ref"] for r in rows(night, "disarm")] == ["former-paper", REF]


def nothing_given(_w: World) -> None:
    pass


def an_arming_that_is_over(w: World) -> None:
    noted(w)
    revoked(w)
    at_ny(w, 16, 0)


def killed_after_the_take(w: World) -> None:
    noted(w)
    killed_and_cleared(w)


def revoked_before_the_take(w: World) -> None:
    arm_tonight(w)
    revoked(w)


@pytest.mark.parametrize(
    "before", [revoked, killed_and_cleared, an_arming_that_is_over, killed_after_the_take, revoked_before_the_take]
)
def test_with_nothing_left_to_end_the_disarm_is_written_and_nothing_said(
    night: World, before: Callable[[World], None]
) -> None:
    """The row is for an arm or a yes that is still on its way (`STOP_SINCE_REQUEST`)."""
    before(night)
    r = stop(night, no_space)
    assert codes(r) == [NOT_WRITTEN, NONE_THERE] and "errors" not in r.json()
    (row,) = rows(night, "disarm")
    assert row.account_ref == REF and payload(row)["cause"] == NOT_WRITTEN


def test_a_revoked_yes_leaves_the_noted_arming_to_be_ended(night: World) -> None:
    noted(night)
    revoked(night)
    assert codes(stop(night, no_space)) == [NOT_WRITTEN, NONE_THERE, ARMING_OVER]
    assert served(night)["armed"] is False and len(rows(night, "disarm")) == 1


def test_a_kill_that_is_refused_ends_nothing(night: World) -> None:
    noted(night)
    r = night.control("kill", {"state": 1, "scope": "engine", "engine": "nobody"})
    assert r.status_code == 422 and codes(r) == ["UNKNOWN_ENGINE"]
    assert auto(night)["granted"] is True and served(night)["armed"] is True and rows(night, "disarm") == []


# what became of them is read, never assumed
def test_with_no_row_and_nothing_changed_both_are_said_to_stand(night: World) -> None:
    noted(night)
    r = stop(night, read_only, no_row)
    assert codes(r) == [NOT_WRITTEN, NONE_THERE, YES_LEFT, ARMING_LEFT]
    said = r.json()["errors"]
    assert len(said) == 2 and all("Disarm" in x and "no kill" not in x for x in said)
    assert "standing yes" in said[0] and "arming" in said[1]
    assert auto(night)["granted"] is True and served(night)["armed"] is True and rows(night, "disarm") == []
    assert night.control("disarm", {"account_ref": REF}).status_code == 200
    assert auto(night)["granted"] is False and served(night)["armed"] is False


@pytest.mark.parametrize(("fault", "there"), CHANGED)
def test_with_no_row_the_change_of_the_kill_folder_ends_what_is_automatic(
    night: World, fault: Fault, there: str
) -> None:
    noted(night)
    assert codes(stop(night, fault, no_row)) == [NOT_WRITTEN, there, YES_OVER, ARMING_OVER]
    assert auto(night)["granted"] is False and served(night)["armed"] is False and rows(night, "disarm") == []


@pytest.mark.parametrize(("fault", "there"), FAULTS)
def test_with_no_row_his_own_arming_goes_on_and_the_answer_says_so(world: World, fault: Fault, there: str) -> None:
    w = t.setup(world)
    at(w, NIGHT)
    his_own_arming(w)
    r = stop(w, fault, no_row)
    assert codes(r) == [NOT_WRITTEN, there, ARMING_LEFT] and len(r.json()["errors"]) == 1
    assert served(w)["armed"] is True


def test_a_row_that_does_not_end_the_arming_is_not_taken_for_its_end(
    night: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted(night)
    real = audit.append

    def elsewhere(s: Any, **k: Any) -> Any:
        return real(s, **{**k, "account_ref": "other-main"})

    monkeypatch.setattr(audit, "append", elsewhere)
    assert codes(stop(night, read_only)) == [NOT_WRITTEN, NONE_THERE, YES_LEFT, ARMING_LEFT]


def test_with_the_database_gone_nothing_is_said_to_have_ended(night: World) -> None:
    noted(night)

    def gone(*_a: Any) -> None:
        raise OperationalError("gone", {}, Exception("gone"))

    event.listen(night.engine, "before_cursor_execute", gone)
    try:
        r = stop(night, no_space)
    finally:
        event.remove(night.engine, "before_cursor_execute", gone)
    assert codes(r) == [NOT_WRITTEN, NONE_THERE, YES_LEFT, ARMING_LEFT] and len(r.json()["errors"]) == 2


def test_a_database_that_is_back_for_the_second_look_is_believed(night: World) -> None:
    """The first look failed, so nothing was written and nothing known; the second one finds both standing."""
    noted(night)
    assert codes(broken_once(night, read_only)) == [NOT_WRITTEN, NONE_THERE, YES_LEFT, ARMING_LEFT]


def broken_once(w: World, *faults: Fault, first: int = 1, last: int = 1) -> Any:
    """He presses Stop, and the database fails for the statements `first` to `last` of the request."""
    n = [0]

    def some(*_a: Any) -> None:
        n[0] += 1
        if first <= n[0] <= last:
            raise OperationalError("gone", {}, Exception("gone"))

    event.listen(w.engine, "before_cursor_execute", some)
    try:
        return stop(w, *faults)
    finally:
        event.remove(w.engine, "before_cursor_execute", some)


def test_a_first_look_that_failed_and_nothing_there_now_is_silent(night: World) -> None:
    """The second look says by the rows that there was none: then it is known."""
    revoked(night)
    assert codes(broken_once(night, read_only)) == [NOT_WRITTEN, NONE_THERE]
    assert rows(night, "disarm") == []


@pytest.mark.parametrize(("fault", "there"), CHANGED)
def test_a_first_look_that_failed_is_made_good_by_the_second(night: World, fault: Fault, there: str) -> None:
    """No row, but the change of the folder ended both: they were there by the rows, and the state says they are not."""
    noted(night)
    assert codes(broken_once(night, fault)) == [NOT_WRITTEN, there, YES_OVER, ARMING_OVER]
    assert rows(night, "disarm") == [] and served(night)["armed"] is False


def test_with_both_looks_failed_it_is_not_known_and_said_so(night: World) -> None:
    revoked(night)
    assert codes(broken_once(night, read_only, last=9999)) == [NOT_WRITTEN, NONE_THERE, YES_LEFT, ARMING_LEFT]


def unlistable(mp: pytest.MonkeyPatch) -> None:
    """The folder can be neither listed nor written; its time can still be read."""
    read_only(mp)
    mp.setattr(KillFiles, "_stray", lambda _self: True)


def timeless(mp: pytest.MonkeyPatch) -> None:
    """The folder's time cannot be read, the files can."""
    read_only(mp)
    mp.setattr(standing_yes, "folder_time", lambda _state: None)


@pytest.mark.parametrize(("fault", "there"), [(unlistable, "KILL_UNREADABLE"), (timeless, NONE_THERE)])
def test_with_no_row_a_folder_that_cannot_be_read_only_hides_what_is_automatic(
    night: World, fault: Fault, there: str
) -> None:
    noted(night)
    assert codes(stop(night, fault, no_row)) == [NOT_WRITTEN, there, YES_LEFT, ARMING_LEFT]
    assert served(night)["armed"] is True and auto(night)["granted"] is True  # the folder is back, and so are they


def test_with_no_row_one_engines_file_that_cannot_be_read_only_hides_it_too(night: World) -> None:
    noted(night)
    d = night.runtime.control_dir
    kept = d.stat()
    (d / "options_clone").write_text("{")
    os.utime(d, ns=(kept.st_atime_ns, kept.st_mtime_ns))
    assert served(night)["armed"] is False
    assert codes(stop(night, read_only, no_row)) == [NOT_WRITTEN, NONE_THERE, YES_LEFT, ARMING_LEFT]
    (d / "options_clone").unlink()
    os.utime(d, ns=(kept.st_atime_ns, kept.st_mtime_ns))
    assert served(night)["armed"] is True


@pytest.mark.parametrize(("fault", "there"), [(unlistable, "KILL_UNREADABLE"), (timeless, NONE_THERE)])
def test_with_the_row_a_folder_that_cannot_be_read_is_no_matter(night: World, fault: Fault, there: str) -> None:
    noted(night)
    assert codes(stop(night, fault)) == [NOT_WRITTEN, there, YES_OVER, ARMING_OVER]
    assert served(night)["armed"] is False and auto(night)["granted"] is False


@pytest.mark.parametrize("nth", [1, 2])
def test_two_accounts_are_disarmed_both_or_neither(night: World, nth: int) -> None:
    with night.engine.begin() as c:
        c.execute(text("UPDATE audit SET account_ref='former-paper' WHERE action='standing_grant'"))
    his_own_arming(night)
    real, n = audit.append, [0]

    def lost(mp: pytest.MonkeyPatch) -> None:
        def some(*a: Any, **k: Any) -> Any:
            n[0] += 1
            if n[0] == nth:
                raise OperationalError("lost", {}, Exception("lost"))
            return real(*a, **k)

        mp.setattr(audit, "append", some)

    assert codes(stop(night, read_only, lost)) == [NOT_WRITTEN, NONE_THERE, YES_LEFT, ARMING_LEFT]
    assert n[0] == nth and rows(night, "disarm") == [] and served(night)["armed"] is True


def test_the_kill_is_read_after_the_disarm(night: World) -> None:
    """A kill of the host's that comes while the disarm is written is in the answer."""
    real = control.disarm_row

    def meanwhile(mp: pytest.MonkeyPatch) -> None:
        def row(*a: Any) -> Any:
            rec = {"schema": "quantdesk/control@1", "type": "kill", "state": 2, "scope": "root", "engine": None,
                   "actor": "host", "reason_code": "HOST", "ts": night.clock.t.isoformat()}  # fmt: skip
            assert contracts.errors("control", rec) == []
            (night.runtime.control_dir / "ROOT").write_text(json.dumps(rec))
            return real(*a)

        mp.setattr(control, "disarm_row", row)

    assert codes(stop(night, read_only, meanwhile))[:2] == [NOT_WRITTEN, "KILL_2_IN_FORCE"]


def test_an_arming_of_an_older_yes_is_not_said_to_have_been_there(night: World) -> None:
    """A newer yes has ended the arming whose take was not noted; only the yes is left to end."""
    arm_tonight(night)
    said_again(night)
    assert served(night)["armed"] is False
    assert codes(stop(night, read_only)) == [NOT_WRITTEN, NONE_THERE, YES_OVER]


def test_a_disarm_that_failed_is_a_critical_line_in_the_log(night: World, caplog: pytest.LogCaptureFixture) -> None:
    def said() -> list[int]:
        return [r.levelno for r in caplog.records if "not_disarmed_after_failed_kill" in str(vars(r))]

    noted(night)
    with caplog.at_level(logging.DEBUG):
        stop(night, read_only, no_row)
        assert said() == [logging.CRITICAL]
        stop(night, read_only)
        assert said() == [logging.CRITICAL]


def second_look_fails(mp: pytest.MonkeyPatch) -> None:
    def gone(*_a: Any) -> Any:
        raise OperationalError("gone", {}, Exception("gone"))

    mp.setattr(standing, "standing_grant", gone)
    mp.setattr(control, "arm_state", gone)


def test_a_second_look_that_fails_says_nothing_of_what_was_not_there(night: World) -> None:
    revoked(night)
    assert codes(stop(night, no_space, second_look_fails)) == [NOT_WRITTEN, NONE_THERE]


def test_a_second_look_that_fails_does_not_say_ended_of_what_was_there(night: World) -> None:
    noted(night)
    assert codes(stop(night, no_space, second_look_fails)) == [NOT_WRITTEN, NONE_THERE, YES_LEFT, ARMING_LEFT]
    disarmed_by_the_kill(night)


# which kill is in force after it
def older(state: int, **where: str) -> Callable[[World], None]:
    def go(w: World) -> None:
        body = {"state": state, "scope": "root", **where}
        assert w.control("kill", body).status_code == 200

    return go


def damaged(w: World) -> None:
    (w.runtime.control_dir / "ROOT").write_text("{")


def a_stray_name(w: World) -> None:
    (w.runtime.control_dir / "halt").touch()


def two_and_a_stray_name(w: World) -> None:
    older(2)(w)
    a_stray_name(w)


def folder_gone(w: World) -> None:
    w.runtime.control_dir.rmdir()
    w.runtime.control_dir.write_text("a file where the folder should be")


ENGINE = {"scope": "engine", "engine": "options_clone"}
OTHER = {"scope": "engine", "engine": "gap_hunter"}


@pytest.mark.parametrize("db", [(), (no_row,)], ids=["row", "no row"])
@pytest.mark.parametrize(
    ("before", "asked", "fault", "there"),
    [
        (nothing_given, {}, no_space, NONE_THERE),
        (nothing_given, {}, not_synced, "KILL_3_IN_FORCE"),
        (nothing_given, {"state": 1}, not_synced, "KILL_1_IN_FORCE"),
        (older(1), {}, no_space, "KILL_1_IN_FORCE"),
        (older(1), {}, not_synced, "KILL_3_IN_FORCE"),
        (older(2), {}, no_space, "KILL_2_IN_FORCE"),
        (older(1), {**ENGINE, "state": 2}, no_space, "KILL_1_IN_FORCE"),  # the whole desk's covers the engine
        (older(1, **ENGINE), {**ENGINE, "state": 2}, no_space, "KILL_1_IN_FORCE"),
        (older(1, **OTHER), {**ENGINE, "state": 2}, no_space, NONE_THERE),
        (older(1, **OTHER), {}, no_space, NONE_THERE),  # one engine's kill does not stop the desk
        (damaged, {}, no_space, "KILL_UNREADABLE"),
        (a_stray_name, {}, no_space, "KILL_UNREADABLE"),
        (two_and_a_stray_name, {}, no_space, "KILL_2_IN_FORCE"),
        (folder_gone, {}, no_space, "KILL_UNREADABLE"),
    ],
)
def test_the_answer_says_which_kill_is_in_force_after_a_failed_one(
    world: World, before: Callable[[World], None], asked: dict[str, Any], fault: Fault, there: str, db: tuple[Fault]
) -> None:
    w = t.setup(world)
    before(w)
    assert codes(stop(w, fault, *db, **asked)) == [NOT_WRITTEN, there]


def test_a_reading_that_breaks_is_no_reading(night: World) -> None:
    def broken(mp: pytest.MonkeyPatch) -> None:
        def no(_self: Any) -> Any:
            raise RuntimeError("no")

        mp.setattr(KillFiles, "read", no)

    assert "KILL_UNREADABLE" in codes(stop(night, no_space, broken))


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


def waiting(w: World, n: int) -> None:
    """Until `n` wait for the audit chain's lock."""
    q = text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
    for _ in range(200):
        with w.engine.connect() as c:
            queue = int(c.execute(q).scalar_one())
        if queue == n:
            return
        time.sleep(0.05)
    raise AssertionError(f"not {n} waiting")


@pytest.mark.postgres
def test_the_nightly_request_is_ahead_of_the_owners_arm_in_the_queue(night: World) -> None:
    """Both wait for the lock, the nightly request first: his second look comes after its row, not before."""
    if night.engine.dialect.name != "postgresql":
        pytest.skip("two writers at once are Postgres's")
    before = t.counter(night)
    got: dict[str, Any] = {}
    nightly = threading.Thread(target=lambda: got.update(auto=ask(night)))
    owner = threading.Thread(target=lambda: got.update(owner=night.arm(account_ref=REF, env="paper")))
    with night.engine.connect() as c:
        c.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": zlib.crc32(b"audit") - 2**31})
        try:
            nightly.start()
            waiting(night, 1)
            owner.start()
            waiting(night, 2)
        finally:
            c.rollback()
    nightly.join(60)
    owner.join(60)
    assert got["auto"].status_code == 200, got["auto"].text
    refused_as_armed(night, got["owner"], before)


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


# ---- an arm or a yes that he sent before a stop, and that is held up until after it ----------------------------------
SINCE = "STOP_SINCE_REQUEST"


def arm_now(w: World) -> Any:
    return w.arm(account_ref=REF, env="paper", expires_at=NIGHT.replace(hour=16, minute=0).isoformat())


ASKS = {"arm": arm_now, "yes": t.grant}


def failed_kill(w: World) -> None:
    with pytest.MonkeyPatch.context() as mp:
        read_only(mp)
        r = w.control("kill", STOP)
    assert r.status_code == 500 and codes(r)[0] == NOT_WRITTEN, r.text


def without_a_yes(w: World) -> None:
    revoked(w)
    w.clock.advance(1)


def held_up(
    w: World, send: Callable[[World], Any], meanwhile: Callable[[World], None], at_step: str = "_consume_step_up"
) -> Any:
    """`send`'s request has looked once and is held at `at_step`; `meanwhile` is done and answered; then the request
    goes on."""
    real = getattr(control, at_step)
    done: list[bool] = []

    def slow(*a: Any) -> Any:
        if not done:
            done.append(True)
            if w.engine.dialect.name == "sqlite":  # what it read there is one snapshot, and no row can follow another's
                next(x for x in a if isinstance(x, Session)).rollback()
            meanwhile(w)
        return real(*a)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(control, at_step, slow)
        r = send(w)
    assert done
    return r


def refused_as_stopped(w: World, r: Any, spent: int, kind: str) -> None:
    error, refusal, row = {"arm": ("ARM_REFUSED", "arm_refused", "arm"),
                           "yes": ("GRANT_REFUSED", "grant_refused", "standing_grant")}[kind]  # fmt: skip
    assert r.status_code == 422 and r.json()["error"] == error and codes(r) == [SINCE], r.text
    assert [payload(x)["codes"] for x in rows(w, refusal)] == [[SINCE]]
    assert t.counter(w) == spent  # the code is not spent
    assert [x for x in rows(w, row) if x.ts >= iso_utc(NIGHT)] == []
    assert served(w)["armed"] is False and auto(w)["granted"] is False
    with w.state.session_factory() as s:
        assert audit.verify(s) == []


HELD = [owner_disarmed, service_disarmed, killed, host_killed, host_killed_and_cleared, failed_kill]


@pytest.mark.parametrize("before", [nothing_given, without_a_yes], ids=["yes", "no yes"])
@pytest.mark.parametrize("stopped", HELD)
def test_an_arm_held_up_while_he_stops_does_not_go_into_force_after_it(
    night: World, stopped: Callable[[World], None], before: Callable[[World], None]
) -> None:
    before(night)
    spent = t.counter(night)
    refused_as_stopped(night, held_up(night, arm_now, stopped), spent, "arm")


@pytest.mark.parametrize("stopped", [*HELD, revoked])
def test_a_yes_held_up_while_he_stops_does_not_stand_after_it(night: World, stopped: Callable[[World], None]) -> None:
    without_a_yes(night)
    spent = t.counter(night)
    refused_as_stopped(night, held_up(night, t.grant, stopped), spent, "yes")


@pytest.mark.parametrize("stopped", [owner_disarmed, failed_kill])
def test_the_code_of_the_arm_that_was_refused_arms_when_he_asks_again(
    night: World, stopped: Callable[[World], None]
) -> None:
    code = night.code()
    assert codes(held_up(night, arm_now, stopped)) == [SINCE]
    r = night.arm(code, account_ref=REF, env="paper")
    assert r.status_code == 200 and served(night)["armed"] is True


@pytest.mark.parametrize("kind", ["arm", "yes"])
def test_the_first_look_is_the_first_thing_a_request_does(night: World, kind: str) -> None:
    """Held while its code is checked, before a word of it is judged: the stop then is a stop since."""
    without_a_yes(night)
    spent = t.counter(night)
    r = held_up(night, ASKS[kind], owner_disarmed, "_verify_step_up")
    refused_as_stopped(night, r, spent, kind)


def killed_and_cleared_with_the_folders_time_put_back(w: World) -> None:
    """Only the rows tell of it."""
    kept = w.runtime.control_dir.stat()
    killed(w)
    (w.runtime.control_dir / "ROOT").unlink()
    os.utime(w.runtime.control_dir, ns=(kept.st_atime_ns, kept.st_mtime_ns))


@pytest.mark.parametrize("kind", ["arm", "yes"])
def test_the_row_of_a_kill_refuses_it_whatever_the_folder_says(night: World, kind: str) -> None:
    without_a_yes(night)
    spent = t.counter(night)
    r = held_up(night, ASKS[kind], killed_and_cleared_with_the_folders_time_put_back)
    refused_as_stopped(night, r, spent, kind)


def test_a_kill_there_at_the_second_look_refuses_the_arm_whatever_the_folders_time_says(night: World) -> None:
    without_a_yes(night)
    kept = night.runtime.control_dir.stat()

    def no_trace(w: World) -> None:
        host_killed(w)
        os.utime(w.runtime.control_dir, ns=(kept.st_atime_ns, kept.st_mtime_ns))

    spent = t.counter(night)
    refused_as_stopped(night, held_up(night, arm_now, no_trace), spent, "arm")


def test_a_folder_whose_time_cannot_be_read_at_the_second_look_refuses_the_arm(
    night: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def lost(_w: World) -> None:
        monkeypatch.setattr(standing_yes, "folder_time", lambda _state: None)

    r = held_up(night, arm_now, lost)
    monkeypatch.undo()
    assert codes(r) == [SINCE] and rows(night, "arm") == []


def other_account_disarmed(w: World) -> None:
    with w.state.session_factory() as s:
        audit.append(s, now=w.clock.t, actor="owner", action="disarm", payload={"record": {}}, account_ref="other-main")
        s.commit()


@pytest.mark.parametrize("meanwhile", [nothing_given, other_account_disarmed, revoked])
def test_an_arm_with_no_stop_of_its_own_in_between_is_accepted(
    night: World, meanwhile: Callable[[World], None]
) -> None:
    """A stop before he asked is no matter either, nor a revoke: that is about the yes."""
    owner_disarmed(night)
    assert held_up(night, arm_now, meanwhile).status_code == 200
    assert served(night)["armed"] is True and rows(night, "arm_refused") == []


@pytest.mark.parametrize("meanwhile", [nothing_given, other_account_disarmed])
def test_a_yes_with_no_stop_of_its_own_in_between_is_accepted(night: World, meanwhile: Callable[[World], None]) -> None:
    owner_disarmed(night)
    without_a_yes(night)
    assert held_up(night, t.grant, meanwhile).status_code == 200
    assert auto(night)["granted"] is True and rows(night, "grant_refused") == []


def in_turn(w: World, *sent: tuple[str, Callable[[World], Any]]) -> dict[str, Any]:
    """The requests wait for the audit chain's lock in this order, and then it is given back."""
    if w.engine.dialect.name != "postgresql":
        pytest.skip("two writers at once are Postgres's")
    got: dict[str, Any] = {}

    def one(name: str, send: Callable[[World], Any]) -> threading.Thread:
        return threading.Thread(target=lambda: got.update({name: send(w)}))

    threads = [one(*x) for x in sent]
    with w.engine.connect() as c:
        c.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": zlib.crc32(b"audit") - 2**31})
        try:
            for n, th in enumerate(threads, 1):
                th.start()
                waiting(w, n)
        finally:
            c.rollback()
    for th in threads:
        th.join(60)
    assert len(got) == len(sent)
    return got


def _stop(action: str, body: dict[str, Any]) -> Callable[[World], Any]:
    return lambda w: w.control(action, body)


ROWED = {"disarm": _stop("disarm", {"account_ref": REF}), "failed": _stop("kill", STOP), "revoke": t.revoke}


@pytest.mark.postgres
@pytest.mark.parametrize("ahead", ["stop", "ask"])
@pytest.mark.parametrize(
    ("kind", "how"), [("arm", "disarm"), ("arm", "failed"), ("yes", "disarm"), ("yes", "failed"), ("yes", "revoke")]
)
def test_in_the_queue_nothing_he_asked_for_outlives_his_stop(
    night: World, monkeypatch: pytest.MonkeyPatch, kind: str, how: str, ahead: str
) -> None:
    """With no yes before it. Stop first: the request behind it is refused. The request first: his stop ends it, and a
    kill that failed says that it was there, since it looked only when its turn had come."""
    without_a_yes(night)
    spent = t.counter(night)
    read_only(monkeypatch)
    both = [("stop", ROWED[how]), ("ask", ASKS[kind])]
    got = in_turn(night, *(both if ahead == "stop" else both[::-1]))
    monkeypatch.undo()
    assert got["stop"].status_code == (500 if how == "failed" else 200), got["stop"].text
    if ahead == "stop":
        refused_as_stopped(night, got["ask"], spent, kind)
    else:
        assert got["ask"].status_code == 200, got["ask"].text
        assert served(night)["armed"] is False and auto(night)["granted"] is False
    if how == "failed":
        over = {"arm": ARMING_OVER, "yes": YES_OVER}[kind]
        assert codes(got["stop"]) == [NOT_WRITTEN, NONE_THERE, *([over] if ahead == "ask" else [])]


@pytest.mark.postgres
@pytest.mark.parametrize("kind", ["arm", "yes"])
def test_in_the_queue_a_written_kill_refuses_the_request_ahead_of_its_row(night: World, kind: str) -> None:
    """The kill file is there at once, its row only in its turn: the request ahead of that row sees the file."""
    without_a_yes(night)
    spent = t.counter(night)
    got = in_turn(night, ("ask", ASKS[kind]), ("stop", _stop("kill", STOP)))
    assert got["stop"].status_code == 200, got["stop"].text
    refused_as_stopped(night, got["ask"], spent, kind)


@pytest.mark.postgres
@pytest.mark.parametrize("kind", ["arm", "yes"])
def test_in_the_queue_a_request_behind_a_written_kill_is_refused_at_its_first_look(night: World, kind: str) -> None:
    without_a_yes(night)
    got = in_turn(night, ("stop", _stop("kill", STOP)), ("ask", ASKS[kind]))
    assert got["stop"].status_code == 200 and codes(got["ask"]) == ["KILL_IN_FORCE"]
    assert served(night)["armed"] is False and auto(night)["granted"] is False


# ---- a clear that he sent before a stop, and that is held up until after it ------------------------------------------
CLEARS: dict[str, dict[str, Any]] = {"clear": {"reason_code": "DONE"}, "lower": {"reason_code": "DONE", "lower_to": 1}}
SPENT = "STEP_UP_SPENT"
both_clears = pytest.mark.parametrize("kind", CLEARS)


def clear(w: World, kind: str, code: str = "") -> Any:
    return w.control("kill_clear", {"scope": "root", **CLEARS[kind]}, code=code)


def kill_files(w: World) -> dict[str, str]:
    return {p.name: p.read_text() for p in w.runtime.control_dir.iterdir() if not p.name.startswith(".")}


def under_a_kill(w: World) -> None:
    """A kill 2 for the whole desk and a code that no one has used: what he then sends would clear it."""
    older(2)(w)
    w.clock.advance(31)


class Held:
    """A clear that is held up at one place while `stopped` is done and answered."""

    def __init__(self, w: World, kind: str, stopped: Callable[[World], None], where: str) -> None:
        self.w, self.spent, self.code = w, t.counter(w), w.code()
        self.after_the_stop: dict[str, str] = {}

        def stop(x: World) -> None:
            stopped(x)
            self.after_the_stop = kill_files(x)

        send: Callable[[World], Any] = lambda x: clear(x, kind, self.code)  # noqa: E731
        self.r = after_the_commit(w, send, stop) if where == "commit" else held_up(w, send, stop, where)

    def refused(self, *, code_spent: bool) -> None:
        w, r = self.w, self.r
        assert (
            r.status_code == 422 and r.json()["error"] == "KILL_CLEAR_REFUSED" and kill_files(w) == self.after_the_stop
        )
        want = [SINCE, SPENT] if code_spent else [SINCE]
        assert codes(r) == want and [payload(x)["codes"] for x in rows(w, "kill_clear_refused")] == [want]
        assert len(rows(w, "step_up_used")) == code_spent and (t.counter(w) != self.spent) == code_spent
        with w.state.session_factory() as s:
            assert audit.verify(s) == []


def after_the_commit(w: World, send: Callable[[World], Any], meanwhile: Callable[[World], None]) -> Any:
    """`send`'s clear has spent its code, and `meanwhile` is done and answered before the kill file is touched."""
    real, commit = audit.append, Session.commit
    step: list[str] = []

    def noted(s: Session, **k: Any) -> Any:
        if k["action"] == "step_up_used":
            step.append("used")
        return real(s, **k)

    def committed(s: Session) -> None:
        commit(s)
        if step == ["used"]:
            step.append("stopped")
            meanwhile(w)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(audit, "append", noted)
        mp.setattr(Session, "commit", committed)
        r = send(w)
    assert step == ["used", "stopped"]
    return r


def killed_with_the_folders_time_put_back(w: World) -> None:
    """Only the row tells of it."""
    kept = w.runtime.control_dir.stat()
    older(3)(w)
    os.utime(w.runtime.control_dir, ns=(kept.st_atime_ns, kept.st_mtime_ns))


def audit_error(mp: pytest.MonkeyPatch) -> None:
    def lost(*_a: Any, **_k: Any) -> Any:
        raise audit.AuditError("lost")

    mp.setattr(audit, "append", lost)


def lower_stop(w: World) -> None:
    """He stops with less than what is in force: refused, and it was his last word all the same."""
    r = w.control("kill", {"state": 1, "scope": "root"})
    assert r.status_code == 409 and codes(r) == ["KILL_WOULD_LOWER"], r.text


def lower_stop_that_core_refuses(w: World) -> None:
    """The higher kill came between the api's look at the file and core's."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(control, "_file_state", lambda _kf, _scope: (None, False))
        lower_stop(w)


STOPPED = {
    "lower stop": lower_stop, "lower stop that core refuses": lower_stop_that_core_refuses,
    "kill 3": older(3), "the same kill again": older(2), "kill of an engine": older(3, **ENGINE),
    "host kill": host_killed, "host kill and clear": host_killed_and_cleared,
    "kill with the folder's time put back": killed_with_the_folders_time_put_back, "failed kill": failed_kill,
    "disarm": owner_disarmed, "a service's disarm": service_disarmed, "another account's disarm": other_account_disarmed,
}  # fmt: skip


@both_clears
@pytest.mark.parametrize("how", STOPPED)
def test_a_clear_held_up_while_he_stops_takes_nothing_of_the_stop_away(night: World, how: str, kind: str) -> None:
    under_a_kill(night)
    Held(night, kind, STOPPED[how], "_consume_step_up").refused(code_spent=False)


@both_clears
def test_a_clear_held_up_while_another_clears_leaves_what_that_one_left(night: World, kind: str) -> None:
    """Two windows, two codes that are both good: the one held up has the later code."""
    under_a_kill(night)
    first = night.code()
    night.clock.advance(30)

    spent: list[int] = []

    def cleared(w: World) -> None:
        assert clear(w, "lower", first).status_code == 200
        spent.append(t.counter(w))

    r = held_up(night, lambda w: clear(w, kind), cleared)
    assert r.status_code == 422 and codes(r) == [SINCE], r.text
    assert json.loads(kill_files(night)["ROOT"])["state"] == 1 and [t.counter(night)] == spent


@both_clears
def test_the_first_look_is_the_first_thing_a_clear_does(night: World, kind: str) -> None:
    under_a_kill(night)
    Held(night, kind, older(3), "_verify_step_up").refused(code_spent=False)


@both_clears
@pytest.mark.parametrize("how", [
    "kill 3", "the same kill again", "kill of an engine", "host kill", "failed kill", "disarm", "lower stop",
    "lower stop that core refuses", "kill with the folder's time put back",
])  # fmt: skip
def test_a_kill_between_the_spent_code_and_the_clear_stays(night: World, how: str, kind: str) -> None:
    under_a_kill(night)
    held = Held(night, kind, STOPPED[how], "commit")
    held.refused(code_spent=True)
    again = clear(night, kind, held.code)
    assert again.status_code == 403 and codes(again) == ["STEP_UP_REUSED"]
    night.clock.advance(31)
    assert clear(night, kind).status_code == 200  # the kill he has now seen


def the_database_lets_it_wait(
    w: World, mp: pytest.MonkeyPatch, seconds: float, *stops: Callable[[World], None]
) -> None:
    """The first question a request asks the database has its answer only `seconds` later; `stops` are answered
    meanwhile. A stop needs no database for its file, and asks for the head itself: that one does not wait."""
    real, waited = audit.head, [False]

    def head(s: Session) -> Any:
        if not waited[0]:
            waited[0] = True
            for stopped in stops:
                stopped(w)
            w.clock.advance(seconds)
        return real(s)

    mp.setattr(audit, "head", head)


@both_clears
@pytest.mark.parametrize("seconds", [1, 45, 600])
def test_a_stop_set_while_a_clear_waits_for_the_database_stays(night: World, kind: str, seconds: float) -> None:
    under_a_kill(night)
    code = night.code()
    with pytest.MonkeyPatch.context() as mp:
        the_database_lets_it_wait(night, mp, seconds, older(3))
        r = clear(night, kind, code)
    assert r.status_code in (403, 422), r.text
    assert json.loads(kill_files(night)["ROOT"])["state"] == 3 and rows(night, "kill_clear") == []


@both_clears
def test_a_clear_that_waited_past_its_codes_time_is_refused(night: World, kind: str) -> None:
    """No stop meanwhile: the code is judged by the time at which the request could look, as an arm's and a yes's are."""
    under_a_kill(night)
    before, code = kill_files(night), night.code()
    with pytest.MonkeyPatch.context() as mp:
        the_database_lets_it_wait(night, mp, 600)
        r = clear(night, kind, code)
    assert r.status_code == 403 and codes(r) == ["STEP_UP_INVALID"] and kill_files(night) == before


@both_clears
def test_a_clear_that_waited_a_moment_with_no_stop_meanwhile_clears(night: World, kind: str) -> None:
    under_a_kill(night)
    code = night.code()
    with pytest.MonkeyPatch.context() as mp:
        the_database_lets_it_wait(night, mp, 1)
        assert clear(night, kind, code).status_code == 200


@pytest.mark.parametrize(("kind", "now"), [("clear", NONE_THERE), ("lower", "KILL_1_IN_FORCE")])
def test_a_clear_that_failed_after_the_file_was_changed_says_what_is_in_force(
    night: World, kind: str, now: str
) -> None:
    """The change is made and its last write to the disk fails: the answer is a failure, and the kill is gone."""
    under_a_kill(night)
    with pytest.MonkeyPatch.context() as mp:
        not_synced(mp)
        r = clear(night, kind)
    assert r.status_code == 500 and codes(r)[1:] == [SPENT, now], r.text
    assert (night.runtime.control_dir / "ROOT").exists() is (kind == "lower")


def a_moment_later(stopped: Callable[[World], None]) -> Callable[[World], None]:
    def go(w: World) -> None:
        w.clock.advance(0.001)
        stopped(w)

    return go


def and_an_older_request_has_its_row_last(stopped: Callable[[World], None]) -> Callable[[World], None]:
    """The newest row of the chain is dated before the stop: its request began earlier and was slow."""

    def go(w: World) -> None:
        began = w.state.now()
        stopped(w)
        with w.state.session_factory() as s:
            audit.append(s, now=began, actor="x", action="grant_refused", payload={"codes": []}, account_ref=REF)
            s.commit()

    return go


WAITED_FOR = [
    *(pytest.param("arm", x, id=f"arm-{x.__name__}") for x in (owner_disarmed, service_disarmed, failed_kill)),
    *(pytest.param("yes", x, id=f"yes-{x.__name__}") for x in (owner_disarmed, service_disarmed, failed_kill, revoked)),
]


@pytest.mark.parametrize("seconds", [0, 1, 20])
@pytest.mark.parametrize(("kind", "stopped"), WAITED_FOR)
def test_a_stop_answered_while_an_arm_or_a_yes_waits_for_the_database_holds(
    night: World, kind: str, stopped: Callable[[World], None], seconds: float
) -> None:
    """He pressed Arm (or gave the yes), saw nothing happen, and pressed Disarm: off is his last word."""
    without_a_yes(night)
    spent = t.counter(night)
    with pytest.MonkeyPatch.context() as mp:
        the_database_lets_it_wait(night, mp, seconds, a_moment_later(stopped))
        r = ASKS[kind](night)
    refused_as_stopped(night, r, spent, kind)


@pytest.mark.parametrize(("kind", "stopped"), WAITED_FOR)
def test_a_stop_answered_during_that_wait_holds_also_when_an_older_row_comes_after_it(
    night: World, kind: str, stopped: Callable[[World], None]
) -> None:
    without_a_yes(night)
    before = len(rows(night, "grant_refused"))
    with pytest.MonkeyPatch.context() as mp:
        the_database_lets_it_wait(night, mp, 1, a_moment_later(and_an_older_request_has_its_row_last(stopped)))
        r = ASKS[kind](night)
    assert r.status_code == 422 and codes(r) == [SINCE], r.text
    assert served(night)["armed"] is False and auto(night)["granted"] is False
    assert len(rows(night, "grant_refused")) == before + (2 if kind == "yes" else 1)


@pytest.mark.parametrize("kind", ["arm", "yes"])
def test_an_arm_or_a_yes_that_waited_with_no_stop_meanwhile_goes_into_force(night: World, kind: str) -> None:
    without_a_yes(night)
    owner_disarmed(night)  # his disarm of before: not one since
    night.clock.advance(0.001)
    with pytest.MonkeyPatch.context() as mp:
        the_database_lets_it_wait(night, mp, 1)
        assert ASKS[kind](night).status_code == 200


@both_clears
def test_a_disarm_answered_while_a_clear_waits_for_the_database_keeps_the_kill(night: World, kind: str) -> None:
    under_a_kill(night)
    before, code = kill_files(night), night.code()
    with pytest.MonkeyPatch.context() as mp:
        the_database_lets_it_wait(night, mp, 1, a_moment_later(owner_disarmed))
        r = clear(night, kind, code)
    assert r.status_code == 422 and codes(r) == [SINCE] and kill_files(night) == before


def test_a_clear_of_one_engine_that_failed_says_what_is_in_force_for_that_engine(night: World) -> None:
    """Only that engine is stopped, not the desk: the answer is about the engine he named."""
    older(2, **ENGINE)(night)
    night.clock.advance(31)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(KillFiles, "clear", lambda *_a, **_k: (_ for _ in ()).throw(OSError(errno.EIO, "io")))
        r = night.control("kill_clear", {"reason_code": "OWNER", **ENGINE}, code=night.code())
    assert r.status_code == 500 and codes(r)[1:] == [SPENT, "KILL_2_IN_FORCE"], r.text


def test_the_code_of_the_clear_that_was_refused_clears_when_he_asks_again(night: World) -> None:
    under_a_kill(night)
    held = Held(night, "clear", older(3), "_consume_step_up")
    held.refused(code_spent=False)
    assert clear(night, "clear", held.code).status_code == 200 and kill_files(night) == {}


@both_clears
@pytest.mark.parametrize(("where", "code_spent"), [("_consume_step_up", False), ("commit", True)])
def test_a_clear_is_refused_when_the_folders_time_can_no_longer_be_read(
    night: World, monkeypatch: pytest.MonkeyPatch, kind: str, where: str, code_spent: bool
) -> None:
    def lost(_w: World) -> None:
        monkeypatch.setattr(standing_yes, "folder_time", lambda _state: None)

    under_a_kill(night)
    Held(night, kind, lost, where).refused(code_spent=code_spent)


def test_a_clear_is_refused_when_the_folders_time_could_never_be_read(
    night: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    under_a_kill(night)
    before = kill_files(night)
    monkeypatch.setattr(standing_yes, "folder_time", lambda _state: None)
    r = clear(night, "clear")
    assert r.status_code == 422 and codes(r) == [SINCE] and kill_files(night) == before


def test_with_the_kill_folder_gone_nothing_is_cleared_and_a_new_kill_opens_the_way(night: World) -> None:
    under_a_kill(night)
    folder = night.runtime.control_dir
    folder.rename(folder.with_name("away"))
    assert codes(clear(night, "clear")) == [SINCE] and not folder.exists()
    older(3)(night)
    assert clear(night, "clear").status_code == 200 and kill_files(night) == {}


@both_clears
@pytest.mark.parametrize("lost", [no_row, audit_error])
def test_a_refusal_after_the_code_was_spent_is_said_also_when_it_takes_no_row(
    night: World, caplog: pytest.LogCaptureFixture, kind: str, lost: Fault
) -> None:
    under_a_kill(night)
    before = len(rows(night, "kill_clear_refused"))
    with pytest.MonkeyPatch.context() as mp:

        def stop(w: World) -> None:
            older(3)(w)
            lost(mp)

        r = after_the_commit(night, lambda w: clear(w, kind), stop)
    assert r.status_code == 422 and codes(r) == [SINCE, SPENT], r.text
    assert json.loads(kill_files(night)["ROOT"])["state"] == 3 and len(rows(night, "kill_clear_refused")) == before
    assert "kill_clear_not_recorded" in str([vars(r) for r in caplog.records])


@both_clears
def test_a_clear_whose_last_look_at_the_rows_fails_is_refused(
    night: World, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    def lost(*_a: Any, **_k: Any) -> Any:
        raise OperationalError("lost", {}, Exception("lost"))

    under_a_kill(night)
    stop: Callable[[World], None] = lambda _w: monkeypatch.setattr(standing_yes, "stop_row_since", lost)  # noqa: E731
    Held(night, kind, stop, "commit").refused(code_spent=True)


def test_a_file_that_is_no_longer_there_to_lower_says_that_the_code_is_spent(
    night: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def gone(*_a: Any, **_k: Any) -> Any:
        raise kill.KillError("KILL_NOT_LOWER")

    under_a_kill(night)
    monkeypatch.setattr(KillFiles, "lower", gone)
    r = clear(night, "lower")
    assert r.status_code == 409 and codes(r) == ["KILL_NOT_LOWER", SPENT, "KILL_2_IN_FORCE"]


def at_the_mark(mp: pytest.MonkeyPatch, w: World, meanwhile: Callable[[], None]) -> None:
    """A lower stop has read the higher kill, and `meanwhile` is done before it leaves its mark on the kill folder."""
    real = os.utime
    done: list[bool] = []

    def slow(path: Any, *a: Any, **k: Any) -> None:
        if path == w.runtime.control_dir and not done:
            done.append(True)
            meanwhile()
        real(path, *a, **k)

    mp.setattr(os, "utime", slow)


@pytest.mark.parametrize("who_reads", ["the api", "core"])
@pytest.mark.parametrize(("kind", "there", "asked"), [("clear", 2, 1), ("lower", 3, 2)])
def test_a_lower_stop_is_set_when_the_higher_kill_goes_before_its_mark(
    night: World, monkeypatch: pytest.MonkeyPatch, kind: str, there: int, asked: int, who_reads: str
) -> None:
    """A whole clear between the stop's look at the file and its mark: neither sees the other, so the stop looks again."""
    older(there)(night)
    night.clock.advance(31)

    def cleared() -> None:
        assert clear(night, kind).status_code == 200

    at_the_mark(monkeypatch, night, cleared)
    if who_reads == "core":  # the higher kill came after the api's first look
        looks, real = [(None, False)], control._file_state
        monkeypatch.setattr(control, "_file_state", lambda kf, scope: looks.pop() if looks else real(kf, scope))
    r = night.control("kill", {"state": asked, "scope": "root"})
    assert r.status_code == 200, r.text
    assert json.loads(kill_files(night)["ROOT"])["state"] == asked
    assert payload(rows(night, "kill")[-1])["record"]["state"] == asked


def test_a_lower_stop_whose_second_try_cannot_be_written_disarms(night: World) -> None:
    under_a_kill(night)
    with pytest.MonkeyPatch.context() as mp:

        def cleared_and_no_lock() -> None:
            assert clear(night, "clear").status_code == 200
            no_lock(mp)

        at_the_mark(mp, night, cleared_and_no_lock)
        r = night.control("kill", {"state": 1, "scope": "root"})
    assert r.status_code == 500 and codes(r)[:2] == [NOT_WRITTEN, NONE_THERE] and len(rows(night, "disarm")) == 1


@pytest.mark.parametrize("asked", [1, 2, 3])
def test_a_stop_replaces_a_kill_file_that_core_does_not_trust(night: World, asked: int) -> None:
    """The file says 3 and core reads 1: nothing higher is in force, whatever number stands there."""
    older(3)(night)
    file = night.runtime.control_dir / "ROOT"
    file.write_text(json.dumps({**json.loads(file.read_text()), "actor": "NOT VALID"}))
    root = control.kill_files(night.state, control.ROOT_PROBE)
    assert (root.read().state, root.read().unreadable) == (1, True)
    older(asked)(night)
    assert (root.read().state, root.read().unreadable) == (asked, False)


@pytest.mark.parametrize("where", [ENGINE, OTHER], ids=["options_clone", "gap_hunter"])
def test_a_lower_stop_that_is_refused_ends_nothing_that_the_kill_had_not_ended(
    night: World, where: dict[str, str]
) -> None:
    """One engine's kill is on: it ended the yes and the taken arming for every engine, and no yes is given beside it."""
    noted(night)
    older(2, **where)(night)
    night.clock.advance(31)

    def seen() -> tuple[Any, ...]:
        return served(night), auto(night), kill_files(night)

    before = seen()
    assert before[0] == GONE and before[1]["granted"] is False
    assert codes(t.grant(night)) == ["KILL_IN_FORCE"]
    assert night.control("kill", {"state": 1, **where}).status_code == 409
    assert seen() == before and len(rows(night, "kill", "disarm")) == 1


@both_clears
def test_a_clear_that_cannot_have_the_folders_lock_leaves_the_kill_and_says_so(
    night: World, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    under_a_kill(night)
    before = kill_files(night)
    with pytest.MonkeyPatch.context() as mp:
        no_lock(mp)
        r = clear(night, kind)
    assert r.status_code == 500 and r.json()["error"] == "KILL_CLEAR_FAILED", r.text
    assert codes(r) == ["KILL_CLEAR_FAILED", SPENT, "KILL_2_IN_FORCE"]
    assert kill_files(night) == before and rows(night, "kill_clear") == [] and len(rows(night, "step_up_used")) == 1
    assert "kill_clear_failed" in str([vars(r) for r in caplog.records])
    night.clock.advance(31)
    assert clear(night, kind).status_code == 200


@pytest.mark.parametrize("before", [nothing_given, owner_disarmed, killed, older(3, **OTHER)])
@pytest.mark.parametrize(("kind", "there"), [("clear", None), ("lower", 1)])
def test_a_clear_with_no_stop_since_he_asked_clears_and_lowers_as_ever(
    night: World, before: Callable[[World], None], kind: str, there: int | None
) -> None:
    before(night)
    under_a_kill(night)
    r = held_up(night, lambda w: clear(w, kind), nothing_given)
    assert r.status_code == 200, r.text
    root = kill_files(night).get("ROOT")
    assert (root and json.loads(root)["state"]) == there and rows(night, "kill_clear_refused") == []
    written = [x.action for x in rows(night, "step_up_used", "kill_clear", "kill")]
    assert written[-3 if there else -2 :] == ["step_up_used", "kill_clear", *(["kill"] if there else [])]


@pytest.mark.postgres
@both_clears
def test_in_the_queue_a_clear_ahead_of_a_kills_row_sees_the_kills_file(night: World, kind: str) -> None:
    under_a_kill(night)
    spent = t.counter(night)
    got = in_turn(night, ("clear", lambda w: clear(w, kind)), ("stop", _stop("kill", STOP)))
    assert got["stop"].status_code == 200 and codes(got["clear"]) == [SINCE], got["clear"].text
    assert json.loads(kill_files(night)["ROOT"])["state"] == 3 and t.counter(night) == spent


@pytest.mark.postgres
@both_clears
def test_in_the_queue_a_clear_sees_a_lower_stop_that_was_refused_meanwhile(night: World, kind: str) -> None:
    """Two requests at once: the clear waits for the audit chain's lock, the stop needs no lock and is answered."""
    if night.engine.dialect.name != "postgresql":
        pytest.skip("two requests at once are Postgres's")
    under_a_kill(night)
    before, spent, got = kill_files(night), t.counter(night), []
    asked = threading.Thread(target=lambda: got.append(clear(night, kind)))
    with night.engine.connect() as c:
        c.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": zlib.crc32(b"audit") - 2**31})
        try:
            asked.start()
            waiting(night, 1)
            lower_stop(night)
        finally:
            c.rollback()
    asked.join(60)
    assert [(r.status_code, codes(r)) for r in got] == [(422, [SINCE])]
    assert kill_files(night) == before and t.counter(night) == spent


@pytest.mark.postgres
@both_clears
def test_a_failed_stop_of_another_request_right_after_the_commit_is_seen(night: World, kind: str) -> None:
    """The stop is sent from another thread and has its answer before the clear goes on."""
    if night.engine.dialect.name != "postgresql":
        pytest.skip("two requests at once are Postgres's")
    under_a_kill(night)
    before = kill_files(night)
    done = threading.Event()

    def stop(w: World) -> None:
        def ask_and_note() -> None:
            failed_kill(w)
            done.set()

        threading.Thread(target=ask_and_note).start()
        assert done.wait(60)

    r = after_the_commit(night, lambda w: clear(w, kind), stop)
    assert r.status_code == 422 and codes(r) == [SINCE, SPENT], r.text
    assert kill_files(night) == before


@pytest.mark.postgres
@both_clears
def test_in_the_queue_a_clear_behind_a_disarm_is_refused(night: World, kind: str) -> None:
    under_a_kill(night)
    before, spent = kill_files(night), t.counter(night)
    got = in_turn(night, ("stop", ROWED["disarm"]), ("clear", lambda w: clear(w, kind)))
    assert got["stop"].status_code == 200 and codes(got["clear"]) == [SINCE], got["clear"].text
    assert kill_files(night) == before and t.counter(night) == spent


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
    monkeypatch.setattr(standing_yes, "folder_time", lambda state: None)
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
