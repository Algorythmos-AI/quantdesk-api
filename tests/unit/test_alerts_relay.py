"""`POST /internal/alerts` on core 0.3.0: Telegram and Pushover, a spool per channel, and an answer per channel.

Every page here goes through a real core `Alerts` whose two channels answer from in-memory transports (no network).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from quantdesk_core.alerts import Alerts
from quantdesk_core.pushover import PushoverTarget
from quantdesk_core.telegram import TelegramTarget

from quantdesk_api import alerts_relay
from tests.conftest import NOW, World, iso

TARGET = TelegramTarget.of(SecretStr("4242:fake-token-for-tests-only_x"), "-1007")  # test values
PO = PushoverTarget(SecretStr("t" * 30), SecretStr("u" * 30))  # test values, the shape of a token and a user key

Handler = Callable[[httpx.Request], httpx.Response]


def ok_tg(req: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"ok": True})


def ok_po(req: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"status": 1, "request": "r"})


def down(req: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("down")


def refused(req: httpx.Request) -> httpx.Response:
    return httpx.Response(403 if req.url.host == "api.telegram.org" else 401, json={"ok": False, "status": 0})


class Clock:
    def __init__(self, t: float = 1764600000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class Wire:
    """What reached each channel's wire."""

    def __init__(self, tg: Handler = ok_tg, po: Handler = ok_po) -> None:
        self.tg_handler, self.po_handler = tg, po
        self.tg: list[httpx.Request] = []
        self.po: list[httpx.Request] = []

    def _tg(self, req: httpx.Request) -> httpx.Response:
        self.tg.append(req)
        return self.tg_handler(req)

    def _po(self, req: httpx.Request) -> httpx.Response:
        self.po.append(req)
        return self.po_handler(req)

    def install(self, w: World, root: Path, *, pushover: bool = True, clock: Clock | None = None) -> Alerts:
        alerts = Alerts(
            root,
            TARGET,
            transport=httpx.MockTransport(self._tg),
            pushover_target=PO if pushover else None,
            pushover_transport=httpx.MockTransport(self._po),
            clock=clock or Clock(),
        )
        object.__setattr__(w.state, "alerts_factory", lambda: alerts)
        return alerts


def page(w: World, **over: Any) -> Any:
    body = {"key": "protect-failed", "priority": 5, "title": "Engine", "message": "protect failed", "at": iso(NOW)}
    w.clock.advance(1)  # a fresh signature second for every post
    return w.post("/internal/alerts", {**body, **over}, "engine-alerts")


def spooled(root: Path, channel: str) -> int:
    return len(list((root / "spool" / channel).glob("*.json")))


def test_relay_a_page_spooled_in_its_channel_folder_is_spooled_not_sent(world: World, tmp_path: Path) -> None:
    """Core 0.3.0 spools under `spool/<channel>/`: counting the flat `spool/*.json` saw nothing and answered `sent`."""
    root = tmp_path / "alerts"
    Wire(tg=down).install(world, root)
    r = page(world, priority=3)
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "spooled", "channels": {"telegram": "spooled"}}
    assert spooled(root, "telegram") == 1 and spooled(root, "pushover") == 0


def test_relay_pushover_up_telegram_down_is_sent_and_says_which_channel_took_it(world: World, tmp_path: Path) -> None:
    """Delivered on one channel is `sent` (core's rule), even though the other channel's spool grew."""
    root = tmp_path / "alerts"
    wire = Wire(tg=down)
    wire.install(world, root)
    r = page(world, priority=5)
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "sent", "channels": {"pushover": "sent", "telegram": "spooled"}}
    assert spooled(root, "telegram") == 1
    assert len(wire.po) == 2  # the page, then core's fixed "Telegram did not accept a page" notice on Pushover


def test_relay_telegram_up_pushover_refuses_is_sent_and_says_pushover_failed(world: World, tmp_path: Path) -> None:
    root = tmp_path / "alerts"
    wire = Wire(po=refused)
    wire.install(world, root)
    r = page(world, priority=4)
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "sent", "channels": {"pushover": "failed", "telegram": "sent"}}
    assert spooled(root, "pushover") == 0  # a refusal is never spooled
    assert len(wire.tg) == 2  # the page, then core's fixed "Pushover did not accept a page" notice on Telegram


def test_relay_priority_5_spooled_on_every_channel_is_a_503_page_lost_and_stays_spooled(
    world: World, tmp_path: Path
) -> None:
    """W4. Core's relay client counts any 2xx as sent, so a priority-5 page the api sent on no channel is the 503
    `PAGE_LOST` (a loss on the engine), never `200 spooled`. The api keeps its spooled copies and retries them."""
    root = tmp_path / "alerts"
    wire = Wire(tg=down, po=down)
    wire.install(world, root)
    r = page(world, priority=5)
    assert r.status_code == 503, r.text
    assert r.json()["error"] == "PAGE_LOST" and r.json()["codes"] == ["PAGE_LOST", "PAGE_NOT_SENT"]
    assert spooled(root, "pushover") == 1 and spooled(root, "telegram") == 1


def test_relay_priority_5_sent_on_one_channel_and_spooled_on_the_other_is_200_sent(
    world: World, tmp_path: Path
) -> None:
    root = tmp_path / "alerts"
    Wire(po=down).install(world, root)
    r = page(world, priority=5)
    assert r.status_code == 200 and r.json() == {
        "status": "sent",
        "channels": {"pushover": "spooled", "telegram": "sent"},
    }


def test_relay_priority_4_spooled_on_every_channel_keeps_200_spooled(world: World, tmp_path: Path) -> None:
    root = tmp_path / "alerts"
    Wire(tg=down, po=down).install(world, root)
    r = page(world, priority=4)
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "spooled", "channels": {"pushover": "spooled", "telegram": "spooled"}}
    assert spooled(root, "pushover") == 1 and spooled(root, "telegram") == 1


def test_relay_a_repeat_of_a_priority_5_page_still_waiting_is_a_503_not_200_suppressed(
    world: World, tmp_path: Path
) -> None:
    """Core holds a repeat while an earlier copy for the same key waits in a channel's spool (no second copy), and
    answers `suppressed`; nothing was sent, so the relay still answers the loss."""
    root = tmp_path / "alerts"
    Wire(tg=down, po=down).install(world, root)
    assert page(world, priority=5).status_code == 503
    r = page(world, priority=5)
    assert r.status_code == 503 and r.json()["error"] == "PAGE_LOST"
    assert spooled(root, "pushover") == 1 and spooled(root, "telegram") == 1  # no second copy


def test_relay_503_page_lost_is_a_loss_not_a_spool(world: World, tmp_path: Path) -> None:
    """W4. A priority-5 page every channel refused is the 503 `PAGE_LOST` core's relay client reads as a loss (it
    checks the status and `error`), with nothing spooled anywhere."""
    root = tmp_path / "alerts"
    Wire(tg=refused, po=refused).install(world, root)
    r = page(world, priority=5)
    assert r.status_code == 503
    assert r.json()["error"] == "PAGE_LOST" and r.json()["codes"] == ["PAGE_LOST", "PAGE_NOT_SPOOLED"]
    assert spooled(root, "pushover") == 0 and spooled(root, "telegram") == 0
    assert not list((root / "spool").glob("*.json"))


def test_relay_an_earlier_priority_5_page_unsent_after_60_s_is_a_503(world: World, tmp_path: Path) -> None:
    """Core 0.3.0 raises an earlier loss to the next caller: a priority-5 page spooled on every channel and sent on
    none within 60 s. Core has no call to settle that page's 60 s marker after the relay answered its own 503, so
    with no flush thread in between the next caller is answered 503 `PAGE_LOST` too (fail closed), never 200. In
    `serve` the 30 s flush thread is normally the caller that finds it (`test_alerts_flush.py`)."""
    root = tmp_path / "alerts"
    clock = Clock()
    Wire(tg=down, po=down).install(world, root, clock=clock)
    assert page(world, priority=5).status_code == 503  # its own answer: the loss, once
    clock.t += 61
    r = page(world, priority=3, key="later")
    assert r.status_code == 503 and r.json()["error"] == "PAGE_LOST"


def test_relay_priority_3_goes_to_telegram_only_and_a_repeat_is_suppressed(world: World, tmp_path: Path) -> None:
    root = tmp_path / "alerts"
    wire = Wire()
    wire.install(world, root)
    assert page(world, priority=3).json() == {"status": "sent", "channels": {"telegram": "sent"}}
    assert page(world, priority=3).json() == {"status": "suppressed", "channels": {"telegram": "suppressed"}}
    assert wire.po == [] and len(wire.tg) == 1


def test_relay_without_pushover_names_it_not_configured_for_an_urgent_page(world: World, tmp_path: Path) -> None:
    """Pushover is optional (an absent pair is Telegram-only); the answer says so for the pages it would have taken."""
    root = tmp_path / "alerts"
    wire = Wire()
    wire.install(world, root, pushover=False)
    r = page(world, priority=5)
    assert r.json() == {"status": "sent", "channels": {"pushover": "not_configured", "telegram": "sent"}}
    assert wire.po == []


def test_relay_log_line_names_each_channel_and_carries_no_page_text(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(alerts_relay, "log_event", lambda event, level=0, **f: events.append((event, f)))
    Wire(tg=down).install(world, tmp_path / "alerts")
    page(world, priority=5, key="AAPL-stop", message="Bought AAPL at $123.45")
    (fields,) = [f for e, f in events if e == "alert"]
    assert fields["outcome"] == "sent" and fields["pushover"] == "sent" and fields["telegram"] == "spooled"
    assert fields["spooled_total"] == 1
    for leak in ("AAPL", "123.45"):  # the engine's key is logged as scrubbed, like the page
        assert leak not in json.dumps(fields)


def test_relay_a_priority_4_page_every_channel_refused_keeps_200_and_says_failed_on_each(
    world: World, tmp_path: Path
) -> None:
    """Below priority 5 a refusal is not a loss core raises: the status stays core's (`suppressed`, as before 0.3.0;
    a 503 would make the engine spool and resend a page the channels refuse), and `channels` says neither took it."""
    root = tmp_path / "alerts"
    Wire(tg=refused, po=refused).install(world, root)
    r = page(world, priority=4)
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "suppressed", "channels": {"pushover": "failed", "telegram": "failed"}}
    assert spooled(root, "pushover") == 0 and spooled(root, "telegram") == 0
