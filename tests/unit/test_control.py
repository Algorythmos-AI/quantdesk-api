"""Owner controls: Access identity, machine keys refused, the arming step-up, ceilings, kill files, the state."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import jwt
import pytest
from quantdesk_core.kill import KillFiles
from quantdesk_core.safety import ArmingRecord
from sqlalchemy import select

from quantdesk_api import audit, contracts
from quantdesk_api.models import AuditRow, StepUpState
from tests.conftest import NOW, World


def actions(w: World) -> list[str]:
    with w.state.session_factory() as s:
        return [r.action for r in s.execute(select(AuditRow).order_by(AuditRow.seq)).scalars()]


# ---- who may call --------------------------------------------------------------------------------------------------


def test_owner_write_routes_refuse_any_request_that_carries_a_machine_key(world: World) -> None:
    body = json.dumps({"state": 1, "scope": "root"}).encode()
    machine = world.sign("gateway-1", body)
    # a valid machine key alone, a valid machine key with the owner's JWT, and a lone machine header
    for headers in (
        machine,
        {**machine, **world.owner()},
        {"x-qd-key-id": "gateway-1"},
        {**world.owner(), "x-qd-signature": "sha256=00"},
    ):
        r = world.client.post("/control/kill", content=body, headers=headers)
        assert r.status_code == 403 and r.json()["error"] == "MACHINE_KEY_REFUSED", headers.keys()
    for path in ("arm", "disarm", "kill_clear"):
        assert world.client.post(f"/control/{path}", content=b"{}", headers=machine).status_code == 403
    assert (
        actions(world) == []
        and KillFiles(world.runtime.control_dir, "gap_hunter", engines=["gap_hunter", "options_clone"])
        .read()
        .entries_allowed
    )


def test_owner_routes_need_the_access_jwt_of_the_owner(world: World) -> None:
    body = {"state": 1, "scope": "root"}
    assert world.client.post("/control/kill", json=body).status_code == 401
    cases: list[tuple[dict[str, Any], int]] = [
        ({"email": "someone@example.com"}, 403),  # a valid Access identity that is not the owner
        ({"email": None}, 403),  # a service token has no email
        ({"exp": world.clock.ts - 100}, 401),  # expired beyond the leeway
        ({"iat": world.clock.ts + 3600}, 401),  # issued in the future
        ({"aud": ["b" * 32]}, 401),
        ({"iss": "https://evil.cloudflareaccess.com"}, 401),
    ]
    for over, want in cases:
        r = world.client.post("/control/kill", json=body, headers=world.owner(**over))
        assert r.status_code == want, over
    assert (
        world.client.post("/control/kill", json=body, headers=world.owner(email="OWNER@Example.COM")).status_code == 200
    )


def test_owner_jwt_must_be_rs256_from_the_jwks(world: World) -> None:
    body = {"state": 1, "scope": "root"}
    forged_hs = jwt.encode(
        {
            "aud": ["a" * 32],
            "iss": "https://testteam.cloudflareaccess.com",
            "email": "owner@example.com",
            "iat": world.clock.ts,
            "exp": world.clock.ts + 99,
        },
        "x" * 48,
        algorithm="HS256",
        headers={"kid": "k1"},
    )
    unknown_kid = jwt.encode(
        {"email": "owner@example.com"}, world.private_pem, algorithm="RS256", headers={"kid": "other"}
    )
    for token in (forged_hs, unknown_kid, "", "a.b.c"):
        r = world.client.post("/control/kill", json=body, headers={"cf-access-jwt-assertion": token})
        assert r.status_code == 401, token[:12]


def test_owner_routes_fail_closed_without_a_jwks(world: World) -> None:
    world.state.config.access.jwks_path.unlink()
    r = world.client.post("/control/kill", json={"state": 1, "scope": "root"}, headers=world.owner())
    assert r.status_code == 503 and r.json()["error"] == "ACCESS_JWKS_UNAVAILABLE"


# ---- arming ---------------------------------------------------------------------------------------------------------


def test_arm_step_up_refusal_without_a_code_or_with_a_wrong_one(world: World) -> None:
    missing = world.client.post("/control/arm", json=world.arm_body(), headers=world.owner())
    assert missing.status_code == 403 and "STEP_UP_MISSING" in missing.json()["codes"]
    wrong = world.arm(code="000000" if world.code() != "000000" else "111111")
    assert wrong.status_code == 403 and "STEP_UP_INVALID" in wrong.json()["codes"]
    junk = world.arm(code="abc")
    assert junk.status_code == 403
    assert actions(world) == ["step_up_failed"] * 3
    assert world.client.get("/control/state", headers=world.owner()).json()["arms"][0]["armed"] is False


def test_arm_needs_both_the_access_identity_and_the_code(world: World) -> None:
    only_code = world.client.post("/control/arm", json=world.arm_body(), headers={"x-qd-step-up": world.code()})
    assert only_code.status_code == 401
    wrong_person = world.client.post(
        "/control/arm",
        json=world.arm_body(),
        headers={**world.owner(email="x@example.com"), "x-qd-step-up": world.code()},
    )
    assert wrong_person.status_code == 403


def test_arm_records_the_full_control_arm_record_with_server_set_actor_and_time(world: World) -> None:
    r = world.arm()
    assert r.status_code == 200, r.text
    rec = r.json()["record"]
    assert contracts.errors("control", rec) == []
    core = ArmingRecord.from_dict(rec)  # core accepts what the api recorded
    assert core.actor == "owner" and core.issued_at == NOW and core.budget_for("gap_hunter") == 50
    assert rec["type"] == "arm" and rec["env"] == "live" and rec["issued_at"] == "2026-12-01T15:00:00+00:00"
    state = world.client.get("/control/state", headers=world.owner()).json()
    assert state["arms"][0]["armed"] is True and state["arms"][0]["record"] == rec
    assert state["audit_head"]["seq"] == 1
    # the machine read of the same state (execution's way in)
    assert world.get("/control/state", "gateway-1").json()["arms"][0]["record"] == rec


def test_arm_ignores_nothing_the_client_may_not_set(world: World) -> None:
    for extra in ({"actor": "someone"}, {"issued_at": "2026-12-01T00:00:00+00:00"}, {"env": "paper"}, {"type": "arm"}):
        r = world.client.post(
            "/control/arm", json={**world.arm_body(), **extra}, headers={**world.owner(), "x-qd-step-up": world.code()}
        )
        assert r.status_code == 422, extra


def test_arm_refuses_anything_above_the_ceilings(world: World) -> None:
    over = world.arm(
        budgets=[{"engine": "gap_hunter", "usd": 101}, {"engine": "options_clone", "usd": 60}],
        per_trade_max_loss_usd=21, per_day_max_loss_usd=51, per_week_max_loss_usd=101, max_positions=4, max_gross_usd=301,
    )  # fmt: skip
    assert over.status_code == 422
    assert set(over.json()["codes"]) == {
        "BUDGET_ABOVE_CEILING", "TOTAL_BUDGET_ABOVE_CEILING", "PER_TRADE_LOSS_ABOVE_CEILING", "PER_DAY_LOSS_ABOVE_CEILING",
        "PER_WEEK_LOSS_ABOVE_CEILING", "POSITIONS_ABOVE_CEILING", "GROSS_ABOVE_CEILING",
    }  # fmt: skip
    assert "arm" not in actions(world) and actions(world)[-1] == "arm_refused"
    # exactly at the ceilings is fine
    world.clock.advance(31)
    ok = world.arm(
        budgets=[{"engine": "gap_hunter", "usd": 100}, {"engine": "options_clone", "usd": 50}],
        per_trade_max_loss_usd=20,
        per_day_max_loss_usd=50,
        per_week_max_loss_usd=100,
        max_positions=3,
        max_gross_usd=300,
    )
    assert ok.status_code == 200, ok.text


@pytest.mark.parametrize(
    "over",
    [
        {"budgets": [{"engine": "gap_hunter", "usd": 0}, {"engine": "options_clone", "usd": 50}]},
        {"budgets": [{"engine": "options_clone", "usd": 0}]},
        {"per_trade_max_loss_usd": 0},
        {"per_trade_max_loss_usd": 0, "per_day_max_loss_usd": 0},  # core's order rule holds; the day latch would trip
        {"per_trade_max_loss_usd": 0, "per_day_max_loss_usd": 0, "per_week_max_loss_usd": 0},
        {"max_gross_usd": 0},
        {"max_gross_usd": -0.0},
        {"max_positions": 0},
        # below $1 (the smallest option contract: a 0.01 premium x 100) is as good as zero
        {"budgets": [{"engine": "gap_hunter", "usd": 1e-12}, {"engine": "options_clone", "usd": 50}]},
        {"budgets": [{"engine": "options_clone", "usd": 0.001}]},
        {"budgets": [{"engine": "options_clone", "usd": 0.99}]},
        {"per_trade_max_loss_usd": 1e-12},
        {"per_trade_max_loss_usd": 0.001, "per_day_max_loss_usd": 0.001},
        {"per_trade_max_loss_usd": 0.99, "per_day_max_loss_usd": 0.99, "per_week_max_loss_usd": 0.99},
        {"max_gross_usd": 1e-9},
        {"max_gross_usd": 0.99},
    ],
)
def test_arm_refuses_a_zero_dollar_limit_or_no_positions(world: World, over: dict[str, Any]) -> None:
    # Execution's latches trip on `today <= -per_day`: a limit of 0 would latch the day and the week at once.
    r = world.arm(**over)
    assert r.status_code == 422, r.text
    assert r.json()["error"] == "ARM_REFUSED" and r.json()["codes"] == ["ARM_ZERO_LIMIT"]
    assert "arm" not in actions(world) and actions(world)[-1] == "arm_refused"


def test_arm_accepts_one_dollar_limits_and_one_position(world: World) -> None:
    r = world.arm(
        budgets=[{"engine": "gap_hunter", "usd": 1.00}, {"engine": "options_clone", "usd": 1.00}],
        per_trade_max_loss_usd=1.00,
        per_day_max_loss_usd=1.00,
        per_week_max_loss_usd=1.00,
        max_positions=1,
        max_gross_usd=1.00,
    )
    assert r.status_code == 200, r.text


def test_arm_with_an_engine_left_out_is_not_a_zero_limit(world: World) -> None:
    # The console sends only the engines the owner gave a budget; an empty field is left out, never sent as 0.
    r = world.arm(budgets=[{"engine": "options_clone", "usd": 50}])
    assert r.status_code == 200, r.text
    core = ArmingRecord.from_dict(r.json()["record"])
    assert core.budget_for("gap_hunter") == 0 and core.budget_for("options_clone") == 50


def test_arm_refuses_a_bad_window_unknown_names_and_core_rule_violations(world: World) -> None:
    long = world.arm(expires_at=(NOW + dt.timedelta(hours=9)).isoformat())
    assert long.status_code == 422 and "ARM_TOO_LONG" in long.json()["codes"]
    world.clock.advance(31)
    past = world.arm(expires_at=(NOW - dt.timedelta(hours=1)).isoformat())
    assert "EXPIRES_IN_PAST" in past.json()["codes"]
    world.clock.advance(31)
    names = world.arm(
        account_ref="other-acct", budgets=[{"engine": "mystery", "usd": 1}, {"engine": "mystery", "usd": 1}]
    )
    assert {"UNKNOWN_ACCOUNT_REF", "UNKNOWN_ENGINE", "DUPLICATE_ENGINE"} <= set(names.json()["codes"])
    world.clock.advance(31)
    order = world.arm(per_trade_max_loss_usd=20, per_day_max_loss_usd=10)  # core: per-trade <= per-day <= per-week
    assert order.status_code == 422 and "ARM_INVALID" in order.json()["codes"]
    naive = world.client.post(
        "/control/arm",
        json={**world.arm_body(), "expires_at": "2026-12-01T20:00:00"},
        headers={**world.owner(), "x-qd-step-up": world.code()},
    )
    assert naive.status_code == 422  # a naive time is never accepted


def test_arm_is_refused_while_a_kill_is_in_force_and_while_already_armed(world: World) -> None:
    world.control("kill", {"state": 1, "scope": "engine", "engine": "gap_hunter"})
    world.clock.advance(31)
    assert "KILL_IN_FORCE" in world.arm().json()["codes"]
    world.control("kill_clear", {"scope": "engine", "engine": "gap_hunter", "reason_code": "CHECKED"})
    world.clock.advance(31)
    assert world.arm().status_code == 200
    world.clock.advance(31)
    assert "ALREADY_ARMED" in world.arm().json()["codes"]
    assert world.control("disarm", {"account_ref": "live-main"}).status_code == 200
    world.clock.advance(31)
    assert world.arm().status_code == 200


def test_arm_step_up_code_is_single_use_and_never_an_older_one(world: World) -> None:
    code = world.code()
    assert world.arm(code=code).status_code == 200
    world.control("disarm", {"account_ref": "live-main"})
    again = world.arm(code=code)  # the same code, still inside its window
    assert again.status_code == 403 and "STEP_UP_REUSED" in again.json()["codes"]
    older = world.arm(code=world.code(-1))  # the previous step's code
    assert older.status_code == 403 and "STEP_UP_REUSED" in older.json()["codes"]
    world.clock.advance(30)
    assert world.arm().status_code == 200  # the next step's code works


def test_a_refused_arm_does_not_burn_the_step_up_code(world: World) -> None:
    assert world.arm(max_gross_usd=10_000).status_code == 422
    with world.state.session_factory() as s:
        assert s.get(StepUpState, 1).last_counter == 0  # type: ignore[union-attr]
    assert world.arm().status_code == 200


def test_arm_is_not_armed_when_the_audit_row_cannot_be_written(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a: Any, **_k: Any) -> Any:
        raise audit.AuditError("down")

    with monkeypatch.context() as m:
        m.setattr(audit, "append", broken)
        r = world.arm()
        assert r.status_code == 503 and r.json()["error"] == "AUDIT_UNAVAILABLE"
    assert world.client.get("/control/state", headers=world.owner()).json()["arms"][0]["armed"] is False
    assert world.arm().status_code == 200  # and the code was not consumed by the failed attempt


def test_step_up_locks_after_five_failures(world: World) -> None:
    for _ in range(5):
        assert world.arm(code="000001" if world.code() != "000001" else "000002").status_code == 403
    locked = world.arm()  # even the right code is refused now
    assert locked.status_code == 429 and locked.json()["error"] == "STEP_UP_LOCKED"
    world.clock.advance(601)
    assert world.arm().status_code == 200


def test_step_up_is_unavailable_without_its_secret_file(world: World) -> None:
    (world.runtime.secrets_dir / "qd_totp_secret").unlink()
    r = world.arm()
    assert r.status_code == 503 and r.json()["error"] == "STEP_UP_UNAVAILABLE"


def test_an_arming_ends_with_its_window(world: World) -> None:
    assert world.arm().status_code == 200
    world.clock.advance(6 * 3600 + 1)
    assert world.client.get("/control/state", headers=world.owner()).json()["arms"][0]["armed"] is False


# ---- kill, kill_clear, disarm -------------------------------------------------------------------------------------


def test_kill_writes_cores_kill_file_and_one_audit_row(world: World) -> None:
    r = world.control("kill", {"state": 3, "scope": "root", "reason_code": "OWNER_DRILL"})
    assert r.status_code == 200 and r.json()["audit"]["seq"] == 1
    reading = KillFiles(world.runtime.control_dir, "gap_hunter", engines=["gap_hunter", "options_clone"]).read()
    assert int(reading.state or 0) == 3 and reading.source == "root" and not reading.unreadable
    assert (world.runtime.control_dir / "ROOT").is_file()
    state = world.client.get("/control/state", headers=world.owner()).json()["kill"]
    assert state["root"]["state"] == 3 and state["engines"]["options_clone"]["state"] == 3
    engine = world.control("kill", {"state": 2, "scope": "engine", "engine": "options_clone"})
    assert engine.status_code == 200 and engine.json()["record"]["engine"] == "options_clone"


def test_kill_validates_its_request(world: World) -> None:
    for bad in (
        {"state": 4, "scope": "root"},
        {"state": 1, "scope": "engine"},
        {"state": 1, "scope": "root", "engine": "gap_hunter"},
        {"state": 1, "scope": "engine", "engine": "x"},
        {"state": 1, "scope": "root", "reason_code": "lower"},
    ):
        assert world.control("kill", bad).status_code == 422, bad
    assert (
        world.control("kill", {"state": 1, "scope": "engine", "engine": "nonexistent"}).json()["error"]
        == "UNKNOWN_ENGINE"
    )


def test_kill_never_lowers_a_state_without_a_clear(world: World) -> None:
    world.control("kill", {"state": 3, "scope": "root"})
    low = world.control("kill", {"state": 1, "scope": "root"})
    assert low.status_code == 409 and low.json()["error"] == "KILL_WOULD_LOWER"
    assert world.control("kill", {"state": 3, "scope": "root"}).status_code == 200  # the same state again is fine
    world.control("kill_clear", {"scope": "root", "reason_code": "REVIEWED"})
    assert world.control("kill", {"state": 1, "scope": "root"}).status_code == 200


def test_kill_clear_needs_a_reason_code_and_is_audited(world: World) -> None:
    world.control("kill", {"state": 1, "scope": "root"})
    for bad in ({"scope": "root"}, {"scope": "root", "reason_code": ""}, {"scope": "root", "reason_code": "no spaces"}):
        assert world.control("kill_clear", bad).status_code == 422, bad
    assert (
        not KillFiles(world.runtime.control_dir, "gap_hunter", engines=["gap_hunter", "options_clone"])
        .read()
        .entries_allowed
    )
    ok = world.control("kill_clear", {"scope": "root", "reason_code": "ALL_CHECKED"})
    assert ok.status_code == 200 and ok.json()["record"]["reason_code"] == "ALL_CHECKED"
    assert (
        KillFiles(world.runtime.control_dir, "gap_hunter", engines=["gap_hunter", "options_clone"])
        .read()
        .entries_allowed
    )
    assert actions(world) == ["kill", "step_up_used", "kill_clear"]


def test_a_kill_takes_effect_even_if_the_audit_chain_is_down(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a: Any, **_k: Any) -> Any:
        raise audit.AuditError("down")

    monkeypatch.setattr(audit, "append", broken)
    r = world.control("kill", {"state": 3, "scope": "root"})
    assert r.status_code == 200 and r.json()["audit"] is None
    assert (
        int(
            KillFiles(world.runtime.control_dir, "gap_hunter", engines=["gap_hunter", "options_clone"]).read().state
            or 0
        )
        == 3
    )
    assert (world.runtime.data_dir / "control-fallback.jsonl").is_file()  # spooled to a local chained file


def test_a_kill_that_cannot_be_written_is_an_error_not_a_success(world: World) -> None:
    world.runtime.control_dir.rmdir()
    world.runtime.control_dir.write_text("a file where the folder should be")
    r = world.control("kill", {"state": 1, "scope": "root"})
    assert r.status_code == 500 and r.json()["error"] == "KILL_WRITE_FAILED"


def test_the_state_says_when_the_control_folder_is_unreadable(world: World) -> None:
    world.runtime.control_dir.rmdir()
    k = world.client.get("/control/state", headers=world.owner()).json()["kill"]
    assert k["root"]["unreadable"] is True and k["root"]["state"] == 1  # unreadable is state 1, never 2 or 3


def test_disarm_is_audited_and_validates_the_contract(world: World) -> None:
    r = world.control("disarm", {"account_ref": "live-main"})
    assert r.status_code == 200 and r.json()["record"]["reason_code"] == "OWNER"
    assert contracts.errors("control", r.json()["record"]) == []
    assert world.control("disarm", {"account_ref": "nope"}).status_code == 422


def test_arm_must_expire_on_its_new_york_issue_day_by_1630(world: World) -> None:
    # now is 10:00 New York on 2026-12-01 (15:00Z): 16:30 is 21:30Z
    ok = world.arm(expires_at=dt.datetime(2026, 12, 1, 21, 30, tzinfo=dt.UTC).isoformat())
    assert ok.status_code == 200, ok.text
    world.control("disarm", {"account_ref": "live-main"})
    world.clock.advance(31)
    late = world.arm(expires_at=dt.datetime(2026, 12, 1, 21, 31, tzinfo=dt.UTC).isoformat())
    assert late.status_code == 422 and "ARM_AFTER_1630_ET" in late.json()["codes"]
    world.clock.advance(31)
    next_day = world.arm(expires_at=dt.datetime(2026, 12, 2, 13, 0, tzinfo=dt.UTC).isoformat())
    assert "ARM_NOT_SAME_NY_DAY" in next_day.json()["codes"]


def test_kill_clear_can_lower_a_kill_in_one_rename_and_both_records_are_audited(world: World) -> None:
    world.control("kill", {"state": 3, "scope": "root"})
    assert world.control("kill_clear", {"scope": "root", "reason_code": "STEP_DOWN", "lower_to": 3}).status_code == 422
    world.control("kill_clear", {"scope": "root", "reason_code": "STEP_DOWN", "lower_to": 1})
    assert (
        world.control("kill_clear", {"scope": "root", "reason_code": "AGAIN", "lower_to": 1}).status_code == 409
    )  # not lower
    world.clock.advance(30)  # each clear needs a new code
    assert world.control("kill_clear", {"scope": "root", "reason_code": "RESET"}).status_code == 200
    world.control("kill", {"state": 3, "scope": "root"})
    world.clock.advance(30)
    r = world.control("kill_clear", {"scope": "root", "reason_code": "STEP_DOWN", "lower_to": 1})
    assert r.status_code == 200 and r.json()["lowered_to"]["state"] == 1
    assert (
        int(
            KillFiles(world.runtime.control_dir, "gap_hunter", engines=["gap_hunter", "options_clone"]).read().state
            or 0
        )
        == 1
    )
    assert actions(world)[-4:] == ["kill", "step_up_used", "kill_clear", "kill"]


# ---- clearing a kill needs the step-up; setting one and disarming never do -------------------------------------------


def root_state(w: World) -> int:
    kf = KillFiles(w.runtime.control_dir, "gap_hunter", engines=["gap_hunter", "options_clone"])
    return int(kf.read().state or 0)


CLEAR = {"scope": "root", "reason_code": "CHECKED"}


def test_kill_clear_is_refused_without_the_step_up_code_or_with_a_wrong_one(world: World) -> None:
    world.control("kill", {"state": 2, "scope": "root"})
    missing = world.control("kill_clear", CLEAR, code=None)
    assert missing.status_code == 403 and missing.json()["error"] == "STEP_UP_REFUSED"
    assert missing.json()["codes"] == ["STEP_UP_MISSING"]
    wrong = world.control("kill_clear", CLEAR, code="000001" if world.code() != "000001" else "000002")
    assert wrong.status_code == 403 and wrong.json()["codes"] == ["STEP_UP_INVALID"]
    assert root_state(world) == 2  # the kill stands
    assert actions(world) == ["kill", "step_up_failed", "step_up_failed"]  # each refusal is in the chain
    assert world.control("kill_clear", CLEAR).status_code == 200 and root_state(world) == 0
    assert actions(world)[-2:] == ["step_up_used", "kill_clear"]  # the use of the code, then the clear


def test_kill_clear_step_up_code_is_single_use_and_shared_with_arming(world: World) -> None:
    world.control("kill", {"state": 1, "scope": "root"})
    code = world.code()
    assert world.control("kill_clear", CLEAR, code=code).status_code == 200
    world.control("kill", {"state": 1, "scope": "root"})
    again = world.control("kill_clear", CLEAR, code=code)  # the same code, still inside its window
    assert again.status_code == 403 and again.json()["codes"] == ["STEP_UP_REUSED"]
    assert root_state(world) == 1
    world.clock.advance(30)
    assert world.control("kill_clear", CLEAR).status_code == 200
    used = world.arm(code=world.code())  # the code that just cleared the kill cannot also arm
    assert used.status_code == 403 and "STEP_UP_REUSED" in used.json()["codes"]
    world.clock.advance(30)
    assert world.arm().status_code == 200


def test_a_kill_clear_refused_for_its_request_does_not_burn_the_step_up_code(world: World) -> None:
    world.control("kill", {"state": 1, "scope": "root"})
    unknown = world.control("kill_clear", {"scope": "engine", "engine": "nope", "reason_code": "X1"})
    assert unknown.status_code == 422 and unknown.json()["error"] == "UNKNOWN_ENGINE"
    not_lower = world.control("kill_clear", {**CLEAR, "lower_to": 1})
    assert not_lower.status_code == 409 and not_lower.json()["error"] == "KILL_NOT_LOWER"
    nothing_there = world.control(
        "kill_clear", {"scope": "engine", "engine": "gap_hunter", "reason_code": "X1", "lower_to": 1}
    )
    assert nothing_there.status_code == 409
    with world.state.session_factory() as s:
        assert s.get(StepUpState, 1).last_counter == 0  # type: ignore[union-attr]
    assert world.control("kill_clear", CLEAR).status_code == 200  # the same code still works


def test_kill_and_disarm_never_need_the_step_up_even_locked_or_without_its_secret(world: World) -> None:
    for _ in range(5):
        assert (
            world.control("kill_clear", CLEAR, code="000001" if world.code() != "000001" else "000002").status_code
            == 403
        )
    locked = world.control("kill_clear", CLEAR)  # the right code, refused while locked
    assert locked.status_code == 429 and locked.json()["error"] == "STEP_UP_LOCKED"
    assert world.control("kill", {"state": 3, "scope": "root"}, code=None).status_code == 200
    assert world.control("disarm", {"account_ref": "live-main"}, code=None).status_code == 200
    (world.runtime.secrets_dir / "qd_totp_secret").unlink()
    world.clock.advance(601)
    gone = world.control("kill_clear", CLEAR)
    assert gone.status_code == 503 and gone.json()["error"] == "STEP_UP_UNAVAILABLE"
    assert world.control("kill", {"state": 3, "scope": "engine", "engine": "gap_hunter"}, code=None).status_code == 200
    assert world.control("disarm", {"account_ref": "live-main"}, code=None).status_code == 200
    assert root_state(world) == 3


def test_kill_clear_is_refused_and_the_kill_stands_when_the_step_up_state_cannot_be_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    from quantdesk_api import control

    world.control("kill", {"state": 2, "scope": "root"})

    def down(*_a: Any, **_k: Any) -> Any:
        raise OperationalError("select", {}, Exception("down"))

    monkeypatch.setattr(control, "_verify_step_up", down)
    r = world.control("kill_clear", CLEAR)
    assert r.status_code == 503 and r.json()["error"] == "STEP_UP_UNAVAILABLE"
    assert root_state(world) == 2
    assert world.control("kill", {"state": 3, "scope": "root"}, code=None).status_code == 200  # the exit still works


def test_kill_clear_with_lower_to_on_an_unreadable_kill_file_is_refused_before_the_code_is_spent(world: World) -> None:
    world.control("kill", {"state": 3, "scope": "root"})
    (world.runtime.control_dir / "ROOT").write_text("not json")
    r = world.control("kill_clear", {**CLEAR, "lower_to": 1})
    assert r.status_code == 409 and r.json()["error"] == "KILL_NOT_LOWER"
    with world.state.session_factory() as s:
        assert s.get(StepUpState, 1).last_counter == 0  # type: ignore[union-attr]
    assert world.control("kill_clear", CLEAR).status_code == 200  # a plain clear removes it, with the same code


def test_nothing_is_cleared_and_no_code_is_spent_while_the_audit_chain_cannot_record_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.control("kill", {"state": 2, "scope": "root"})

    def broken(*_a: Any, **_k: Any) -> Any:
        raise audit.AuditError("down")

    with monkeypatch.context() as m:  # only this patch ends with the block; the no-network guard stays on
        m.setattr(audit, "append", broken)
        for code in ("000001" if world.code() != "000001" else "000002", world.code()):  # a wrong code, then the right
            r = world.control("kill_clear", CLEAR, code=code)
            assert r.status_code == 503 and r.json()["error"] == "AUDIT_UNAVAILABLE"
        assert root_state(world) == 2
        with world.state.session_factory() as s:
            assert s.get(StepUpState, 1).last_counter == 0  # type: ignore[union-attr]
        assert world.control("kill", {"state": 3, "scope": "root"}, code=None).status_code == 200  # setting still works
    assert world.control("kill_clear", CLEAR).status_code == 200 and root_state(world) == 0
    assert actions(world)[-2:] == ["step_up_used", "kill_clear"]


def test_a_database_error_while_recording_the_use_leaves_the_kill_and_the_code(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    world.control("kill", {"state": 2, "scope": "root"})
    code = world.code()

    def down(*_a: Any, **_k: Any) -> Any:
        raise OperationalError("insert", {}, Exception("down"))

    with monkeypatch.context() as m:
        m.setattr(audit, "append", down)
        r = world.control("kill_clear", CLEAR, code=code)
        assert r.status_code == 503 and r.json()["error"] == "STEP_UP_UNAVAILABLE" and root_state(world) == 2
    with world.state.session_factory() as s:
        assert s.get(StepUpState, 1).last_counter == 0  # type: ignore[union-attr]  # rolled back with the row
    assert "step_up_used" not in actions(world)
    assert world.control("kill_clear", CLEAR, code=code).status_code == 200 and root_state(world) == 0


def test_a_kill_file_error_after_the_code_is_spent_keeps_it_spent_and_on_record(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quantdesk_core.kill import KillError

    world.control("kill", {"state": 2, "scope": "root"})
    code = world.code()

    def refused(*_a: Any, **_k: Any) -> Any:
        raise KillError("KILL_CLEAR_FAILED", "PermissionError")

    with monkeypatch.context() as m:
        m.setattr(KillFiles, "clear", refused)
        r = world.control("kill_clear", CLEAR, code=code)
        assert r.status_code == 500 and r.json()["error"] == "KILL_CLEAR_FAILED" and root_state(world) == 2
    assert actions(world)[-1] == "step_up_used"  # the use is on the chain; no `kill_clear` row follows it
    with world.state.session_factory() as s:
        assert s.get(StepUpState, 1).last_counter > 0  # type: ignore[union-attr]
    again = world.control("kill_clear", CLEAR, code=code)
    assert again.status_code == 403 and again.json()["codes"] == ["STEP_UP_REUSED"] and root_state(world) == 2
    world.clock.advance(30)
    assert world.control("kill_clear", CLEAR).status_code == 200 and root_state(world) == 0


@pytest.mark.parametrize(
    "doc",
    [
        {"state": 3},  # a number, but not a kill record
        "wrong-scope",  # a valid record, written for an engine, sitting in the root file
    ],
)
def test_lowering_a_kill_file_core_would_not_trust_is_refused_before_the_code_is_spent(world: World, doc: Any) -> None:
    world.control("kill", {"state": 3, "scope": "engine", "engine": "gap_hunter"})
    root = world.runtime.control_dir / "ROOT"
    if doc == "wrong-scope":
        root.write_text((world.runtime.control_dir / "gap_hunter").read_text())
    else:
        root.write_text(json.dumps(doc))
    r = world.control("kill_clear", {**CLEAR, "lower_to": 1})
    assert r.status_code == 409 and r.json()["error"] == "KILL_NOT_LOWER"
    with world.state.session_factory() as s:
        assert s.get(StepUpState, 1).last_counter == 0  # type: ignore[union-attr]
    assert "step_up_used" not in actions(world)


def test_kill_clear_is_refused_when_the_code_cannot_be_recorded_as_used(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    from quantdesk_api import control

    world.control("kill", {"state": 1, "scope": "root"})

    def down(*_a: Any, **_k: Any) -> Any:
        raise OperationalError("update", {}, Exception("down"))

    monkeypatch.setattr(control, "_consume_step_up", down)
    r = world.control("kill_clear", CLEAR)
    assert r.status_code == 503 and r.json()["error"] == "STEP_UP_UNAVAILABLE" and root_state(world) == 1


def test_the_code_that_armed_cannot_clear_a_kill_and_failed_clears_lock_arming_too(world: World) -> None:
    code = world.code()
    assert world.arm(code=code).status_code == 200
    world.control("kill", {"state": 1, "scope": "root"})
    used = world.control("kill_clear", CLEAR, code=code)
    assert used.status_code == 403 and used.json()["codes"] == ["STEP_UP_REUSED"] and root_state(world) == 1
    for _ in range(4):  # with the reuse above: five failures
        world.control("kill_clear", CLEAR, code=None)
    world.control("disarm", {"account_ref": "live-main"})
    world.clock.advance(30)
    locked = world.arm()
    assert locked.status_code == 429 and locked.json()["error"] == "STEP_UP_LOCKED"


# ---- the fallback journal is never recreated on the way (N7) ---------------------------------------------------------


def _audit_down(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a: Any, **_k: Any) -> Any:
        raise audit.AuditError("down")

    monkeypatch.setattr(audit, "append", broken)


def test_n7_a_missing_fallback_journal_is_refused_not_recreated(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    path = world.runtime.data_dir / "control-fallback.jsonl"
    path.unlink()
    _audit_down(monkeypatch)
    r = world.control("kill", {"state": 3, "scope": "root"})
    assert r.status_code == 503 and r.json()["codes"] == ["FALLBACK_JOURNAL_MISSING", "EFFECT_APPLIED"]
    assert (
        int(
            KillFiles(world.runtime.control_dir, "gap_hunter", engines=["gap_hunter", "options_clone"]).read().state
            or 0
        )
        == 3
    )  # the kill itself stood
    assert not path.exists()  # and nothing quietly started a new journal
    with pytest.raises(audit.JournalMissingError):
        audit.chained_write(path, {"x": 1})
    path.write_text("")  # an empty file is as bad as a missing one
    with pytest.raises(audit.JournalMissingError):
        audit.chained_write(path, {"x": 1})


def test_n7_the_health_aggregate_shows_a_missing_journal(world: World) -> None:
    (world.runtime.data_dir / "control-fallback.jsonl").unlink()
    api = world.client.get("/health", headers=world.owner()).json()["api"]
    check = next(c for c in api["checks"] if c["name"] == "journals")
    assert check["status"] == "down" and check["code"] == "FALLBACK_JOURNAL_MISSING"


def test_n7_init_creates_a_journal_only_when_absent(tmp_path: Path) -> None:
    path = tmp_path / "j.jsonl"
    assert audit.init_journal(path, {"init": 1}) is True
    audit.chained_write(path, {"a": 1})
    assert audit.init_journal(path, {"init": 2}) is False  # never restarted over an existing one
    assert len(path.read_text().splitlines()) == 2


def test_n7_serve_init_flag_is_the_only_way_the_entry_point_creates_them(monkeypatch: pytest.MonkeyPatch) -> None:
    from quantdesk_api import __main__ as entry

    assert entry.main(["serve", "--bogus"]) == 2 and entry.main(["anchor", "--init"]) == 2
    monkeypatch.setenv("QD_API_CONFIG", "/nonexistent.json")
    assert entry.main(["serve", "--init"]) == 1  # accepted as a flag; stops on the missing policy file


# ---- close_delivery ----------------------------------------------------------------------------------------------------


def test_close_delivery_is_audited_like_a_kill_and_read_from_the_state(world: World) -> None:
    body = {"engine": "execution", "symbol_ref": "dlv-20261201-0001", "qty": 2}
    assert world.client.post("/control/close_delivery", json=body).status_code == 401
    machine = world.sign("gateway-1", json.dumps(body).encode())
    assert (
        world.client.post("/control/close_delivery", content=json.dumps(body).encode(), headers=machine).status_code
        == 403
    )
    r = world.client.post("/control/close_delivery", json=body, headers=world.owner())
    assert r.status_code == 200 and r.json()["record"]["type"] == "close_delivery"
    assert actions(world) == ["close_delivery"]
    state = world.get("/control/state", "gateway-1").json()
    assert state["close_deliveries"] == [
        {
            "seq": 1,
            "hash": r.json()["audit"]["hash"],
            "engine": "execution",
            "symbol_ref": "dlv-20261201-0001",
            "qty": 2.0,
            "ts": r.json()["record"]["ts"],
        }
    ]
    world.clock.advance(25 * 3600)  # older than 24 h drops out of the list; the audit row stays
    assert world.get("/control/state", "gateway-1").json()["close_deliveries"] == []


def test_close_delivery_validates_and_never_logs_the_delivery_id(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    for bad in (
        {"engine": "execution", "symbol_ref": "has space", "qty": 1},
        {"engine": "execution", "symbol_ref": "AAPL 261218C00200000", "qty": 1},
        {"engine": "execution", "symbol_ref": "d-1", "qty": 0},
        {"engine": "mystery_bot", "symbol_ref": "d-1", "qty": 1},
        {"engine": "gap_hunter", "symbol_ref": "d-1", "qty": 1, "extra": 1},
    ):
        assert world.control("close_delivery", bad).status_code == 422, bad
    assert (
        world.control("close_delivery", {"engine": "gap_hunter", "symbol_ref": "dlv-secret-id", "qty": 1}).status_code
        == 200
    )
    _audit_down(monkeypatch)
    down = world.control("close_delivery", {"engine": "execution", "symbol_ref": "d-2", "qty": 1})
    assert (
        down.status_code == 503 and down.json()["error"] == "AUDIT_UNAVAILABLE"
    )  # the row is the effect: no row, no request
