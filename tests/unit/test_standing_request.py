"""The one automatic arming request a night: who may send it, what the api reads for itself before it arms, the window,
the one attempt, and `paper` as a literal. Against the real app, audit chain and kill files."""

from __future__ import annotations

import datetime as dt
import inspect
import json
import threading
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from quantdesk_core.clock import ET
from quantdesk_core.config import Environment
from quantdesk_core.kill import KillState
from quantdesk_core.safety import ArmingRecord

from quantdesk_api import audit, standing
from quantdesk_api.config import load_config
from quantdesk_api.scopes import parse_scopes
from tests.conftest import DEFAULT_SCOPES, World
from tests.unit import test_standing as t
from tests.unit.test_d032 import _on
from tests.unit.test_standing import NIGHT, REF, ask, at, codes, decide, decision, payload, rows


@pytest.fixture
def night(world: World) -> World:
    return t.night_at(world, NIGHT)


def refused(w: World, want: str, *, burns: bool = True) -> Any:
    """The request is refused with `want`, nothing is armed, and the night's one attempt is used, or is not."""
    before = len(rows(w, "arm"))
    r = ask(w)
    assert r.status_code == 422 and r.json()["error"] == "ARM_REFUSED", r.text
    assert want in codes(r), r.text
    assert len(rows(w, "arm")) == before and not t.armed(w)
    attempts = [a for a in rows(w, "auto_attempt") if payload(a)["ny_date"] == t.today(w).isoformat()]
    assert len(attempts) == (1 if burns else 0)
    if burns:
        assert want in payload(attempts[0])["codes"] and payload(attempts[0])["ny_date"] == t.today(w).isoformat()
    else:
        assert want in payload(rows(w, "auto_refused")[-1])["codes"]
    return r


# ---- green ---------------------------------------------------------------------------------------------------------
def test_all_green_arms_exactly_once(night: World) -> None:
    r = ask(night)
    assert r.status_code == 200, r.text
    rec = r.json()["record"]
    assert rec["actor"] == "auto.standing" and rec["env"] == "paper" and rec["account_ref"] == REF
    assert {k: rec[k] for k in t.FIGURES} == {k: t.grant_body(night)[k] for k in t.FIGURES}
    assert dt.datetime.fromisoformat(rec["issued_at"]) == NIGHT
    ArmingRecord.from_dict(rec)
    (attempt,) = rows(night, "auto_attempt")
    (arm,) = rows(night, "arm")
    assert t.armed(night) and t.state(night)["arms"][0]["seq"] == arm.seq == r.json()["audit"]["seq"]
    (granted,) = rows(night, "standing_grant")
    assert payload(attempt)["codes"] == [] and payload(attempt)["grant_seq"] == granted.seq
    assert (
        payload(attempt)["via"] == "auto-arm" == payload(arm)["via"] and attempt.actor == arm.actor == "auto.standing"
    )
    auto = payload(arm)["auto"]
    assert auto["ny_date"] == "2026-12-01" and auto["grant_seq"] == granted.seq and auto["attempt_seq"] == attempt.seq
    assert len(auto["decision_sha256"]) == 64 == len(payload(attempt)["decision_sha256"])
    night.clock.advance(5)
    again = ask(night)
    assert again.status_code == 409 and again.json()["error"] == "ALREADY_ATTEMPTED"
    assert len(rows(night, "arm")) == 1 and len(rows(night, "auto_attempt")) == 1
    with night.state.session_factory() as s:
        assert audit.verify(s) == []


def test_the_grant_serves_the_next_night_without_the_owner(night: World) -> None:
    assert ask(night).status_code == 200
    at(night, NIGHT + dt.timedelta(days=1))
    t.ready(night)
    assert not t.armed(night)
    assert ask(night).status_code == 200 and len(rows(night, "arm")) == 2 and t.armed(night)


def test_a_summer_night_arms_in_new_yorks_own_time(world: World) -> None:
    w = t.night_at(world, dt.datetime(2026, 7, 7, 9, 48, tzinfo=ET))  # daylight time: 13:48 UTC, not 14:48
    assert w.clock.t.hour == 13
    assert ask(w).status_code == 200
    at(w, dt.datetime(2026, 7, 8, 9, 47, 59, tzinfo=ET))
    t.ready(w)
    refused(w, "AUTO_WINDOW", burns=False)


# ---- each red of the api's own state -------------------------------------------------------------------------------
def _lower_ceiling(w: World) -> None:
    doc = json.loads(w.runtime.config_path.read_text())
    doc["ceilings"]["per_day_max_loss_usd"] = 1
    w.runtime.config_path.write_text(json.dumps(doc))
    object.__setattr__(w.state, "config", load_config(w.runtime.config_path))


def _revoke(w: World) -> None:
    assert t.revoke(w).status_code == 200


def _owner_disarm(w: World) -> None:
    assert w.control("disarm", {"account_ref": REF}).status_code == 200


def _exec_disarm(w: World) -> None:
    doc = {"schema": "quantdesk/control@1", "type": "disarm", "account_ref": REF, "reason_code": "LATCH",
           "actor": "execution", "ts": w.clock.t.isoformat()}  # fmt: skip
    assert w.post("/ingest/disarm", doc).status_code == 200


def _host_kill(w: World) -> None:
    t.kf(w).set(KillState.NO_ENTRIES, "root", "host", "HOST", w.clock.t)
    t.touch(w, w.clock.t)


def _host_kill_cleared(w: World) -> None:
    _host_kill(w)
    t.kf(w).clear("root", "host", "HOST", w.clock.t, seen=t.kf(w).look("root").seen)
    t.touch(w, w.clock.t)


def _api_kill_cleared(w: World) -> None:
    assert w.control("kill", {"state": 1, "scope": "root"}).status_code == 200
    w.clock.advance(31)
    assert w.control("kill_clear", {"scope": "root", "reason_code": "DONE"}).status_code == 200
    t.touch(w, t.EVE - dt.timedelta(days=1))  # even with no trace in the folder, the chain has the rows


def _manual_arm(w: World) -> None:
    assert w.arm(account_ref=REF, env="paper").status_code == 200


def _tamper(w: World) -> None:
    with w.engine.begin() as c:
        sql = """UPDATE audit SET payload = replace(payload, '"max_positions":2', '"max_positions":3')"""
        c.exec_driver_sql(sql + " WHERE action = 'standing_grant'")


def _no_folder(w: World) -> None:
    w.runtime.control_dir.rename(w.runtime.control_dir.with_name("gone"))


REDS: dict[str, tuple[Callable[[World], Any], str]] = {
    "revoked": (_revoke, "NO_GRANT"),
    "owner_disarm": (_owner_disarm, "GRANT_STOPPED"),
    "exec_disarm": (_exec_disarm, "GRANT_STOPPED"),
    "kill_in_force": (_host_kill, "KILL_IN_FORCE"),
    "host_kill_cleared": (_host_kill_cleared, "KILL_SINCE_GRANT"),
    "api_kill_cleared": (_api_kill_cleared, "GRANT_STOPPED"),
    "manual_armed": (_manual_arm, "ALREADY_ARMED"),
    "ceiling_lowered": (_lower_ceiling, "PER_DAY_LOSS_ABOVE_CEILING"),
    "grant_tampered": (_tamper, "AUDIT_BROKEN"),
    "kill_folder_missing": (_no_folder, "KILL_IN_FORCE"),
}


@pytest.mark.parametrize("name", REDS)
def test_each_red_stays_disarmed_and_uses_the_night(night: World, name: str) -> None:
    make, want = REDS[name]
    make(night)
    before = len(rows(night, "arm"))
    r = ask(night)
    assert r.status_code == 422 and want in codes(r), r.text
    assert len(rows(night, "arm")) == before
    (attempt,) = rows(night, "auto_attempt")
    assert want in payload(attempt)["codes"]
    night.clock.advance(20)
    assert ask(night).status_code == 409 and len(rows(night, "arm")) == before


def test_no_grant(w_night: World) -> None:
    refused(w_night, "NO_GRANT")


@pytest.fixture
def w_night(world: World) -> World:
    """The window of a session day, everything green, and no standing yes."""
    w = t.setup(world)
    at(w, NIGHT)
    t.ready(w)
    return w


def test_a_refusal_that_turns_green_never_arms_that_night(night: World) -> None:
    assert ask(night, figures_sha256="0" * 64).status_code == 422
    night.clock.advance(30)
    assert ask(night).status_code == 409 and not t.armed(night) and rows(night, "arm") == []
    (attempt,) = rows(night, "auto_attempt")
    assert payload(attempt)["ny_date"] == "2026-12-01" and payload(attempt)["codes"] == ["FIGURES_CHANGED"]


def test_a_new_grant_the_same_night_does_not_reopen_it(night: World) -> None:
    _owner_disarm(night)
    assert ask(night).status_code == 422
    night.clock.advance(60)
    assert t.grant(night).status_code == 200
    assert ask(night).status_code == 409
    at(night, NIGHT + dt.timedelta(days=1))
    t.ready(night)
    assert ask(night).status_code == 200  # the owner switched it on again: the next night arms


def test_a_request_on_other_figures_than_the_grants_is_refused(night: World) -> None:
    r = ask(night, figures_sha256="f" * 64)
    assert r.status_code == 422 and "FIGURES_CHANGED" in codes(r) and rows(night, "arm") == []
    assert len(rows(night, "auto_attempt")) == 1


@pytest.mark.parametrize(
    ("over", "want"),
    [({"account_ref": "other-main"}, "UNKNOWN_ACCOUNT_REF"), ({"ny_date": "2026-11-30"}, "AUTO_WINDOW")],
)
def test_a_request_for_another_account_or_day_is_refused_and_uses_nothing(
    night: World, over: dict[str, Any], want: str
) -> None:
    r = ask(night, **over)
    assert r.status_code == 422 and want in codes(r), r.text
    assert rows(night, "arm", "auto_attempt") == []
    (refusal,) = rows(night, "auto_refused")
    assert payload(refusal)["codes"] == [want]
    assert refusal.account_ref == (None if "account_ref" in over else REF)  # a label that is not ours is not kept
    night.clock.advance(2)
    assert ask(night).status_code == 200


def test_a_standing_row_that_does_not_say_paper_never_arms(w_night: World) -> None:
    """Even a row that is properly chained: the environment is not taken from what is stored."""
    body = t.grant_body(w_night)
    figures = {k: body[k] for k in t.FIGURES}
    rec = {"account_ref": REF, "env": "live", **figures, "figures_sha256": standing.figures_hash(figures),
           "ts": w_night.clock.t.isoformat()}  # fmt: skip
    with w_night.state.session_factory() as s:
        audit.append(
            s,
            now=w_night.clock.t - dt.timedelta(hours=20),
            actor="owner",
            action="standing_grant",
            payload={"record": rec, "via": "access"},
            account_ref=REF,
        )
        s.commit()
    w_night.scopes["sha"] = rec["figures_sha256"]
    decide(w_night, decision(w_night))
    r = ask(w_night)
    assert r.status_code == 422 and "GRANT_INVALID" in codes(r), r.text
    assert rows(w_night, "arm") == []


# ---- paper only ----------------------------------------------------------------------------------------------------
def test_a_live_api_refuses_the_nightly_request(world: World) -> None:
    lv = t.setup(world, "live", "live-main")
    at(lv, NIGHT)
    t.ready(lv)
    r = ask(lv, account_ref="live-main")
    assert r.status_code == 422 and codes(r) == ["AUTO_NOT_PAPER"], r.text
    assert rows(lv, "arm", "auto_attempt") == []


def test_a_paper_grant_does_not_arm_after_the_api_turns_live(night: World) -> None:
    lv = _on(night, "live", [REF])
    t.market(lv)
    r = ask(lv)
    assert r.status_code == 422 and codes(r) == ["AUTO_NOT_PAPER"] and rows(lv, "arm", "auto_attempt") == []
    assert not lv.client.get("/control/state", headers=lv.owner()).json()["arms"][0]["armed"]


def test_the_automatic_record_says_paper_by_construction(night: World) -> None:
    """The function that builds the record takes no environment, and neither does anything it is given."""
    assert "env" not in inspect.signature(standing.arm_record).parameters
    body = t.grant_body(night)
    rec = standing.arm_record(
        REF, {k: body[k] for k in t.FIGURES}, night.clock.t, night.clock.t + dt.timedelta(hours=6)
    )
    assert rec["env"] == "paper" and ArmingRecord.from_dict(rec).env is Environment.PAPER
    smuggled = standing.arm_record(
        REF, {**{k: body[k] for k in t.FIGURES}, "env": "live"}, night.clock.t, night.clock.t + dt.timedelta(hours=6)
    )
    assert smuggled["env"] == "paper"
    src = inspect.getsource(standing)
    assert "env.value" not in src, "the automatic path never copies the configured environment into a record"


def test_every_automatic_arm_row_ever_written_says_paper(night: World) -> None:
    assert ask(night).status_code == 200
    at(night, NIGHT + dt.timedelta(days=1))
    t.ready(night)
    assert ask(night).status_code == 200
    for row in rows(night, "arm"):
        assert row.actor == "auto.standing" and payload(row)["record"]["env"] == "paper"


# ---- the window ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("hh", "mm", "ss", "ok"),
    [(9, 47, 59, False), (9, 48, 0, True), (9, 51, 30, True), (9, 55, 0, True), (9, 55, 1, False), (21, 50, 0, False)],
)
def test_the_window(night: World, hh: int, mm: int, ss: int, ok: bool) -> None:
    at(night, dt.datetime(2026, 12, 1, hh, mm, ss, tzinfo=ET))
    t.ready(night)
    r = ask(night)
    assert (r.status_code == 200) is ok, r.text
    if not ok:
        assert codes(r) == ["AUTO_WINDOW"] and rows(night, "arm", "auto_attempt") == []


def test_outside_the_window_nothing_is_read_and_nothing_is_used(night: World) -> None:
    at(night, NIGHT.replace(minute=40))
    asked = t.market(night)
    decide(night, None)  # no decision either: the window alone refuses, and the file is not looked for
    r = ask(night)
    assert r.status_code == 422 and codes(r) == ["AUTO_WINDOW"] and asked == []
    (refusal,) = rows(night, "auto_refused")
    assert payload(refusal) == {"codes": ["AUTO_WINDOW"], "via": "auto-arm"} and refusal.actor == "auto.standing"
    assert rows(night, "auto_attempt") == []


def test_a_saturday_in_the_window_is_refused_for_want_of_a_session(world: World) -> None:
    w = t.night_at(world, dt.datetime(2026, 12, 5, 9, 48, tzinfo=ET))
    refused(w, "NO_SESSION_TODAY")


# ---- who may ask ---------------------------------------------------------------------------------------------------
def test_only_the_narrow_scope_may_ask_and_a_stranger_uses_nothing(night: World) -> None:
    for key in ("gateway-1", "console", "engine-alerts", "routine"):
        r = ask(night, key)
        assert r.status_code == 403 and r.json()["error"] == "KEY_SCOPE"
    assert night.client.post("/control/auto_arm", json={}, headers=night.owner()).status_code == 401
    both = {**night.owner(), "x-qd-step-up": night.code()}
    assert night.client.post("/control/auto_arm", json={"account_ref": REF}, headers=both).status_code == 401
    assert ask(night, "nobody").status_code == 401
    assert night.post("/ingest/disarm", {}, "auto-arm").status_code == 403  # and the narrow key does nothing else
    assert night.post("/control/arm", night.arm_body(), "auto-arm").status_code == 403
    assert night.post("/control/standing_grant", t.grant_body(night), "auto-arm").status_code == 403
    assert night.get("/audit", "auto-arm").status_code == 403
    assert rows(night, "auto_attempt", "auto_refused", "arm") == [] and ask(night).status_code == 200


def test_the_request_scope_is_one_word_and_stands_alone() -> None:
    def parse(entry: dict[str, Any]) -> Any:
        return parse_scopes(json.dumps({"keys": {"auto-arm": entry}}))

    ok = parse({"control": ["auto_arm"], "read": ["control"]})
    assert ok.ok and ok.keys["auto-arm"].control == frozenset({"auto_arm"}) and not ok.keys["auto-arm"].ingest
    assert parse({"control": ["auto_arm"]}).ok
    bad: tuple[dict[str, Any], ...] = (
        {"control": ["auto_arm"], "ingest": ["disarm"]},
        {"control": ["auto_arm"], "read": ["control", "audit"]},
        {"control": ["auto_arm"], "read": ["sse"]},
        {"control": ["auto_arm"], "services": ["execution"]},
        {"control": ["arm"]},
        {"control": ["auto_arm", "kill"]},
        {"control": ["standing_grant"]},
        {"control": "auto_arm"},
        {"control": ["auto_arm", "auto_arm"]},
        {"control": []},
    )
    for entry in bad:
        got = parse(entry)
        assert not got.ok and got.keys == {} and got.reason.startswith("SCOPES_"), entry
    assert all(not k.control for k in parse_scopes(json.dumps(DEFAULT_SCOPES)).keys.values())


def test_a_replayed_signature_is_refused(night: World) -> None:
    ts = night.clock.ts
    assert ask(night, ts=ts).status_code == 200
    assert ask(night, ts=ts).status_code == 401
    assert len(rows(night, "arm")) == 1


@pytest.mark.parametrize("extra", [{"max_positions": 3}, {"env": "live"}, {"expires_at": "2026-12-01T21:00:00+00:00"}])
def test_the_request_can_carry_no_limit_of_its_own(night: World, extra: dict[str, Any]) -> None:
    r = ask(night, **extra)
    assert r.status_code == 422 and r.json()["error"] == "INVALID"
    assert rows(night, "arm", "auto_attempt") == []


@pytest.mark.parametrize("round_", range(5))
def test_concurrent_requests_arm_once(night: World, round_: int) -> None:
    n, got = 6, []
    gate = threading.Barrier(n)

    def go(i: int) -> None:
        gate.wait()
        got.append(ask(night, ts=night.clock.ts + i).status_code)

    ts = [threading.Thread(target=go, args=(i,)) for i in range(n)]
    for th in ts:
        th.start()
    for th in ts:
        th.join()
    assert len(rows(night, "arm")) == 1 and len(rows(night, "auto_attempt")) == 1, got
    assert got.count(200) == 1
    if night.engine.dialect.name == "postgresql":
        assert sorted(got) == [200] + [409] * (n - 1)
    with night.state.session_factory() as s:
        assert audit.verify(s) == []


def test_a_failed_arm_row_leaves_no_attempt_and_no_arm(night: World, monkeypatch: pytest.MonkeyPatch) -> None:
    real = audit.append

    def broken(s: Any, **kw: Any) -> Any:
        if kw["action"] == "arm":
            raise audit.AuditError("x")
        return real(s, **kw)

    monkeypatch.setattr(audit, "append", broken)
    r = ask(night)
    assert r.status_code == 503 and r.json()["error"] == "AUDIT_UNAVAILABLE"
    assert rows(night, "arm", "auto_attempt") == [] and not t.armed(night)


def test_an_api_restart_between_the_two_requests_changes_nothing(night: World) -> None:
    assert ask(night).status_code == 200
    again = _on(night, "paper", [REF])
    t.market(again)
    again.clock.advance(3)
    assert ask(again).status_code == 409 and t.armed(again) and len(rows(again, "arm")) == 1


def test_a_lost_answer_is_settled_by_the_state_read(night: World) -> None:
    ask(night)  # the answer never reaches the job
    st = t.state(night)
    assert st["arms"][0]["armed"] is True and st["arms"][0]["record"]["actor"] == "auto.standing"
    night.clock.advance(3)
    assert ask(night).status_code == 409 and len(rows(night, "arm")) == 1


# ---- the decision, read by the api itself --------------------------------------------------------------------------
def test_the_decision_is_found_by_the_apis_own_date_and_nowhere_else(night: World) -> None:
    doc = decision(night)
    decide(night, None)
    decide(night, doc, day=dt.date(2026, 11, 30))  # the same green file under yesterday's name
    (night.runtime.decisions_dir / "auto-decision.json").write_text(json.dumps(doc))
    refused(night, "NO_DECISION")


def test_a_missing_decisions_folder_is_no_decision(night: World) -> None:
    object.__setattr__(night.runtime, "decisions_dir", night.runtime.data_dir / "nowhere")
    refused(night, "NO_DECISION")


@pytest.mark.parametrize("schema", ["quantdesk-infra/arm-decision@2", "quantdesk-infra/arm-confirm@1", None, 1])
def test_a_decision_of_another_schema_is_not_read(night: World, schema: Any) -> None:
    decide(night, decision(night, schema=schema))
    refused(night, "NO_DECISION")


def test_a_decision_with_a_repeated_key_is_not_read(night: World) -> None:
    text = json.dumps(decision(night))
    decide(night, text[:-1] + ', "green": true}')
    refused(night, "NO_DECISION")


def test_a_decision_that_is_a_link_is_not_read(night: World) -> None:
    doc = decision(night)
    real = night.runtime.data_dir / "elsewhere.json"
    real.write_text(json.dumps(doc))
    decide(night, None)
    t.decision_path(night).symlink_to(real)
    refused(night, "NO_DECISION")


def test_an_oversized_decision_is_not_read(night: World) -> None:
    decide(night, decision(night, evidence={"pad": "x" * 300_000}))
    refused(night, "NO_DECISION")


@pytest.mark.parametrize("ts", ["2026-12-01T09:40:00", "yesterday", None, 1764600000])
def test_a_decision_whose_time_cannot_be_read_is_stale(night: World, ts: Any) -> None:
    decide(night, decision(night, ts=ts))
    refused(night, "DECISION_STALE")


def test_a_decision_exactly_fifteen_minutes_old_is_still_read(night: World) -> None:
    decide(night, decision(night, ts=(night.clock.t - dt.timedelta(minutes=15)).isoformat()))
    assert ask(night).status_code == 200


@pytest.mark.parametrize(
    "over",
    [
        {"green": False},
        {"green": "true"},
        {"green": 1},
        {"red": ["account_flat"]},
        {"red": None},
        {"items": []},
        {"items": None},
    ],
)
def test_a_decision_that_does_not_say_green_plainly_is_red(night: World, over: dict[str, Any]) -> None:
    decide(night, decision(night, **over))
    refused(night, "DECISION_RED")


@pytest.mark.parametrize("value", [1, "true", None, [], {"ok": True}, 1.0])
def test_an_item_that_is_not_exactly_true_is_red(night: World, value: Any) -> None:
    doc = decision(night)
    doc["items"]["clock_ok"] = value
    decide(night, doc)
    refused(night, "DECISION_RED")


def test_an_item_the_api_does_not_know_is_red(night: World) -> None:
    doc = decision(night)
    doc["items"]["stop_test_passed"] = True  # one more than the set the api expects, all of them true
    decide(night, doc)
    refused(night, "DECISION_RED")


def test_the_api_expects_exactly_the_twenty_one_items() -> None:
    assert len(standing.ITEMS) == 21 == len(set(standing.ITEMS)) and set(standing.ITEMS) == set(t.ITEMS)


def test_a_decision_made_without_the_score_lock_arms_nothing(night: World) -> None:
    """A host whose programs are from before the lock writes twenty items, all green, whatever the last score was."""
    doc = decision(night)
    del doc["items"]["last_score_ok"]
    assert len(doc["items"]) == 20 and all(doc["items"].values()) and doc["green"] is True
    decide(night, doc)
    refused(night, "DECISION_RED")


@pytest.mark.parametrize("name", t.ITEMS)
def test_each_of_the_twenty_one_items_is_needed(night: World, name: str) -> None:
    doc = decision(night)
    del doc["items"][name]
    decide(night, doc)
    refused(night, "DECISION_RED")


@pytest.mark.parametrize(
    "over",
    [
        {"session_kind": None},
        {"session_kind": "closed"},
        {"session_close": None},
        {"session_close": "16:00"},
        {"session_close": "2026-12-01T16:00:00"},  # no zone
        {"session_close": "2026-12-02T16:00:00-05:00"},  # another day's close
        {"session_close": "2026-12-01T09:30:00-05:00"},  # already past
    ],
)
def test_a_decision_without_a_readable_session_is_red(night: World, over: dict[str, Any]) -> None:
    decide(night, decision(night, **over))
    refused(night, "DECISION_RED")


def test_a_decision_with_the_session_in_another_shape_is_red(night: World) -> None:
    doc = decision(night)
    doc["session"] = {"kind": doc.pop("session_kind"), "close": doc.pop("session_close")}
    decide(night, doc)
    refused(night, "DECISION_RED")


@pytest.mark.parametrize("sha", [None, "", "abc", "F" * 64, 12])
def test_a_decision_whose_figures_hash_is_no_hash_differs(night: World, sha: Any) -> None:
    decide(night, decision(night, figures_sha256=sha))
    refused(night, "DECISION_FIGURES_DIFFER")


@pytest.mark.parametrize("ref", [None, "", 7, True, [REF], "other-main", REF.upper(), f"{REF} "])
def test_a_decision_that_does_not_name_the_requests_account_is_refused(night: World, ref: Any) -> None:
    decide(night, decision(night, account_ref=ref))
    refused(night, "DECISION_ACCOUNT_DIFFERS")


def test_a_decision_that_names_no_account_is_refused_and_uses_the_attempt(night: World) -> None:
    doc = decision(night)
    del doc["account_ref"]
    decide(night, doc)
    r = ask(night)
    assert r.status_code == 422 and codes(r) == ["DECISION_ACCOUNT_DIFFERS"], r.text
    (attempt,) = rows(night, "auto_attempt")
    assert payload(attempt)["codes"] == ["DECISION_ACCOUNT_DIFFERS"] and rows(night, "arm") == []
    night.clock.advance(5)
    decide(night, decision(night))  # a decision that names it, a moment later: the night is spent
    assert ask(night).status_code == 409


def test_only_the_one_account_field_of_a_decision_is_judged(night: World) -> None:
    decide(night, decision(night, account="other-main", accounts=["other-main"], broker_account_ref=None))
    assert ask(night).status_code == 200


def test_every_reason_is_recorded_at_once(night: World) -> None:
    doc = decision(night, ny_date="2026-11-30", green=False, figures_sha256="f" * 64, ts="2026-11-30T09:40:00-05:00")
    doc["account_ref"] = "other-main"
    decide(night, doc)
    r = ask(night)
    assert r.status_code == 422
    want = {
        "DECISION_NOT_TODAY",
        "DECISION_STALE",
        "DECISION_RED",
        "DECISION_FIGURES_DIFFER",
        "DECISION_ACCOUNT_DIFFERS",
    }
    assert want <= set(codes(r)) and codes(r) == sorted(codes(r))


# ---- the api's own calendar ----------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "day",
    [
        {"close": "2026-12-01T13:00:00-05:00"},  # the calendar says an early close, the decision a full day
        {"half_day": True},
        {"close": "2026-12-01T15:59:00-05:00"},
    ],
)
def test_a_decision_the_apis_own_calendar_does_not_agree_with_is_refused(night: World, day: dict[str, Any]) -> None:
    t.market(night, **day)
    refused(night, "DECISION_SESSION_DIFFERS")


def test_the_calendar_is_asked_once_for_the_one_day(night: World) -> None:
    asked = t.market(night)
    assert ask(night).status_code == 200
    (q,) = asked
    assert dict(q.url.params) == {"start": "2026-12-01", "end": "2026-12-01"}


def test_a_calendar_answer_of_another_shape_is_refused(night: World) -> None:
    t.market(night, httpx.Response(200, json={"sessions": "all of them"}))
    refused(night, "CALENDAR_UNAVAILABLE")
