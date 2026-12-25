"""The limits a standing yes covers, as `/control/state` says them (`auto.grant_figures`), and whether an arming issued
now would carry them (`auto.figures_match`: true, false, or null when that cannot be read). Invented figures."""

from __future__ import annotations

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


def policy(w: World, **over: Any) -> None:
    """The owner's policy file as a new process would read it: other ceilings or engines."""
    cfg = w.state.config
    ceilings = {k: v for k, v in over.items() if k != "engines"}
    changed = {"ceilings": cfg.ceilings.model_copy(update=ceilings), "engines": over.get("engines", cfg.engines)}
    object.__setattr__(w.state, "config", cfg.model_copy(update=changed))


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
    figures, match = said(night)
    assert figures["per_trade_max_loss_usd"] == amount and match is True


def test_the_newest_yes_is_the_one_shown(night: World) -> None:
    assert t.grant(night, max_positions=1).status_code == 200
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
