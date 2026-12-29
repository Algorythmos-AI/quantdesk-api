"""The owner's standing yes for the paper account and its revoke, against the real app, audit chain and kill files.

The helpers here build a paper api with one account, the key of the nightly request and a folder for the night's
decision; the other `test_standing_*` modules use them by name."""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from quantdesk_core.clock import ET
from quantdesk_core.config import Environment
from quantdesk_core.kill import KillFiles, KillState
from sqlalchemy import select

from quantdesk_api import audit, control, scopes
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
    for word in ("arm_taken", "auto_suspended"):
        if word in scopes.DOCS:  # a word the api does not know voids the whole scopes file
            gateway["ingest"] = [*gateway["ingest"], word]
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


# ---- a night on which everything the api reads for itself is green ---------------------------------------------------
ITEMS = ("session_today", "previous_reconcile_ok", "last_score_ok", "no_reconcile_block", "no_latch", "no_kill",
         "no_off_file", "not_suspended", "pager_passed_today", "gateway_ready", "reconcile_clean", "bot_running",
         "arm_window_check_passed", "pipeline_check_passed", "account_flat", "no_working_order", "figures_match",
         "images_approved", "deploy_lock_free", "disk_ok", "clock_ok")  # fmt: skip
DECISION_SCHEMA = "quantdesk-infra/arm-decision@1"
HALF_DAYS = {dt.date(2026, 11, 27): dt.time(13, 0), dt.date(2026, 12, 24): dt.time(13, 0)}
CLOSED = {dt.date(2026, 11, 26), dt.date(2026, 12, 25), dt.date(2026, 7, 3)}


def today(w: World) -> dt.date:
    return w.clock.t.astimezone(ET).date()


def close_of(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, HALF_DAYS.get(day, dt.time(16, 0)), tzinfo=ET)


def sessions(first: dt.date, last: dt.date) -> list[dict[str, Any]]:
    out, d = [], first
    while d <= last:
        if d.weekday() < 5 and d not in CLOSED:
            out.append(
                {
                    "date": d.isoformat(),
                    "open": dt.datetime.combine(d, dt.time(9, 30), tzinfo=ET).isoformat(),
                    "close": close_of(d).isoformat(),
                    "half_day": d in HALF_DAYS,
                }
            )
        d += dt.timedelta(days=1)
    return out


def market(w: World, answer: httpx.Response | None = None, **day: Any) -> list[httpx.Request]:
    """market-data's calendar for the api: the sessions around the clock's day, or one fixed answer. `day` changes
    fields of today's session. Returns the list the requests are added to."""
    first, last = today(w) - dt.timedelta(days=15), today(w) + dt.timedelta(days=15)
    rows = [{**x, **day} if x["date"] == today(w).isoformat() else x for x in sessions(first, last)]
    body = {
        "covers": {"start": first.isoformat(), "end": last.isoformat()},
        "fetched_at": w.clock.t.isoformat(),
        "sessions": rows,
    }
    seen: list[httpx.Request] = []

    def handler(q: httpx.Request) -> httpx.Response:
        seen.append(q)
        return answer if answer is not None else httpx.Response(200, json=body)

    object.__setattr__(w.state, "calendar_transport", httpx.MockTransport(handler))
    return seen


def decision(w: World, **over: Any) -> dict[str, Any]:
    """Tonight's decision as root writes it, all green, eight minutes old (decided at 09:40, asked for at 09:48)."""
    now, day = w.clock.t, today(w)
    doc = {
        "schema": DECISION_SCHEMA,
        "ny_date": day.isoformat(),
        "account_ref": REF,
        "ts": (now - dt.timedelta(minutes=8)).isoformat(),
        "green": True,
        "red": [],
        "items": dict.fromkeys(ITEMS, True),
        "figures_sha256": w.scopes.get("sha", "0" * 64),
        "session_kind": "half" if day in HALF_DAYS else "full",
        "session_close": close_of(day).isoformat(),
        "evidence": {name: {"value": "ok", "source": "a file", "age_s": 3} for name in ITEMS},
    }
    return {**doc, **over}


def decision_path(w: World, day: dt.date | None = None) -> Path:
    return w.runtime.decisions_dir / f"{(day or today(w)).isoformat()}.json"


def decide(w: World, doc: dict[str, Any] | str | None, day: dt.date | None = None) -> None:
    p = decision_path(w, day)
    if doc is None:
        p.unlink(missing_ok=True)
    else:
        p.write_text(doc if isinstance(doc, str) else json.dumps(doc))


def ready(w: World) -> None:
    """Everything the api reads for itself is green at the clock's time."""
    market(w)
    decide(w, decision(w))


def night_at(world: World, when: dt.datetime) -> World:
    """The owner's yes at 10:00 the day before, then `when` with everything green."""
    w = setup(world)
    eve = (when - dt.timedelta(days=1)).replace(hour=10, minute=0, second=0)
    touch(w, eve - dt.timedelta(days=1))  # the kill folder last changed before the yes
    at(w, eve)
    r = grant(w)
    assert r.status_code == 200, r.text
    w.scopes["sha"] = r.json()["record"]["figures_sha256"]
    at(w, when)
    ready(w)
    return w


def ask(w: World, key_id: str = "auto-arm", ts: int | None = None, **over: Any) -> Any:
    body = {"account_ref": REF, "ny_date": today(w).isoformat(), "figures_sha256": w.scopes.get("sha", "0" * 64),
            **over}  # fmt: skip
    return w.post("/control/auto_arm", body, key_id, ts=ts)


def state(w: World) -> dict[str, Any]:
    """`/control/state` read with the requester's own key: what the host's unit has."""
    r = w.get("/control/state", "auto-arm")
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


def armed(w: World) -> bool:
    return bool(state(w)["arms"][0]["armed"])


def codes(r: Any) -> list[str]:
    return list(r.json().get("codes") or [])


def at_ny(w: World, hh: int, mm: int, ss: int = 0) -> None:
    at(w, w.clock.t.astimezone(ET).replace(hour=hh, minute=mm, second=ss, microsecond=0))


TAKE_SCHEMA = "quantdesk/arm_taken@1"


def arm_tonight(w: World) -> dict[str, Any]:
    """Tonight's automatic arming, as the request's answer gives it: the record and its audit row (`audit.seq`)."""
    r = ask(w)
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


def take_body(w: World, arming: dict[str, Any], taken: bool, *why: str) -> dict[str, Any]:
    """The order service names the arming as it was served to it: the account and the record's own `issued_at`."""
    rec = arming.get("record", arming)
    return {"schema": TAKE_SCHEMA, "account_ref": rec["account_ref"], "ny_date": today(w).isoformat(),
            "issued_at": rec["issued_at"], "taken": taken, "codes": list(why), "ts": w.clock.t.isoformat()}  # fmt: skip


def take(w: World, arming: dict[str, Any], taken: bool, *why: str, key_id: str = "gateway-1", **over: Any) -> Any:
    """The order service's report that it took, or refused, the arming."""
    return w.post("/ingest/arm_taken", {**take_body(w, arming, taken, *why), **over}, key_id)


def auto(w: World) -> dict[str, Any]:
    out: dict[str, Any] = state(w)["auto"]
    return out


def outcome(w: World) -> Any:
    return auto(w)["outcome"]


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


def in_time[T](p: Path, call: Callable[[], T], writer: int | None = None) -> T:
    """`call()`, with a pipe at `p`, answers within 20 s. A reader the pipe holds is let go again, so that the test ends
    and fails; `writer` is the test's own descriptor on the pipe, closed here."""
    out: list[T] = []
    th = threading.Thread(target=lambda: out.append(call()), daemon=True)
    th.start()
    th.join(20)
    held = th.is_alive()
    if writer is not None:
        os.close(writer)
    while th.is_alive():
        with contextlib.suppress(OSError):
            os.close(os.open(p, os.O_WRONLY | os.O_NONBLOCK))
        time.sleep(0.05)
    assert not held, "a pipe held the reader"
    return out[0]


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

    assert control.AUTO_ENV == "paper" == Environment.PAPER.value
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
    assert len(rows(w, "standing_grant")) == 1 and rows(w, "arm") == []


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
    assert rows(w, "standing_grant") == []
    assert revoke(w, headers=w.owner()).status_code == 200  # off is never locked: it needs no code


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
def test_revoke_needs_no_code_and_is_one_chained_row(w: World) -> None:
    assert grant(w).status_code == 200
    w.clock.advance(60)
    r = revoke(w, headers=w.owner())  # the signed-in owner, and nothing else
    assert r.status_code == 200, r.text
    (row,) = rows(w, "standing_revoke")
    assert row.actor == "owner" and row.account_ref == REF
    assert r.json() == {
        "record": {"schema": "quantdesk-api/standing_revoke@1", "type": "standing_revoke", "account_ref": REF,
                   "actor": "owner", "ts": "2026-11-30T15:01:00+00:00"},
        "audit": {"seq": row.seq, "hash": row.hash},
        "was_granted": True,
    }  # fmt: skip
    assert payload(row) == {"record": r.json()["record"], "via": "access"} and counter(w) == counter_after_one_grant(w)
    with w.state.session_factory() as s:
        assert audit.verify(s) == []


def counter_after_one_grant(w: World) -> int:
    """The step-up counter the one grant left: a revoke never moves it."""
    from quantdesk_api import totp

    return totp.counter_for(EVE)


def test_revoke_with_nothing_granted_is_accepted_says_so_and_is_audited(w: World) -> None:
    r = revoke(w, headers=w.owner())
    assert r.status_code == 200 and r.json()["was_granted"] is False, r.text
    w.clock.advance(5)
    again = revoke(w, headers=w.owner())
    assert again.status_code == 200 and again.json()["was_granted"] is False
    assert len(rows(w, "standing_revoke")) == 2 and counter(w) == 0
    assert grant(w).status_code == 200  # and it stands in the way of nothing
    assert revoke(w, headers=w.owner()).json()["was_granted"] is True
    assert revoke(w, headers=w.owner()).json()["was_granted"] is False


def test_revoke_ignores_a_code_it_was_sent(w: World) -> None:
    assert grant(w).status_code == 200
    spent = counter(w)
    w.clock.advance(60)
    for code in ("000000", "not a code", w.code()):
        r = revoke(w, code=code)
        assert r.status_code == 200, r.text
    assert counter(w) == spent and rows(w, "step_up_failed") == [] and len(rows(w, "standing_revoke")) == 3


def test_revoke_works_while_the_code_is_locked_out(w: World) -> None:
    assert grant(w).status_code == 200
    w.clock.advance(60)
    for _ in range(5):
        assert grant(w, code="000000").status_code == 403
    assert grant(w).status_code == 429
    r = revoke(w, headers=w.owner())
    assert r.status_code == 200 and r.json()["was_granted"] is True


@pytest.mark.parametrize("who", ["nobody", "machine", "another_audience", "expired"])
def test_revoke_by_anyone_but_the_owner_is_refused(w: World, who: str) -> None:
    assert grant(w).status_code == 200
    body = {"account_ref": REF}
    if who == "nobody":
        r = w.client.post("/control/standing_revoke", json=body)
        assert r.status_code == 401
    elif who == "machine":
        for key in ("gateway-1", "auto-arm", "console"):
            r = w.post("/control/standing_revoke", body, key)
            assert r.status_code == 403 and r.json()["error"] == "MACHINE_KEY_REFUSED", key
        both = {**w.sign("gateway-1", json.dumps(body).encode()), **w.owner()}
        assert w.client.post("/control/standing_revoke", json=body, headers=both).status_code == 403
    elif who == "another_audience":
        r = w.client.post("/control/standing_revoke", json=body, headers=w.owner(aud=["someone-else"]))
        assert r.status_code == 401
    else:
        r = w.client.post("/control/standing_revoke", json=body, headers=w.owner(exp=int(w.clock.ts) - 60))
        assert r.status_code == 401
    assert rows(w, "standing_revoke") == []
    assert w.client.get("/control/state", headers=w.owner()).json()["auto"]["granted"] is True


def test_a_revoke_can_never_be_replayed_into_a_grant(w: World) -> None:
    """Everything a revoke carries is the owner's session and an account label. The grant route takes neither as
    enough: it needs the limits and a fresh code, and a revoke moves no counter and answers with no code."""
    first = grant(w)
    assert first.status_code == 200
    w.clock.advance(60)
    headers = w.owner()
    r = revoke(w, headers=headers)
    assert r.status_code == 200 and counter(w) == counter_after_one_grant(w)
    as_sent = w.client.post("/control/standing_grant", json={"account_ref": REF}, headers=headers)
    assert as_sent.status_code == 422 and as_sent.json()["error"] == "INVALID"
    with_limits = w.client.post("/control/standing_grant", json=grant_body(w), headers=headers)
    assert with_limits.status_code == 403 and with_limits.json()["codes"] == ["STEP_UP_MISSING"]
    old_code = {**headers, "x-qd-step-up": totp_code_at(w, EVE)}  # the code the first grant was given with
    replayed = w.client.post("/control/standing_grant", json=grant_body(w), headers=old_code)
    assert replayed.status_code == 403
    assert len(rows(w, "standing_grant")) == 1
    newest = rows(w, "standing_grant", "standing_revoke")[-1]
    assert newest.action == "standing_revoke"


def totp_code_at(w: World, when: dt.datetime) -> str:
    from quantdesk_api import totp

    return totp.code_at(totp.secret_bytes(w.totp_secret), totp.counter_for(when))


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


# ---- a withdrawal that names no account ----------------------------------------------------------------------------
def withdraw(w: World, body: dict[str, Any], headers: dict[str, str] | None = None) -> Any:
    return w.client.post("/control/standing_revoke", json=body, headers=w.owner() if headers is None else headers)


@pytest.mark.parametrize("body", [{}, {"account_ref": None}], ids=["empty", "null"])
def test_a_withdrawal_without_an_account_ends_the_yes_with_no_code(w: World, body: dict[str, Any]) -> None:
    assert grant(w).status_code == 200
    spent = counter(w)
    r = withdraw(w, body)
    assert r.status_code == 200 and r.json()["was_granted"] is True, r.text
    (row,) = rows(w, "standing_revoke")
    assert row.account_ref == REF == r.json()["record"]["account_ref"] and row.actor == "owner"
    assert r.json()["audit"] == {"seq": row.seq, "hash": row.hash} and counter(w) == spent
    assert owner_state(w)["auto"]["granted"] is False


def test_a_withdrawal_without_an_account_with_nothing_granted_says_so_and_is_audited(w: World) -> None:
    r = withdraw(w, {})
    assert r.status_code == 200 and r.json()["was_granted"] is False, r.text
    assert [x.account_ref for x in rows(w, "standing_revoke")] == [REF] and rows(w, "step_up_failed") == []


def test_a_withdrawal_without_an_account_ends_a_former_accounts_yes_too(w: World) -> None:
    """The api moved to another account while a yes stood for the first: moving back must not find it standing."""
    assert grant(w).status_code == 200
    second = _on(w, "paper", ["paper-second"])
    second.clock.advance(60)
    assert grant(second, account_ref="paper-second").status_code == 200
    r = withdraw(second, {})
    assert r.status_code == 200 and r.json()["was_granted"] is True
    assert r.json()["record"]["account_ref"] == "paper-second"
    ended = rows(second, "standing_revoke")
    assert sorted(str(x.account_ref) for x in ended) == [REF, "paper-second"]
    assert all(payload(x)["record"]["account_ref"] == x.account_ref for x in ended)
    assert withdraw(second, {}).status_code == 200  # again: the api's own account only, the other holds no yes now
    assert len(rows(second, "standing_revoke")) == 3
    assert owner_state(_on(second, "paper", [REF]))["auto"]["granted"] is False
    with w.state.session_factory() as s:
        assert audit.verify(s) == []


def test_a_withdrawal_that_cannot_be_recorded_whole_leaves_nothing(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    assert grant(w).status_code == 200
    second = _on(w, "paper", ["paper-second"])
    real, calls = audit.append, []

    def broken(s: Any, **kw: Any) -> Any:
        calls.append(kw["action"])
        if calls.count("standing_revoke") == 2:
            raise audit.AuditError("x")
        return real(s, **kw)

    monkeypatch.setattr(audit, "append", broken)
    r = withdraw(second, {})
    assert r.status_code == 503 and r.json()["error"] == "AUDIT_UNAVAILABLE" and rows(w, "standing_revoke") == []


@pytest.mark.parametrize("bad", ["other-main", "", "PAPER", 7])
def test_a_withdrawal_with_a_wrong_account_is_refused(w: World, bad: object) -> None:
    assert grant(w).status_code == 200
    assert withdraw(w, {"account_ref": bad}).status_code == 422
    assert rows(w, "standing_revoke") == [] and owner_state(w)["auto"]["granted"] is True


def test_a_withdrawal_without_an_account_is_the_owners_alone(w: World) -> None:
    assert grant(w).status_code == 200
    assert withdraw(w, {}, headers={}).status_code == 401
    for key in ("gateway-1", "auto-arm", "console"):
        assert w.post("/control/standing_revoke", {}, key).status_code == 403
    assert rows(w, "standing_revoke") == []
