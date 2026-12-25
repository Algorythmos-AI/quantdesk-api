"""One test for each small wrong edit that would let a yes, a take or an arming stand that should not, and for each lock:
what a look at the rows, the folder or the clock is there for. Where the api itself writes no such row, the test writes
it into the chain. Against the real app, audit chain and kill files."""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from quantdesk_api import audit, standing, suspended
from quantdesk_api.config import load_config
from quantdesk_api.db import lock
from tests.conftest import World
from tests.unit import test_standing as t
from tests.unit.test_standing import NIGHT, REF, arm_tonight, ask, at, at_ny, auto, codes, outcome, payload, rows, take
from tests.unit.test_standing_take import late, served, withdrawn


@pytest.fixture
def night(world: World) -> World:
    return t.night_at(world, NIGHT)


def write(w: World, action: str, doc: dict[str, Any], actor: str = "gateway-1", ref: str = REF) -> None:
    """A row of the audit chain, properly chained, stamped with the clock's time."""
    with w.state.session_factory() as s:
        audit.append(s, now=w.clock.t, actor=actor, action=action, payload=doc, account_ref=ref)
        s.commit()


def said(w: World, arming: dict[str, Any], taken: bool, *why: str, seq: int | None = None) -> dict[str, Any]:
    return {"record": t.take_body(w, arming, taken, *why), "via": "gateway-1", "arm_seq": seq or arming["audit"]["seq"]}


# ---- back to the api before this one --------------------------------------------------------------------------------
def by_the_old_rule(w: World) -> bool:
    """Armed as the api before automatic arming reads the same rows: the newest arm or disarm row and its end."""
    row = rows(w, "arm", "disarm")[-1]
    return row.action == "arm" and dt.datetime.fromisoformat(payload(row)["record"]["expires_at"]) > w.clock.t


@pytest.mark.parametrize("how", ["silence", "refused", "revoked"])
def test_after_the_owners_disarm_the_old_api_reads_not_armed_too(night: World, how: str) -> None:
    """Why the way back starts with a revoke and a disarm: the old rule knows no withdrawal."""
    arming = arm_tonight(night)
    night.clock.advance(5)
    if how == "refused":
        assert take(night, arming, False, "AUTO_STALE").status_code == 200
    at_ny(night, 10, 5)
    assert t.revoke(night).status_code == 200
    assert served(night)["armed"] is False and by_the_old_rule(night) is True  # the trap
    assert night.control("disarm", {"account_ref": REF}).status_code == 200  # accepted with nothing armed
    assert by_the_old_rule(night) is False and served(night)["armed"] is False
    assert auto(night)["granted"] is False


# ---- files ----------------------------------------------------------------------------------------------------------
def _directory(p: Path) -> None:
    p.mkdir()


def _link(p: Path) -> None:
    p.symlink_to(p.with_name("elsewhere"))


def _too_big(p: Path) -> None:
    p.write_text(" " * (standing.DECISION_MAX_BYTES + 1))


@pytest.mark.parametrize("make", [_directory, _link, _too_big])
def test_no_reader_of_a_decision_leaves_a_descriptor_open(night: World, make: Callable[[Path], None]) -> None:
    p, folder = t.decision_path(night), night.runtime.decisions_dir
    p.unlink()
    make(p)
    before = len(list(Path("/dev/fd").iterdir()))
    for _ in range(20):
        assert standing.read_decision(folder, NIGHT.date(), night.clock.t, REF) == (None, ["NO_DECISION"])
        assert standing.server_figures(folder, night.clock.t) is None
    assert len(list(Path("/dev/fd").iterdir())) <= before + 1


def test_a_decision_that_comes_through_a_pipe_is_not_read(night: World) -> None:
    p = t.decision_path(night)
    doc = p.read_bytes()
    p.unlink()
    os.mkfifo(p)
    fd = os.open(p, os.O_RDWR | os.O_NONBLOCK)
    try:
        os.write(fd, doc)
        r = ask(night)
    finally:
        os.close(fd)
    assert r.status_code == 422 and codes(r) == ["NO_DECISION"]


@pytest.mark.parametrize(("over", "ok"), [(0, True), (1, False)])
def test_a_decision_of_more_bytes_than_the_limit_is_not_read(night: World, over: int, ok: bool) -> None:
    p = t.decision_path(night)
    p.write_bytes(p.read_bytes().ljust(standing.DECISION_MAX_BYTES + over))  # the same document, then spaces
    r = ask(night)
    assert (r.status_code == 200) is ok and codes(r) == ([] if ok else ["NO_DECISION"])


# ---- the yes --------------------------------------------------------------------------------------------------------
def test_no_yes_stands_on_a_kill_folder_that_is_gone(night: World) -> None:
    shutil.rmtree(night.runtime.control_dir)
    assert auto(night)["granted"] is False
    r = ask(night)
    assert r.status_code == 422 and {"KILL_IN_FORCE", "KILL_SINCE_GRANT"} <= set(codes(r))


def test_no_yes_is_given_on_a_kill_folder_that_is_gone(world: World) -> None:
    w = t.setup(world)
    shutil.rmtree(w.runtime.control_dir)
    r = t.grant(w)
    assert r.status_code == 422 and codes(r) == ["KILL_IN_FORCE"] and rows(w, "standing_grant") == []


def test_a_yes_whose_time_cannot_be_read_does_not_stand(night: World) -> None:
    with night.engine.begin() as c:
        c.execute(text("UPDATE audit SET ts='then' WHERE action='standing_grant'"))
    assert auto(night)["granted"] is False
    r = ask(night)
    assert r.status_code == 422 and "KILL_SINCE_GRANT" in codes(r)


def test_a_yes_whose_record_names_another_account_does_not_stand(night: World) -> None:
    doc = payload(rows(night, "standing_grant")[0])
    doc["record"]["account_ref"] = "other-main"
    write(night, "standing_grant", doc, actor="owner")
    assert auto(night)["granted"] is False
    r = ask(night)
    assert r.status_code == 422 and "GRANT_INVALID" in codes(r) and rows(night, "arm") == []


def hours(w: World, h: float) -> None:
    """The owner's policy file with another longest arming, and the process that loaded it."""
    p = w.runtime.config_path
    doc = json.loads(p.read_text())
    doc["ceilings"]["max_arm_hours"] = h
    p.write_text(json.dumps(doc))
    object.__setattr__(w.state, "config", load_config(p))


@pytest.mark.parametrize(("h", "ok"), [(6, False), (6.19, False), (6.2, True)])  # 09:48 to 16:00 is 6 h 12 min
def test_a_yes_that_could_never_arm_a_full_day_is_refused_when_it_is_given(world: World, h: float, ok: bool) -> None:
    w = t.setup(world)
    hours(w, h)
    r = t.grant(w)
    if ok:
        assert r.status_code == 200, r.text
        return
    assert r.status_code == 422 and r.json()["error"] == "GRANT_REFUSED" and codes(r) == ["ARM_TOO_LONG"]
    assert rows(w, "standing_grant") == [] and payload(rows(w, "grant_refused")[0])["codes"] == ["ARM_TOO_LONG"]


@pytest.mark.parametrize(("h", "ok"), [(6, False), (6.19, False), (6.2, True)])
def test_an_arming_longer_than_the_ceiling_is_refused(night: World, h: float, ok: bool) -> None:
    hours(night, h)  # lowered after the yes
    r = ask(night)
    assert (r.status_code == 200) is ok and codes(r) == ([] if ok else ["ARM_TOO_LONG"])


# ---- the arming -----------------------------------------------------------------------------------------------------
def test_an_attempt_that_cannot_be_read_keeps_the_next_night_shut(night: World) -> None:
    assert ask(night, figures_sha256="0" * 64).status_code == 422
    with night.engine.begin() as c:
        c.execute(text("UPDATE audit SET payload='{' WHERE action='auto_attempt'"))
    at(night, NIGHT + dt.timedelta(days=1))
    t.ready(night)
    r = ask(night)
    assert r.status_code == 409 and rows(night, "arm") == [] and auto(night)["night"]["attempted"] is True


def test_an_arming_is_issued_at_a_whole_second(night: World) -> None:
    at(night, NIGHT.replace(second=3, microsecond=654321))
    arming = arm_tonight(night)
    assert dt.datetime.fromisoformat(arming["record"]["issued_at"]) == NIGHT.replace(second=3)
    assert take(night, arming, True).status_code == 200


def test_figures_core_refuses_never_arm_even_from_a_stored_yes(night: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(standing, "record_codes", lambda rec: ["ARM_INVALID"])
    r = ask(night)
    assert r.status_code == 422 and codes(r) == ["ARM_INVALID"] and rows(night, "arm") == []


def test_last_nights_withdrawal_is_recorded_before_tonights_rows(night: World) -> None:
    first = arm_tonight(night)
    at(night, NIGHT + dt.timedelta(days=1))
    t.ready(night)
    assert ask(night).status_code == 200  # nobody read the state in between
    assert [r.action for r in rows(night, "arm", "auto_withdrawn", "auto_attempt")] == [
        "auto_attempt", "arm", "auto_withdrawn", "auto_attempt", "arm"]  # fmt: skip
    assert withdrawn(night)[0]["arm_seq"] == first["audit"]["seq"]


# ---- the take -------------------------------------------------------------------------------------------------------
def test_a_take_stamped_at_the_deadline_is_too_late(night: World) -> None:
    arming = arm_tonight(night)
    at_ny(night, 9, 59, 0)
    write(night, "arm_taken", said(night, arming, True))
    assert served(night)["armed"] is False and outcome(night) == "did_not_arm"


def test_a_take_of_another_arming_keeps_nothing(night: World) -> None:
    arming = arm_tonight(night)
    write(night, "arm_taken", said(night, arming, True, seq=1))
    assert outcome(night) == "pending"
    at_ny(night, 9, 59, 0)
    assert served(night)["armed"] is False and outcome(night) == "did_not_arm"


@pytest.mark.parametrize("doc", [{}, {"arm_seq": "x"}, {"record": {"taken": True}}], ids=str)
def test_a_report_that_cannot_be_read_ends_the_arming(night: World, doc: dict[str, Any]) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, True).status_code == 200
    write(night, "arm_taken", doc)
    assert served(night)["armed"] is False and outcome(night) == "did_not_arm"


def test_the_first_refusal_says_what_became_of_the_night(night: World) -> None:
    arming = arm_tonight(night)
    assert take(night, arming, True).status_code == 200
    assert take(night, arming, False, "AUTO_UNCONFIRMED").status_code == 200
    write(night, "arm_taken", said(night, arming, False, "AUTO_RESTART"))
    assert outcome(night) == "did_not_arm"


def test_a_recorded_withdrawal_holds_when_the_clock_goes_back(night: World) -> None:
    arming = arm_tonight(night)
    at_ny(night, 9, 59, 1)
    assert served(night)["armed"] is False and len(withdrawn(night)) == 1
    at_ny(night, 9, 58, 30)
    assert served(night)["armed"] is False
    late(night, take(night, arming, True), "ARMING_WITHDRAWN")
    assert served(night)["armed"] is False and len(withdrawn(night)) == 1


# ---- the locks ------------------------------------------------------------------------------------------------------
def while_the_chain_is_held(w: World, call: Callable[[], Any], meanwhile: Callable[[Any], None]) -> Any:
    """Another writer holds the audit chain's lock; `call` comes to wait for it; `meanwhile` happens in that writer's
    transaction; then it lets go. The answer of `call`."""
    if w.engine.dialect.name != "postgresql":
        pytest.skip("the lock is Postgres's")
    out: list[Any] = []
    th = threading.Thread(target=lambda: out.append(call()))
    waiting: Any = 0
    with w.state.session_factory() as s, w.engine.connect() as c:
        lock(s, "audit")
        th.start()
        for _ in range(1500):
            waiting = c.execute(
                text("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND NOT granted")
            ).scalar()
            c.commit()
            if waiting:
                break
            time.sleep(0.02)
        meanwhile(s)
        s.commit()
    th.join(60)
    assert waiting == 1 and out
    return out[0]


@pytest.mark.postgres
def test_a_withdrawal_ends_a_yes_that_was_being_written(night: World) -> None:
    doc = payload(rows(night, "standing_grant")[0])
    doc["record"]["account_ref"] = "former-one"

    def another_yes(s: Any) -> None:
        audit.append(
            s, now=night.clock.t, actor="owner", action="standing_grant", payload=doc, account_ref="former-one"
        )

    r = while_the_chain_is_held(
        night, lambda: night.client.post("/control/standing_revoke", json={}, headers=night.owner()), another_yes
    )
    assert r.status_code == 200
    assert {x.account_ref for x in rows(night, "standing_revoke")} == {"former-one", REF}


@pytest.mark.postgres
def test_a_take_that_waited_past_the_deadline_is_too_late(night: World) -> None:
    arming = arm_tonight(night)
    at_ny(night, 9, 58, 59)
    r = while_the_chain_is_held(night, lambda: take(night, arming, True), lambda _s: at_ny(night, 9, 59, 0))
    late(night, r, "NOT_TAKEN_BY_DEADLINE")
    assert served(night)["armed"] is False


def test_two_reports_of_the_marker_take_turns(night: World) -> None:
    doc = {"schema": "quantdesk/auto_suspended@1", "account_ref": REF, "suspended": True, "reason_code": "LATCH",
           "since": night.clock.t.isoformat(), "ts": night.clock.t.isoformat()}  # fmt: skip
    out: list[str] = []
    th = threading.Thread(target=lambda: out.append(suspended.hold(night.state, doc, "a" * 64)), daemon=True)
    with night.state.suspended.lock:
        th.start()
        th.join(0.5)
        assert out == [] and night.state.suspended.last is None
    th.join(30)
    assert out == ["stored"]
