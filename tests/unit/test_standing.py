"""The owner's standing yes for the paper account and its revoke, against the real app, audit chain and kill files.

The helpers here build a paper api with one account, the key of the nightly request and a folder for the night's
decision; the other `test_standing_*` modules use them by name."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from typing import Any

import pytest
from quantdesk_core.clock import ET
from quantdesk_core.config import Environment
from quantdesk_core.kill import KillFiles, KillState
from sqlalchemy import select

from quantdesk_api import audit
from quantdesk_api.models import AuditRow, StepUpState
from tests.conftest import DEFAULT_SCOPES, World
from tests.unit.test_d032 import _on

EVE = dt.datetime(2026, 11, 30, 10, 0, tzinfo=ET)  # the owner's daytime call, the day before
NIGHT = dt.datetime(2026, 12, 1, 9, 48, tzinfo=ET)  # a Tuesday: the first second of the request's window
REF = "paper-main"
FIGURES = ("budgets", "per_trade_max_loss_usd", "per_day_max_loss_usd", "per_week_max_loss_usd", "max_positions",
           "max_gross_usd")  # fmt: skip


def touch(w: World, at: dt.datetime) -> None:
    """The kill folder's mtime is real time; the test clock is not. Put the folder's last change on the test clock."""
    os.utime(w.runtime.control_dir, (at.timestamp(), at.timestamp()))


def at(w: World, t: dt.datetime) -> None:
    w.clock.t = t.astimezone(dt.UTC)


def grant_body(w: World, **over: Any) -> dict[str, Any]:
    body = {k: v for k, v in w.arm_body(account_ref=REF, env="paper").items() if k != "expires_at"}
    return {**body, **over}


def _owner_headers(w: World, code: str | None, headers: dict[str, str] | None) -> dict[str, str]:
    return {**w.owner(), "x-qd-step-up": w.code() if code is None else code} if headers is None else headers


def grant(w: World, code: str | None = None, headers: dict[str, str] | None = None, **over: Any) -> Any:
    return w.client.post(
        "/control/standing_grant", json=grant_body(w, **over), headers=_owner_headers(w, code, headers)
    )


def revoke(w: World, code: str | None = None, headers: dict[str, str] | None = None, ref: str = REF) -> Any:
    return w.client.post(
        "/control/standing_revoke", json={"account_ref": ref}, headers=_owner_headers(w, code, headers)
    )


def setup(world: World, env: str = "paper", ref: str = REF) -> World:
    """A paper api with one account, a key for the nightly request and a decisions folder; the clock on the eve."""
    w = _on(world, env, [ref])
    gateway = {**DEFAULT_SCOPES["keys"]["gateway-1"]}
    gateway["ingest"] = [*gateway["ingest"], "arm_taken"]
    keys = {**DEFAULT_SCOPES["keys"], "gateway-1": gateway, "auto-arm": {"control": ["auto_arm"], "read": ["control"]}}
    w.runtime.scopes_path.write_text(json.dumps({"keys": keys}))
    w.keys["auto-arm"] = "k" * 48
    (w.runtime.secrets_dir / "qd_ingest_keys").write_text(json.dumps(w.keys))
    decisions = w.runtime.data_dir.parent / "decisions"
    decisions.mkdir(exist_ok=True)
    object.__setattr__(w.runtime, "decisions_dir", decisions)
    w.scopes = {**w.scopes}  # this world's own dict, never conftest's DEFAULT_SCOPES
    touch(w, EVE - dt.timedelta(days=1))
    at(w, EVE)
    return w


@pytest.fixture
def w(world: World) -> World:
    return setup(world)


def rows(w: World, *actions: str) -> list[AuditRow]:
    with w.state.session_factory() as s:
        return list(s.execute(select(AuditRow).where(AuditRow.action.in_(actions)).order_by(AuditRow.seq)).scalars())


def payload(row: AuditRow) -> dict[str, Any]:
    out: dict[str, Any] = json.loads(row.payload)
    return out


def owner_state(w: World) -> dict[str, Any]:
    r = w.client.get("/control/state", headers=w.owner())
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


def counter(w: World) -> int:
    with w.state.session_factory() as s:
        row = s.get(StepUpState, 1)
        assert row is not None
        return int(row.last_counter)


def kf(w: World) -> KillFiles:
    return KillFiles(w.runtime.control_dir, "options_clone", engines=w.state.config.engines)


def known_hash(body: dict[str, Any]) -> str:
    """The hash of the six figures as the host spells them: plain `json.dumps`, sorted keys, no spaces, an integral
    amount written as an integer. Written out here, not taken from the api."""

    def spell(x: Any) -> Any:
        if isinstance(x, float) and x.is_integer():
            return int(x)
        if isinstance(x, list):
            return [spell(v) for v in x]
        if isinstance(x, dict):
            return {k: spell(v) for k, v in x.items()}
        return x

    six = {k: spell(body[k]) for k in FIGURES}
    return hashlib.sha256(json.dumps(six, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# ---- the standing yes ----------------------------------------------------------------------------------------------
def test_grant_is_one_chained_row_and_arms_nothing(w: World) -> None:
    r = grant(w)
    assert r.status_code == 200, r.text
    (row,) = rows(w, "standing_grant")
    rec = payload(row)["record"]
    assert r.json()["record"] == rec and r.json()["audit"] == {"seq": row.seq, "hash": row.hash}
    assert rec["account_ref"] == REF == row.account_ref and row.actor == "owner" and payload(row)["via"] == "access"
    assert rec["env"] == "paper"
    assert {k: rec[k] for k in FIGURES} == {k: grant_body(w)[k] for k in FIGURES}
    assert rec["figures_sha256"] == known_hash(grant_body(w))
    assert dt.datetime.fromisoformat(rec["ts"]) == w.clock.t
    assert rows(w, "arm") == [] and owner_state(w)["arms"][0]["armed"] is False
    with w.state.session_factory() as s:
        assert audit.verify(s) == []


def test_the_figures_hash_has_one_spelling_for_one_value(w: World) -> None:
    """2.0 and 2 are one amount: the host and the api must hash them alike, or no night would ever match."""
    whole = grant(w, per_trade_max_loss_usd=10, max_gross_usd=150).json()["record"]["figures_sha256"]
    w.clock.advance(60)
    floats = grant(w, per_trade_max_loss_usd=10.0, max_gross_usd=150.0).json()["record"]["figures_sha256"]
    assert whole == floats == known_hash(grant_body(w))
    w.clock.advance(60)
    other = grant(w, per_trade_max_loss_usd=10.5).json()["record"]["figures_sha256"]
    assert other == known_hash(grant_body(w, per_trade_max_loss_usd=10.5)) != whole


def test_paper_is_a_literal_of_the_grant(w: World) -> None:
    from quantdesk_api import standing

    assert standing.PAPER == "paper" == Environment.PAPER.value
    assert standing.GrantRequest.model_fields["env"].annotation.__args__ == ("paper",)  # type: ignore[union-attr]


@pytest.mark.parametrize("key", ["gateway-1", "auto-arm", "console"])
def test_grant_and_revoke_refuse_every_machine_key(w: World, key: str) -> None:
    for path in ("standing_grant", "standing_revoke"):
        r = w.post(f"/control/{path}", grant_body(w), key)
        assert r.status_code == 403 and r.json()["error"] == "MACHINE_KEY_REFUSED"
        signed = w.sign(key, b"{}")
        both = w.client.post(
            f"/control/{path}", json=grant_body(w), headers={**w.owner(), "x-qd-step-up": w.code(), **signed}
        )
        assert both.status_code == 403 and both.json()["error"] == "MACHINE_KEY_REFUSED"
        lone = w.client.post(f"/control/{path}", json=grant_body(w), headers={**w.owner(), "x-qd-key-id": key})
        assert lone.status_code == 403  # the owner's token beside any machine header helps nobody
    assert rows(w, "standing_grant", "standing_revoke", "grant_refused") == [] and counter(w) == 0


@pytest.mark.parametrize("path", ["standing_grant", "standing_revoke"])
def test_grant_and_revoke_need_the_owner(w: World, path: str) -> None:
    for headers in ({}, {"x-qd-step-up": w.code()}, {**w.owner(email="other@example.com"), "x-qd-step-up": w.code()}):
        r = w.client.post(f"/control/{path}", json=grant_body(w), headers=headers)
        assert r.status_code in (401, 403) and r.json()["error"] != "MACHINE_KEY_REFUSED", r.text
    assert rows(w, "standing_grant", "standing_revoke") == [] and counter(w) == 0


def test_grant_needs_a_fresh_code_and_a_code_is_good_once_across_arm_and_grant(w: World) -> None:
    missing = grant(w, headers=w.owner())
    assert missing.status_code == 403 and missing.json()["codes"] == ["STEP_UP_MISSING"]
    wrong = grant(w, code="000000")
    assert wrong.status_code == 403 and wrong.json()["codes"] == ["STEP_UP_INVALID"]
    code = w.code()
    assert grant(w, code=code).status_code == 200
    again = grant(w, code=code)
    assert again.status_code == 403 and "STEP_UP_REUSED" in again.json()["codes"]
    assert w.arm(code=code, account_ref=REF, env="paper").status_code == 403
    assert revoke(w, code=code).status_code == 403
    assert len(rows(w, "standing_grant")) == 1 and rows(w, "arm", "standing_revoke") == []


def test_a_code_spent_on_an_arming_does_not_grant(w: World) -> None:
    code = w.code()
    assert w.arm(code=code, account_ref=REF, env="paper").status_code == 200
    r = grant(w, code=code)
    assert r.status_code == 403 and "STEP_UP_REUSED" in r.json()["codes"] and rows(w, "standing_grant") == []


def test_five_wrong_codes_lock_the_grant_as_they_lock_the_arming(w: World) -> None:
    for _ in range(5):
        assert grant(w, code="000000").status_code == 403
    locked = grant(w)
    assert locked.status_code == 429 and locked.json()["error"] == "STEP_UP_LOCKED"
    assert revoke(w).status_code == 429 and rows(w, "standing_grant", "standing_revoke") == []


def test_a_live_api_refuses_a_grant(world: World) -> None:
    lv = setup(world, "live", "live-main")
    r = grant(lv, account_ref="live-main")  # the body says paper: the api's own account is not
    assert r.status_code == 422 and "AUTO_NOT_PAPER" in r.json()["codes"], r.text
    as_live = grant(lv, account_ref="live-main", env="live")  # and the route has no word for any other environment
    assert as_live.status_code == 422 and as_live.json()["error"] == "INVALID"
    assert rows(lv, "standing_grant") == [] and counter(lv) == 0


def test_a_paper_api_refuses_a_grant_that_names_another_environment(w: World) -> None:
    r = grant(w, env="live")
    assert r.status_code == 422 and r.json()["error"] == "INVALID"
    assert rows(w, "standing_grant") == [] and counter(w) == 0


@pytest.mark.parametrize(
    ("over", "want"),
    [
        ({"per_day_max_loss_usd": 51}, "PER_DAY_LOSS_ABOVE_CEILING"),
        ({"max_positions": 0}, "ARM_ZERO_LIMIT"),
        ({"max_gross_usd": 0.5}, "ARM_ZERO_LIMIT"),
        ({"account_ref": "other-main"}, "UNKNOWN_ACCOUNT_REF"),
        ({"budgets": [{"engine": "gap_hunter", "usd": 101}]}, "BUDGET_ABOVE_CEILING"),
        ({"budgets": [{"engine": "nobody", "usd": 5}]}, "UNKNOWN_ENGINE"),
        ({"per_trade_max_loss_usd": 20, "per_day_max_loss_usd": 15}, "ARM_INVALID"),
    ],
)
def test_grant_outside_the_owners_limits_is_refused_and_recorded(w: World, over: dict[str, Any], want: str) -> None:
    r = grant(w, **over)
    assert r.status_code == 422 and r.json()["error"] == "GRANT_REFUSED" and want in r.json()["codes"], r.text
    assert rows(w, "standing_grant") == [] and counter(w) == 0  # refused before the code is spent
    (refusal,) = rows(w, "grant_refused")
    assert want in payload(refusal)["codes"] and refusal.actor == "owner"
    with w.state.session_factory() as s:
        assert audit.verify(s) == []


def test_grant_is_refused_while_a_kill_is_in_force(w: World) -> None:
    kf(w).set(KillState.NO_ENTRIES, "root", "host", "HOST", w.clock.t)
    r = grant(w)
    assert r.status_code == 422 and "KILL_IN_FORCE" in r.json()["codes"] and rows(w, "standing_grant") == []


def test_a_new_grant_while_one_stands_is_accepted_with_a_later_time(w: World) -> None:
    """The owner switching on again (a stop of the order service the api never heard of): no revoke first."""
    first = grant(w)
    assert first.status_code == 200, first.text
    w.clock.advance(3600)
    second = grant(w, max_positions=1)
    assert second.status_code == 200, second.text
    a, b = rows(w, "standing_grant")
    assert rows(w, "standing_revoke") == [] and b.seq > a.seq
    t1, t2 = (dt.datetime.fromisoformat(payload(r)["record"]["ts"]) for r in (a, b))
    assert t2 - t1 == dt.timedelta(hours=1) and payload(b)["record"]["max_positions"] == 1
    assert payload(a)["record"]["figures_sha256"] != payload(b)["record"]["figures_sha256"]


def test_a_grant_that_cannot_be_recorded_is_refused_and_its_code_is_not_spent(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = audit.append

    def broken(s: Any, **kw: Any) -> Any:
        if kw["action"] == "standing_grant":
            raise audit.AuditError("x")
        return real(s, **kw)

    monkeypatch.setattr(audit, "append", broken)
    r = grant(w)
    assert r.status_code == 503 and r.json()["error"] == "AUDIT_UNAVAILABLE"
    assert rows(w, "standing_grant") == [] and counter(w) == 0


# ---- its revoke ----------------------------------------------------------------------------------------------------
def test_revoke_needs_the_code_and_is_one_chained_row(w: World) -> None:
    assert grant(w).status_code == 200
    w.clock.advance(60)
    missing = revoke(w, headers=w.owner())
    assert missing.status_code == 403 and missing.json()["codes"] == ["STEP_UP_MISSING"]
    assert revoke(w, code="000000").status_code == 403 and rows(w, "standing_revoke") == []
    code = w.code()
    r = revoke(w, code=code)
    assert r.status_code == 200, r.text
    (row,) = rows(w, "standing_revoke")
    assert row.actor == "owner" and row.account_ref == REF and r.json()["audit"] == {"seq": row.seq, "hash": row.hash}
    assert revoke(w, code=code).status_code == 403 and len(rows(w, "standing_revoke")) == 1
    with w.state.session_factory() as s:
        assert audit.verify(s) == []


def test_revoke_of_an_account_that_is_not_the_apis_is_refused(w: World) -> None:
    r = revoke(w, ref="other-main")
    assert r.status_code == 422 and "UNKNOWN_ACCOUNT_REF" in r.json()["codes"]
    assert rows(w, "standing_revoke") == [] and counter(w) == 0


def test_revoke_takes_no_other_field(w: World) -> None:
    r = w.client.post(
        "/control/standing_revoke",
        json={"account_ref": REF, "env": "paper"},
        headers={**w.owner(), "x-qd-step-up": w.code()},
    )
    assert r.status_code == 422 and r.json()["error"] == "INVALID" and rows(w, "standing_revoke") == []
