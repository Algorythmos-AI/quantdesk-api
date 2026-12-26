"""The limits a standing yes covers, as `/control/state` says them (`auto.grant_figures`), and whether they are the ones
the server holds (`auto.figures_match`): the hash the host wrote in its newest readable night decision, whose time is
`auto.figures_checked_at`, and the policy file. True, false, or null when that is not known. Invented figures."""

from __future__ import annotations

import datetime as dt
import io
import json
import logging
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import update

from quantdesk_api import logs, standing
from quantdesk_api.models import AuditRow
from tests.conftest import World
from tests.unit import test_standing as t
from tests.unit.test_standing import FIGURES, NIGHT, REF, auto, known_hash, payload, rows


@pytest.fixture
def night(world: World) -> World:
    """A standing yes from the day before, in force; the clock at 09:48:00 New York and everything green."""
    return t.night_at(world, NIGHT)


def said(w: World) -> tuple[Any, Any]:
    a = auto(w)
    return a["grant_figures"], a["figures_match"]


def six(w: World, **over: Any) -> dict[str, Any]:
    return {k: v for k, v in t.grant_body(w, **over).items() if k in FIGURES}


def rewrite(w: World, change: Callable[[dict[str, Any]], object]) -> None:
    """The stored standing yes, changed behind the api's back."""
    (row,) = rows(w, "standing_grant")
    doc = payload(row)
    change(doc["record"])
    with w.state.session_factory() as s:
        s.execute(update(AuditRow).where(AuditRow.seq == row.seq).values(payload=json.dumps(doc)))
        s.commit()


def server(w: World, day: dt.date | None = None, **over: Any) -> str:
    """The host's decision, by default tonight's, naming the hash of the standing yes; `over` changes it. Its time."""
    doc = t.decision(w, **{"figures_sha256": auto(w)["grant_figures_sha256"], **over})
    if day is not None:
        doc = {**doc, "ny_date": day.isoformat(), **over}
    t.decide(w, doc, day)
    return str(doc["ts"])


def checked(w: World) -> tuple[Any, Any]:
    a = auto(w)
    return a["figures_match"], a["figures_checked_at"]


def utc(ts: str) -> str:
    return dt.datetime.fromisoformat(ts).astimezone(dt.UTC).isoformat()


def policy(w: World, **over: Any) -> None:
    """The owner's policy file and the process that loaded it: other ceilings or engines."""
    cfg = w.state.config
    ceilings = {k: v for k, v in over.items() if k != "engines"}
    changed = {"ceilings": cfg.ceilings.model_copy(update=ceilings), "engines": over.get("engines", cfg.engines)}
    new = cfg.model_copy(update=changed)
    w.runtime.config_path.write_text(new.model_dump_json())
    object.__setattr__(w.state, "config", new)


def test_nothing_is_said_when_nothing_is_granted(world: World) -> None:
    w = t.setup(world)
    assert said(w) == (None, None)


def test_the_six_figures_of_the_yes_and_nothing_else(night: World) -> None:
    figures, match = said(night)
    assert figures == six(night) and set(figures) == set(FIGURES)
    assert match is True
    assert known_hash(figures) == auto(night)["grant_figures_sha256"]


def test_true_means_tonights_arming_carries_exactly_these_figures(night: World) -> None:
    figures, match = said(night)
    rec = t.arm_tonight(night)["record"]
    assert match is True and {k: rec[k] for k in FIGURES} == figures
    assert said(night) == (figures, True)  # and it still says so beside the arming


@pytest.mark.parametrize("amount", [7, 7.0, 7.25])
def test_one_amount_has_one_hash_however_it_was_written(night: World, amount: float) -> None:
    assert t.grant(night, per_trade_max_loss_usd=amount).status_code == 200
    server(night, figures_sha256=known_hash(t.grant_body(night, per_trade_max_loss_usd=amount)))
    figures, match = said(night)
    assert figures["per_trade_max_loss_usd"] == amount and match is True


def test_the_newest_yes_is_the_one_shown(night: World) -> None:
    assert t.grant(night, max_positions=1).status_code == 200
    server(night)
    assert said(night) == (six(night, max_positions=1), True)


@pytest.mark.parametrize("stop", ["revoke", "disarm", "kill"])
def test_a_yes_that_no_longer_stands_shows_no_figures(night: World, stop: str) -> None:
    if stop == "revoke":
        assert t.revoke(night, headers=night.owner()).status_code == 200
    elif stop == "disarm":
        assert night.control("disarm", {"account_ref": REF}).status_code == 200
    else:
        assert night.control("kill", {"state": 1, "scope": "root"}).status_code == 200
    assert said(night) == (None, None)


# ---- false: an arming issued now would not carry the figures the yes was given for ----------------------------------
@pytest.mark.parametrize(
    "change", [{"figures_sha256": "0" * 64}, {"max_positions": 1}, {"per_day_max_loss_usd": 24}], ids=str
)
def test_false_when_the_stored_figures_are_not_the_ones_the_hash_was_made_of(
    night: World, change: dict[str, Any]
) -> None:
    rewrite(night, lambda rec: rec.update(change))
    assert auto(night)["granted"] is True and said(night)[1] is False
    r = t.ask(night, figures_sha256=auto(night)["grant_figures_sha256"])
    assert r.status_code == 422 and "FIGURES_CHANGED" in r.json()["codes"]  # and the night is refused for it


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"per_day_max_loss_usd": 24.0}, "PER_DAY_LOSS_ABOVE_CEILING"),
        ({"total_budget_usd": 99.0}, "TOTAL_BUDGET_ABOVE_CEILING"),
        ({"max_positions": 1}, "POSITIONS_ABOVE_CEILING"),
        ({"engines": ["gap_hunter"]}, "UNKNOWN_ENGINE"),
    ],
)
def test_false_when_the_policy_file_no_longer_allows_them(night: World, over: dict[str, Any], code: str) -> None:
    """The ceilings came down after the yes: the api issues no arming with these figures, so they are not a match."""
    policy(night, **over)
    assert said(night) == (six(night), False)
    r = t.ask(night)
    assert r.status_code == 422 and code in r.json()["codes"]


def test_ceilings_that_went_up_change_nothing(night: World) -> None:
    policy(night, per_day_max_loss_usd=51.0, max_positions=4)
    assert said(night) == (six(night), True)


# ---- null: it cannot be read ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("bad", ["abc", "", "0" * 63, "A" * 64, "0" * 64 + "\n"])
def test_null_when_the_hash_of_the_yes_cannot_be_read(night: World, bad: str) -> None:
    rewrite(night, lambda rec: rec.update(figures_sha256=bad))
    assert said(night)[1] is None


@pytest.mark.parametrize("field", ["max_positions", "budgets", "figures_sha256"])
def test_null_when_the_figures_of_the_yes_cannot_be_read(night: World, field: str) -> None:
    rewrite(night, lambda rec: rec.pop(field))
    a = auto(night)
    assert (a["granted"], a["grant_figures"], a["figures_match"], a["switch"]["state"]) == (False, None, None, "off")


# ---- what the server said --------------------------------------------------------------------------------------------
YESTERDAY, FRIDAY = dt.date(2026, 11, 30), dt.date(2026, 11, 27)


def test_checked_at_is_the_time_of_the_decision_that_was_compared(night: World) -> None:
    ts = server(night)
    assert checked(night) == (True, utc(ts)) and utc(ts) == "2026-12-01T14:40:00+00:00"


def test_no_decision_yet_is_not_known(night: World) -> None:
    t.decide(night, None)
    assert checked(night) == (None, None) and said(night)[0] == six(night)


def test_no_folder_is_not_known(night: World) -> None:
    object.__setattr__(night.runtime, "decisions_dir", night.runtime.decisions_dir / "absent")
    assert checked(night) == (None, None)


def test_false_when_the_server_holds_other_figures(night: World) -> None:
    ts = server(night, figures_sha256=known_hash(t.grant_body(night, max_positions=1)))
    assert checked(night) == (False, utc(ts))


@pytest.mark.parametrize("bad", [None, "abc", "A" * 64, 7])
def test_null_when_the_servers_hash_cannot_be_read(night: World, bad: object) -> None:
    server(night, YESTERDAY)
    ts = server(night, figures_sha256=bad)
    assert checked(night) == (None, utc(ts))  # the newest is the one that counts: yesterday's match is not used


def test_a_red_or_an_old_decision_still_says_what_the_server_holds(night: World) -> None:
    """Whether the night may arm is the request's own check. Here only the figures are compared."""
    ts = server(night, green=False, red=["disk_ok"], ts="2026-12-01T14:10:00+00:00", session_close=None)
    assert checked(night) == (True, ts)


def test_the_newest_decision_counts_until_the_next_one(night: World) -> None:
    t.decide(night, None)
    server(night, FRIDAY, ts="2026-11-27T14:40:00+00:00", figures_sha256="0" * 64)
    assert checked(night) == (False, "2026-11-27T14:40:00+00:00")
    server(night, YESTERDAY, ts="2026-11-30T14:40:00+00:00")
    assert checked(night) == (True, "2026-11-30T14:40:00+00:00")
    server(night, figures_sha256="0" * 64)
    assert checked(night)[0] is False


@pytest.mark.parametrize(
    "broken",
    ["{", "[]", {"schema": "quantdesk-infra/arm-decision@2"}, {"ny_date": "2026-11-30"}, {"ts": None},
     {"ts": "2026-12-01T14:40:00"}, {"ts": "2026-12-01T14:48:01+00:00"}],
    ids=str,
)  # fmt: skip
def test_a_decision_that_cannot_be_read_is_passed_over(night: World, broken: str | dict[str, Any]) -> None:
    server(night, YESTERDAY, ts="2026-11-30T14:40:00+00:00")
    if isinstance(broken, str):
        t.decide(night, broken)
    else:
        server(night, **{"figures_sha256": "0" * 64, **broken})
    assert checked(night) == (True, "2026-11-30T14:40:00+00:00")
    t.decide(night, None, YESTERDAY)
    assert checked(night) == (None, None)


def test_only_dated_decisions_up_to_today_are_read(night: World) -> None:
    ts = server(night)
    other = json.dumps(t.decision(night, figures_sha256="0" * 64))
    folder = night.runtime.decisions_dir
    for name in ("2026-12-01.confirm.json", "2026-12-01.json.tmp", "latest.json", "2026-13-01.json"):
        (folder / name).write_text(other)
    server(night, dt.date(2026, 12, 2), figures_sha256="0" * 64)  # tomorrow's name and day, written a moment ago
    (folder / "real.txt").write_text(other)
    assert checked(night) == (True, utc(ts))
    t.decision_path(night).unlink()
    t.decision_path(night).symlink_to(folder / "real.txt")  # a link is not followed
    assert checked(night) == (None, None)


def test_a_policy_that_refuses_the_figures_is_false_with_no_decision_too(night: World) -> None:
    t.decide(night, None)
    policy(night, max_positions=1)
    assert checked(night) == (False, None)


def test_nothing_is_compared_when_nothing_is_granted(night: World) -> None:
    server(night)
    assert t.revoke(night, headers=night.owner()).status_code == 200
    assert checked(night) == (None, None)


def test_the_nightly_request_is_held_to_tonights_decision_as_before(night: World) -> None:
    """Yesterday's match shown in the state arms nothing."""
    server(night, YESTERDAY, ts="2026-11-30T14:40:00+00:00")
    t.decide(night, None)
    assert checked(night)[0] is True
    r = t.ask(night)
    assert r.status_code == 422 and r.json()["codes"] == ["NO_DECISION"]


# ---- never in a log ------------------------------------------------------------------------------------------------
def test_no_figure_is_logged(night: World) -> None:
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(logs.JsonFormatter())
    log = logging.getLogger(logs.LOGGER_NAME)
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        assert t.grant(night, per_trade_max_loss_usd=13.37).status_code == 200
        assert said(night)[0]["per_trade_max_loss_usd"] == 13.37
        log.info("probe")
    finally:
        log.removeHandler(handler)
    assert "standing_grant" in buf.getvalue() and "13.37" not in buf.getvalue()


def test_the_figures_are_the_six_the_hash_covers() -> None:
    assert set(standing.FIGURES) == set(FIGURES)
