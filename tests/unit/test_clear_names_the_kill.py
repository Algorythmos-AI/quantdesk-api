"""A clear and a lower name the kill he saw. Whatever else is there by then stays, at every moment it can arrive."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable
from typing import Any

import pytest
from quantdesk_core.kill import KillFiles, KillState

from quantdesk_api import audit, control, standing_yes
from quantdesk_api.models import AuditRow, StepUpState
from tests.conftest import World

ROOT: dict[str, Any] = {"scope": "root"}
ENGINE: dict[str, Any] = {"scope": "engine", "engine": "options_clone"}
HOWS: dict[str, dict[str, Any]] = {"clear": {}, "lower": {"lower_to": 1}}
NOT_AS_SEEN, SPENT = "KILL_NOT_AS_SEEN", "STEP_UP_SPENT"
both_hows = pytest.mark.parametrize("how", HOWS)
both_scopes = pytest.mark.parametrize("where", [ROOT, ENGINE], ids=["root", "engine"])


def kill(w: World, state: int, where: dict[str, Any]) -> None:
    assert w.control("kill", {"state": state, **where}).status_code == 200


def clear(w: World, how: str, where: dict[str, Any], **over: Any) -> Any:
    code = over.pop("code", "")
    return w.control("kill_clear", {"reason_code": "DONE", **where, **HOWS[how], **over}, code=code)


def there(w: World, where: dict[str, Any]) -> int | None:
    state: int | None = w.seen(**where)["state"]
    return state


def spent(w: World) -> bool:
    with w.state.session_factory() as s:
        row = s.get(StepUpState, 1)
        assert row is not None
        return bool(row.last_counter)


def rows(w: World, action: str) -> list[dict[str, Any]]:
    with w.state.session_factory() as s:
        assert audit.verify(s) == []
        return [json.loads(r.payload) for r in s.query(AuditRow).filter_by(action=action).order_by(AuditRow.seq)]


@both_hows
@both_scopes
@pytest.mark.parametrize("newer", [2, 3], ids=["the same level again", "a higher level"])
def test_a_clear_from_a_stale_page_leaves_the_newer_kill_and_the_code(
    world: World, how: str, where: dict[str, Any], newer: int
) -> None:
    kill(world, 2, where)
    shown = world.seen(**where)
    kill(world, newer, where)  # the clock stands still: actor, reason and time are the same as before
    r = clear(world, how, where, seen=shown)
    codes = [NOT_AS_SEEN, f"KILL_{newer}_IN_FORCE"]
    assert (r.status_code, r.json()) == (422, {"error": "KILL_CLEAR_REFUSED", "codes": codes})
    assert there(world, where) == newer and not spent(world)
    assert [x["codes"] for x in rows(world, "kill_clear_refused")] == [codes] and rows(world, "kill_clear") == []
    # The very same code still clears, once he has looked again.
    assert clear(world, how, where).status_code == 200 and spent(world)
    assert there(world, where) == HOWS[how].get("lower_to")


@both_hows
@both_scopes
@pytest.mark.parametrize("newer", [2, 3], ids=["the same level again", "a higher level"])
@pytest.mark.parametrize("moment", ["right after the look", "once core is called"])
def test_a_kill_set_on_the_host_after_the_apis_last_look_stays(
    world: World, monkeypatch: pytest.MonkeyPatch, how: str, where: dict[str, Any], newer: int, moment: str
) -> None:
    """The last moment: the api has looked for the last time, and core does not hold the folder's lock yet."""
    kill(world, 2, where)

    def set_it() -> None:
        kf = control.kill_files(world.state, where.get("engine", control.ROOT_PROBE))
        kf.set(KillState(newer), where["scope"], "owner", "OWNER", world.clock.t)

    if moment == "right after the look":
        looked, looks = control.folder_moved, []

        def look(*a: Any) -> bool:
            moved = looked(*a)
            looks.append(moved)
            if len(looks) == 2:  # once in the transaction of the code, once after its commit
                set_it()
            return moved

        monkeypatch.setattr(control, "folder_moved", look)
    else:
        real: Callable[..., Any] = getattr(KillFiles, how)

        def late(kf: KillFiles, *a: Any, **k: Any) -> Any:
            set_it()
            return real(kf, *a, **k)

        monkeypatch.setattr(KillFiles, how, late)
    r = clear(world, how, where)
    codes = [NOT_AS_SEEN, SPENT, f"KILL_{newer}_IN_FORCE"]
    assert (r.status_code, r.json()) == (422, {"error": "KILL_CLEAR_REFUSED", "codes": codes})
    assert there(world, where) == newer and spent(world)
    assert [x["codes"] for x in rows(world, "kill_clear_refused")] == [codes] and rows(world, "kill_clear") == []


def test_the_late_refusal_is_said_also_when_it_takes_no_row(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    kill(world, 2, ROOT)
    real = KillFiles.clear

    def late(kf: KillFiles, *a: Any, **k: Any) -> Any:
        KillFiles.set(kf, KillState.FLATTEN, "root", "owner", "OWNER", world.clock.t)

        def lost(*_a: Any, **_k: Any) -> Any:
            raise audit.AuditError("lost")

        monkeypatch.setattr(audit, "append", lost)
        return real(kf, *a, **k)

    monkeypatch.setattr(KillFiles, "clear", late)
    r = clear(world, "clear", ROOT)
    assert r.status_code == 422 and r.json()["codes"] == [NOT_AS_SEEN, SPENT, "KILL_3_IN_FORCE"]
    assert there(world, ROOT) == 3


@both_hows
@both_scopes
def test_a_caller_that_names_no_kill_clears_nothing_and_loses_no_code(
    world: World, how: str, where: dict[str, Any]
) -> None:
    """The console from before this rule. A wrong code there is not even looked at, so it does not count as a failure."""
    kill(world, 2, where)
    for code in ("", "000001" if world.code() != "000001" else "000002"):
        r = clear(world, how, where, seen=None, code=code)
        assert (r.status_code, r.json()["error"]) == (422, "KILL_NOT_NAMED")
        body = {"reason_code": "DONE", **where, **HOWS[how]}  # not in the body at all, word for word as it sends it
        r = world.client.post(
            "/control/kill_clear", json=body, headers={**world.owner(), "x-qd-step-up": code or world.code()}
        )
        assert (r.status_code, r.json()["error"]) == (422, "KILL_NOT_NAMED")
    assert there(world, where) == 2 and not spent(world) and rows(world, "step_up_failed") == []


@pytest.mark.parametrize(
    "seen",
    [{"state": 2}, {"id": "0" * 32}, {"state": 4, "id": "0" * 32}, {"state": 2, "id": "0" * 31},
     {"state": 2, "id": None}, {"state": 2, "id": "0" * 32, "more": 1}, "none", 2],
)  # fmt: skip
def test_what_is_not_a_kill_he_saw_is_not_taken(world: World, seen: Any) -> None:
    kill(world, 2, ROOT)
    r = clear(world, "clear", ROOT, seen=seen)
    assert (r.status_code, r.json()["error"]) == (422, "INVALID") and there(world, ROOT) == 2 and not spent(world)


def test_the_state_he_names_must_be_that_files(world: World) -> None:
    kill(world, 3, ROOT)
    shown = world.seen()
    for other in ({**shown, "state": 1}, {**shown, "state": None}, {"state": None, "id": "none"}):
        r = clear(world, "clear", ROOT, seen=other)
        assert r.json()["codes"] == [NOT_AS_SEEN, "KILL_3_IN_FORCE"] and there(world, ROOT) == 3


def test_a_lower_from_a_stale_page_says_so_also_when_it_would_not_lower(world: World) -> None:
    kill(world, 3, ROOT)
    shown = world.seen()
    assert clear(world, "lower", ROOT).status_code == 200
    world.clock.advance(31)
    assert clear(world, "lower", ROOT, seen=shown).json()["codes"] == [NOT_AS_SEEN, "KILL_1_IN_FORCE"]


def test_the_state_serves_each_kill_file_by_itself(world: World) -> None:
    def served() -> Any:
        return world.client.get("/control/state", headers=world.owner()).json()["kill_files"]

    none = {"state": None, "id": "none", "unreadable": False, "actor": None, "reason_code": None, "ts": None}
    assert served() == {"root": none, "engines": {"gap_hunter": none, "options_clone": none}}
    kill(world, 3, ROOT)
    kill(world, 1, ENGINE)
    got = served()
    at = dt.datetime.fromisoformat(got["root"].pop("ts"))
    assert at == world.clock.t and len(got["root"].pop("id")) == 32
    assert got["root"] == {"state": 3, "unreadable": False, "actor": "owner", "reason_code": "OWNER"}
    assert got["engines"]["options_clone"]["state"] == 1  # its own file's, not the root's 3
    assert got["engines"]["gap_hunter"] == none
    (world.runtime.control_dir / "ROOT").write_text("x")
    assert (served()["root"]["state"], served()["root"]["unreadable"]) == (1, True)


def test_a_folder_that_is_gone_has_no_name_to_clear(world: World) -> None:
    world.runtime.control_dir.rmdir()
    root = control.kill_looks(world.state)["root"]
    assert (root["state"], root["id"], root["unreadable"]) == (1, None, True)


def test_a_refused_clear_does_not_touch_the_kill_folders_time(world: World) -> None:
    """A standing yes ends when that time moves: a clear that did nothing must not end one."""
    kill(world, 2, ROOT)
    shown = world.seen()
    kill(world, 3, ROOT)
    before = standing_yes.folder_time(world.state)
    assert clear(world, "clear", ROOT, seen=shown).status_code == 422
    assert standing_yes.folder_time(world.state) == before is not None


def test_setting_a_kill_asks_for_nothing_new(world: World) -> None:
    assert set(control.KillRequest.model_fields) == {"scope", "engine", "state", "reason_code"}
    for state in (1, 1, 3, 3):
        kill(world, state, ROOT)
