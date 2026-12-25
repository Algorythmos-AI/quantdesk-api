"""The owner's quiet hours (`QD_QUIET_HOURS`): in them every page of the api, its own or relayed for an engine, goes out
on the same channels without sound; outside them, and without a usable setting, each request is core's own, byte for
byte. The production construction sites run on core's real `Alerts`, down to what goes over the wire.

They fail if core stops delivering through `post` of the objects in `Alerts.channels`, at once or from the spool."""

from __future__ import annotations

import ast
import dataclasses
import datetime as dt
import json
from collections.abc import Callable
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

import httpx
import pytest
from quantdesk_core import alerts as core_alerts
from quantdesk_core import pushover as core_pushover
from quantdesk_core.alerts import Alerts

from quantdesk_api import __main__ as entry
from quantdesk_api import alerts_relay, health, jobs, quiet
from quantdesk_api.config import Runtime
from quantdesk_api.quiet import QuietHours
from tests.conftest import World
from tests.unit.test_alerts_relay import Clock, Wire, down, ok_po, ok_tg, page, refused, spooled
from tests.unit.test_alerts_roles import events_of, markers, production

ZONE = ZoneInfo("Europe/Berlin")
NIGHT = "22:00-07:00 Europe/Berlin"
IN = dt.datetime(2026, 12, 1, 23, 30, tzinfo=ZONE)
OUT = dt.datetime(2026, 12, 2, 13, 0, tzinfo=ZONE)
SRC = Path(quiet.__file__).parent

SILENT = {"pushover": "-1", "telegram": True}  # Pushover's priority; Telegram's disable_notification
LOUD = {"pushover": "2", "telegram": False}


class Desk:
    """The api with a setting, on core's real `Alerts` over an in-memory wire."""

    def __init__(self, w: World, mp: pytest.MonkeyPatch, setting: str | None = NIGHT, at: dt.datetime = IN) -> None:
        self.w, self.wire, self.core_clock = w, Wire(), Clock()
        production(mp, w, self.wire, self.core_clock)
        self.runtime = dataclasses.replace(w.runtime, quiet_hours=setting)
        object.__setattr__(w.state, "runtime", self.runtime)
        w.clock.t = at.astimezone(dt.UTC)
        mp.setattr(entry, "utcnow", w.clock)
        self.root = w.runtime.data_dir / "alerts"

    def page(self, **over: Any) -> Any:
        return page(self.w, **over)

    def job_alerts(self) -> Alerts:
        built, _hc = entry._pagers(self.runtime)
        assert built is not None
        return built

    def channels_down(self, handler: Callable[[httpx.Request], httpx.Response] = down) -> None:
        self.wire.tg_handler = self.wire.po_handler = handler

    def channels_up(self) -> None:
        self.wire.tg_handler, self.wire.po_handler = ok_tg, ok_po
        self.wire.tg.clear()
        self.wire.po.clear()

    def forms(self) -> list[dict[str, str]]:
        return [dict(parse_qsl(r.content.decode())) for r in self.wire.po]

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.wire.tg]

    def sounds(self) -> dict[str, Any]:
        """The one request each channel got."""
        (form,), (body,) = self.forms(), self.bodies()
        return {"pushover": form["priority"], "telegram": body["disable_notification"]}

    def raw(self) -> list[bytes]:
        return [r.content for r in (*self.wire.po, *self.wire.tg)]


@pytest.fixture
def desk(world: World, monkeypatch: pytest.MonkeyPatch) -> Desk:
    return Desk(world, monkeypatch)


# ---- the setting ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "22-07 Europe/Berlin",
        "22:00-07:00",
        "22:00-07:00 ",
        " 22:00-07:00 Europe/Berlin",
        "22:00-07:00 Europe/Berlin\n",
        "22:00-07:00  Europe/Berlin",
        "24:00-07:00 Europe/Berlin",
        "22:60-07:00 Europe/Berlin",
        "22:00-07:00 Europe/Nowhere",
        "22:00-07:00 Europe",
        "22:00-07:00 ../Berlin",
        "22:00-22:00 Europe/Berlin",
        "22:00-07:00 UTC",  # a zone that is no Area/City
        "22:00-07:00 EST",
        "22:00-07:00 Factory",
        "22:00-07:00 Europe/",
        "22:00-07:00 /Berlin",
        "07:00-22:00 Europe/Berlin",  # start and end swapped: the day, not the night
        "21:00-09:01 Europe/Berlin",  # longer than twelve hours
        "08:00-20:01 Europe/Berlin",
        "\u0662\u0662:00-07:00 Europe/Berlin",
    ],
)
def test_a_setting_that_is_not_exactly_one_is_no_quiet_hours(text: str | None) -> None:
    assert QuietHours.parse(text) is None


@pytest.mark.parametrize(
    "text",
    [
        NIGHT,
        "21:00-09:00 Europe/Berlin",  # twelve hours, over midnight
        "08:00-20:00 Europe/Berlin",  # and inside one day
        "00:00-12:00 Europe/Berlin",
        "22:00-07:00 America/New_York",
        "22:00-07:00 America/Argentina/Buenos_Aires",
        "22:00-07:00 America/Port-au-Prince",
    ],
)
def test_a_setting_of_at_most_twelve_hours_in_an_area_and_city_is_one(text: str) -> None:
    hours = QuietHours.parse(text)
    assert hours is not None and hours.zone.key == text.split(" ")[1]


def test_the_setting_comes_from_the_environment_and_has_no_default() -> None:
    assert Runtime.from_environ({}).quiet_hours is None
    assert Runtime.from_environ({"QD_QUIET_HOURS": NIGHT}).quiet_hours == NIGHT


@pytest.mark.parametrize(
    ("clock", "want"),
    [("21:59:59.999999", False), ("22:00:00", True), ("23:59:59", True), ("00:00:00", True),
     ("06:59:59.999999", True), ("07:00:00", False), ("13:00:00", False)],
)  # fmt: skip
def test_both_edges_over_midnight(clock: str, want: bool) -> None:
    hours = QuietHours.parse(NIGHT)
    assert hours is not None
    at = dt.datetime.combine(dt.date(2026, 12, 1), dt.time.fromisoformat(clock), tzinfo=ZONE)
    assert hours.at(at.astimezone(dt.UTC)) is want


@pytest.mark.parametrize(("clock", "want"), [("00:59", False), ("01:00", True), ("05:59", True), ("06:00", False)])
def test_both_edges_inside_one_day(clock: str, want: bool) -> None:
    hours = QuietHours.parse("01:00-06:00 Europe/Berlin")
    assert hours is not None
    assert hours.at(dt.datetime.combine(dt.date(2026, 12, 1), dt.time.fromisoformat(clock), tzinfo=ZONE)) is want


@pytest.mark.parametrize(
    ("first", "last"),  # the first and the last quiet minute, in UTC
    [
        ("2026-03-27T21:00", "2026-03-28T05:59"),  # the night before the change: winter time
        ("2026-03-28T21:00", "2026-03-29T04:59"),  # clocks go forward: an hour shorter
        ("2026-03-29T20:00", "2026-03-30T04:59"),  # summer time
        ("2026-10-24T20:00", "2026-10-25T05:59"),  # clocks go back: an hour longer
        ("2026-10-25T21:00", "2026-10-26T05:59"),
    ],
)
def test_both_edges_follow_the_wall_clock_over_both_daylight_saving_changes(first: str, last: str) -> None:
    hours = QuietHours.parse(NIGHT)
    assert hours is not None
    a, b = (dt.datetime.fromisoformat(x).replace(tzinfo=dt.UTC) for x in (first, last))
    minute = dt.timedelta(minutes=1)
    assert not hours.at(a - minute) and not hours.at(b + minute)
    t = a
    while t <= b:
        assert hours.at(t), t
        t += minute


# ---- in the hours ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("minutes", "want"), [(-30, SILENT), (30, LOUD)])  # around 07:00, the end of the hours
def test_a_relayed_page_is_judged_by_the_hour_it_is_sent(
    world: World, monkeypatch: pytest.MonkeyPatch, minutes: int, want: dict[str, Any]
) -> None:
    end = dt.datetime(2026, 12, 2, 7, 0, tzinfo=ZONE)
    d = Desk(world, monkeypatch, at=end + dt.timedelta(minutes=minutes))
    assert d.page(priority=5).status_code == 200
    assert d.sounds() == want


def test_a_relayed_urgent_page_makes_no_sound_on_either_channel_and_still_says_urgent(desk: Desk) -> None:
    r = desk.page(priority=5)
    assert r.status_code == 200 and r.json() == {
        "status": "sent",
        "channels": {"pushover": "sent", "telegram": "sent"},
    }
    assert desk.sounds() == SILENT
    (form,), (body,) = desk.forms(), desk.bodies()
    assert form["title"] == "QuantDesk URGENT: Engine" and "protect failed" in form["message"]
    assert not {"retry", "expire", "sound"} & set(form)  # nothing that repeats
    assert body["text"].splitlines()[0] == "QuantDesk INFO: URGENT, sent without sound: Engine"
    assert "protect failed" in body["text"]


@pytest.mark.parametrize(("priority", "word", "n_po"), [(4, "ALERT", 1), (3, "NOTICE", 0)])
def test_the_lower_priorities_make_no_sound_and_keep_their_word_and_channels(
    desk: Desk, priority: int, word: str, n_po: int
) -> None:
    assert desk.page(priority=priority).json()["status"] == "sent"
    assert [f["priority"] for f in desk.forms()] == ["-1"] * n_po
    (body,) = desk.bodies()
    assert body["disable_notification"] is True and word in body["text"].splitlines()[0]


@pytest.mark.parametrize("priority", [1, 2])
def test_a_page_core_itself_sends_without_sound_is_core_s_own(
    world: World, monkeypatch: pytest.MonkeyPatch, priority: int
) -> None:
    d = Desk(world, monkeypatch)
    d.page(priority=priority)
    (body,) = d.bodies()
    assert body["text"].startswith("QuantDesk INFO: Engine") and body["disable_notification"] is True and not d.forms()


def test_a_priority_that_does_not_go_to_pushover_is_refused_there_as_core_refuses_it(desk: Desk) -> None:
    msg = {"title": "Engine", "message": "m", "priority": 3}
    assert desk.job_alerts().channels[0].post(msg) == "refused" and desk.raw() == []


def test_the_api_s_own_pages_make_no_sound(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    """The digest of a desk that is not well (priority 4, no latch) and a job's priority-5 page, from `_pagers`."""
    bad = {"status": "degraded", "services": [], "api": {"checks": []}}
    monkeypatch.setattr(health, "aggregate", lambda _state, _s: bad)
    alerts = desk.job_alerts()
    assert jobs.run_digest(desk.w.state, alerts, None) == 0
    assert desk.sounds() == SILENT and "ALERT" in desk.bodies()[0]["text"]
    desk.channels_up()
    assert alerts.fire("audit-chain", "QuantDesk", "the audit chain does not verify", 5)
    assert desk.sounds() == SILENT and "URGENT" in desk.bodies()[0]["text"]


def test_core_s_notice_that_a_channel_did_not_take_a_page_makes_no_sound(desk: Desk) -> None:
    desk.wire.po_handler = refused
    desk.page(priority=5)
    assert [b["disable_notification"] for b in desk.bodies()] == [True, True]
    assert "did not accept a page" in desk.bodies()[1]["text"]


# ---- outside them, or without them ----------------------------------------------------------------------------------
@pytest.mark.parametrize("priority", [5, 4, 3, 2])
@pytest.mark.parametrize(
    ("setting", "at"),
    [(NIGHT, OUT), (None, IN), ("", IN), ("22-07 Europe/Berlin", IN), ("22:00-07:00 Europe/Nowhere", IN)],
    ids=["outside", "missing", "empty", "malformed", "no such zone"],
)
def test_outside_the_hours_and_with_no_usable_setting_each_request_is_core_s_own_byte_for_byte(
    world: World, monkeypatch: pytest.MonkeyPatch, setting: str | None, at: dt.datetime, priority: int
) -> None:
    d = Desk(world, monkeypatch, setting, at)
    assert d.page(priority=priority).json()["status"] == "sent"
    ours = d.raw()
    d.channels_up()
    plain = Alerts.from_secrets(d.root.with_name("plain"), world.runtime.secrets_dir, owner="api")
    plain.fire("engine:protect-failed", "Engine", "protect failed", priority)
    assert ours == d.raw() and ours
    if priority == 5:
        assert d.sounds() == LOUD


@pytest.mark.parametrize("setting", [None, "", "nonsense"])
def test_with_no_usable_setting_core_s_channels_are_not_touched(
    world: World, monkeypatch: pytest.MonkeyPatch, setting: str | None
) -> None:
    d = Desk(world, monkeypatch, setting)
    for alerts in (alerts_relay.alerts_for(world.state), d.job_alerts()):
        assert all("post" not in vars(c) for c in alerts.channels)


# ---- the spool ------------------------------------------------------------------------------------------------------
def later(monkeypatch: pytest.MonkeyPatch, desk: Desk, minutes: float) -> None:
    real = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=minutes)
    monkeypatch.setattr(core_alerts, "_now", lambda: real)
    desk.core_clock.t += 60 * minutes


def test_a_page_spooled_in_the_night_and_sent_in_the_morning_goes_as_core_sends_it(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk.channels_down()
    assert desk.page(priority=5).status_code == 503
    for ch in ("pushover", "telegram"):  # what waits is the page core made
        (f,) = (desk.root / "spool" / ch).glob("*.json")
        kept = json.loads(f.read_text())
        assert (kept["priority"], kept["title"]) == (5, "Engine") and "stale" not in kept
    desk.channels_up()
    desk.w.clock.t = OUT.astimezone(dt.UTC)
    later(monkeypatch, desk, 13.5 * 60)
    entry.build_flush(desk.w.state).tick()
    assert desk.sounds() == {"pushover": "1", "telegram": False}  # core's own form for an old emergency
    assert desk.bodies()[0]["text"].startswith("QuantDesk URGENT: Engine")
    assert spooled(desk.root, "pushover") == spooled(desk.root, "telegram") == 0


@pytest.mark.parametrize("raised", [IN, IN.replace(hour=21, minute=59)], ids=["in the hours", "before them"])
def test_a_page_spooled_and_sent_in_the_hours_makes_no_sound(
    world: World, monkeypatch: pytest.MonkeyPatch, raised: dt.datetime
) -> None:
    d = Desk(world, monkeypatch, at=raised)
    d.channels_down()
    assert d.page(priority=5).status_code == 503
    d.channels_up()
    d.w.clock.t = IN.astimezone(dt.UTC)
    later(monkeypatch, d, 20)  # past core's ten minutes for an emergency too
    entry.build_flush(world.state).tick()
    assert d.sounds() == SILENT


# ---- a page without sound that is lost is lost ----------------------------------------------------------------------
def test_a_quiet_page_both_channels_refuse_is_still_a_lost_page(desk: Desk) -> None:
    desk.channels_down(refused)
    r = desk.page(priority=5)
    assert r.status_code == 503 and r.json()["codes"] == ["PAGE_LOST", "PAGE_NOT_SPOOLED"]
    assert desk.sounds() == SILENT
    assert spooled(desk.root, "pushover") == spooled(desk.root, "telegram") == 0
    assert (desk.root / "spool" / "pushover" / ".held").exists()  # core's hold after a refused token


def test_a_quiet_page_nobody_took_is_still_page_lost_and_keeps_its_marker(desk: Desk) -> None:
    desk.channels_down()
    r = desk.page(priority=5)
    assert r.status_code == 503 and r.json()["codes"] == ["PAGE_LOST", "PAGE_NOT_SENT"]
    assert spooled(desk.root, "pushover") == spooled(desk.root, "telegram") == 1 and len(markers(desk.root)[0]) == 1
    assert desk.sounds() == SILENT  # no answer: spooled, never sent a second time to ring


# ---- a fault of ours rings ------------------------------------------------------------------------------------------
def _boom(*_a: Any, **_k: Any) -> Any:
    raise RuntimeError("a fault of ours")


@pytest.mark.parametrize("fault", ["clock", "hours", "words"])
def test_a_fault_in_the_rule_is_core_s_own_page_once(desk: Desk, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    if fault == "hours":
        monkeypatch.setattr(QuietHours, "at", _boom)
    elif fault == "words":
        monkeypatch.setattr(quiet, "_copy", _boom)
        monkeypatch.setattr(quiet, "_form", _boom)
    alerts = desk.job_alerts()
    if fault == "clock":
        alerts = quiet.on(Alerts.from_secrets(desk.root, desk.runtime.secrets_dir, owner="api-jobs"), NIGHT, _boom)
    assert alerts.fire("k", "Engine", "protect failed", 5)
    assert desk.sounds() == LOUD


@pytest.mark.parametrize("fault", ["in the client", "after it went out", "in reading the answer"])
def test_an_error_once_the_request_is_with_the_client_never_sends_the_page_again(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """Whatever the error, the page may have gone out: it waits in the spool, and nothing rings after it."""
    alerts = desk.job_alerts()
    client: Any = alerts.channels[0].client  # type: ignore[attr-defined]
    real, tries = client.post, [0]

    def failing(*a: Any, **k: Any) -> Any:
        tries[0] += 1
        if fault != "in the client":
            real(*a, **k)
        raise TypeError("no error of httpx")

    if fault == "in reading the answer":
        monkeypatch.setattr(core_pushover, "classify", _boom)
    else:
        monkeypatch.setattr(client, "post", failing)
    assert alerts.fire("k", "Engine", "protect failed", 5)
    assert [f["priority"] for f in desk.forms()] == ([] if fault == "in the client" else ["-1"])
    assert tries == [0 if fault == "in reading the answer" else 1]
    assert spooled(desk.root, "pushover") == 1 and all(b["disable_notification"] for b in desk.bodies())


@pytest.mark.parametrize("change", ["quiet form", "post", "a channel we do not know"])
def test_a_core_the_rule_does_not_fit_is_left_as_it_was_on_every_channel(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    seen = events_of(monkeypatch, quiet)
    if change == "quiet form":
        monkeypatch.setattr(core_pushover, "QUIET", MappingProxyType({"priority": 0}))
    elif change == "post":
        monkeypatch.setattr(core_alerts.TelegramChannel, "post", None)
    else:
        monkeypatch.setattr(core_alerts.TelegramChannel, "name", "carrier")
    assert all("post" not in vars(c) for c in desk.job_alerts().channels)
    assert [(e, f["state"]) for e, _l, f in seen] == [("quiet_hours", "not_set")]


@pytest.mark.parametrize(
    ("setting", "at", "state", "quiet_now"),
    [
        (NIGHT, IN, "on", True),
        (NIGHT, OUT, "on", False),
        (None, IN, "unset", False),
        ("", IN, "unset", False),
        ("22-07", IN, "unreadable", False),
        ("07:00-22:00 Europe/Berlin", OUT, "unreadable", False),
    ],
)
def test_the_log_says_whether_the_hours_are_on_and_whether_it_is_quiet_now_and_never_which(
    world: World, monkeypatch: pytest.MonkeyPatch, setting: str | None, at: dt.datetime, state: str, quiet_now: bool
) -> None:
    seen = events_of(monkeypatch, quiet)
    d = Desk(world, monkeypatch, setting, at)
    alerts_relay.alerts_for(world.state)
    d.job_alerts()
    assert [(e, f) for e, _l, f in seen] == [
        ("quiet_hours", {"state": state, "quiet_now": quiet_now, "role": "api"}),
        ("quiet_hours", {"state": state, "quiet_now": quiet_now, "role": "api-jobs"}),
    ]


def test_a_clock_that_cannot_be_read_and_a_core_the_rule_does_not_fit_are_not_quiet_now(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = events_of(monkeypatch, quiet)
    quiet.on(Alerts.from_secrets(desk.root, desk.runtime.secrets_dir, owner="api-jobs"), NIGHT, _boom)
    monkeypatch.setattr(core_pushover, "QUIET", MappingProxyType({"priority": 0}))
    desk.job_alerts()
    assert [(f["state"], f["quiet_now"]) for _e, _l, f in seen] == [("on", False), ("not_set", False)]


# ---- pinned on core -------------------------------------------------------------------------------------------------
def test_core_delivers_every_page_through_post_of_the_objects_in_channels(desk: Desk) -> None:
    """At once and from the spool. A core that calls anything else would leave the rule without effect: it rings."""
    alerts = Alerts.from_secrets(desk.root, desk.runtime.secrets_dir, owner="api")
    calls: list[tuple[str, int]] = []
    answer = ["retry"]

    def mine(name: str) -> Callable[[dict[str, Any]], str]:
        def post(msg: dict[str, Any]) -> str:
            calls.append((name, msg["priority"]))
            return answer[0]

        return post

    assert [c.name for c in alerts.channels] == ["pushover", "telegram"]
    for c in alerts.channels:
        vars(c)["post"] = mine(c.name)
    alerts.fire("k", "t", "m", 5)
    assert sorted(calls) == [("pushover", 5), ("telegram", 5)]
    calls.clear()
    answer[0] = "sent"
    desk.core_clock.t += 30
    alerts.flush()
    assert sorted(calls) == [("pushover", 5), ("telegram", 5)]
    assert desk.raw() == [], "nothing went past them"


def test_what_core_calls_quiet_is_pinned() -> None:
    assert dict(core_pushover.QUIET) == {"priority": -1}


def test_every_pager_the_api_builds_has_the_rule() -> None:
    """A new `Alerts` in the shipped code that is not built inside `quiet.on(...)` would ring at night."""
    built, ruled = 0, 0
    for path in sorted(SRC.rglob("*.py")):
        for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Attribute):
                continue
            built += n.func.attr == "from_secrets" and ast.unparse(n.func.value) == "Alerts"
            if ast.unparse(n.func) == "quiet.on" and n.args and isinstance(n.args[0], ast.Call):
                ruled += ast.unparse(n.args[0].func) == "Alerts.from_secrets"
    assert built == ruled == 2
