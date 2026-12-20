"""`POST /internal/alerts` on core 0.3.1: Telegram and Pushover, a spool per channel, and an answer per channel.

Every page here goes through a real core `Alerts` under the relay's role (`api`) whose two channels answer from
in-memory transports (no network).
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
            owner="api",
        )
        object.__setattr__(w.state, "alerts_factory", lambda: alerts)
        return alerts

    def install_fresh(self, w: World, root: Path, *, clock: Clock | None = None) -> Callable[[], Alerts]:
        """A new `Alerts` on the same folder for every request (core 0.3.0's shape; production now keeps one)."""
        tick = clock or Clock()

        def build() -> Alerts:
            return Alerts(
                root,
                TARGET,
                transport=httpx.MockTransport(self._tg),
                pushover_target=PO,
                pushover_transport=httpx.MockTransport(self._po),
                clock=tick,
                owner="api",
            )

        object.__setattr__(w.state, "alerts_factory", build)
        return build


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
    """Core raises an earlier loss to the next caller: a priority-5 page spooled on every channel and sent on none in
    time. Core has no call to settle that page's marker after the relay answered its own 503, so with no flush thread
    in between the next caller is answered 503 `PAGE_LOST` too (fail closed), never 200. Here both requests share one
    `Alerts` (the raising instance: 60 s), as production does (`test_alerts_roles.py`); a new one per request would
    make it 120 s. In `serve` the 30 s flush thread is normally the caller that finds it."""
    root = tmp_path / "alerts"
    clock = Clock()
    Wire(tg=down, po=down).install(world, root, clock=clock)
    assert page(world, priority=5).status_code == 503  # its own answer: the loss, once
    clock.t += 61
    r = page(world, priority=3, key="later")
    assert r.status_code == 503 and r.json()["error"] == "PAGE_LOST"
    assert r.json()["codes"] == ["PAGE_LOST", "EARLIER_PAGE_LOST"]  # not this page's: it was spooled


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


# ---- review of #31: priority, engine and the real key in the dedupe; a 2xx only for a page that went out ------------


def texts(reqs: list[httpx.Request]) -> list[str]:
    return [r.content.decode() for r in reqs]


def test_relay_p5_after_a_spooled_p4_on_the_same_key_with_telegram_refusing_is_503(
    world: World, tmp_path: Path
) -> None:
    """Both down: the key at priority 4 is `200 spooled` and latched `via=spooled` on both channels. Then Telegram
    refuses and Pushover is still down: the key at priority 5 went out nowhere, so it is the 503, never 200."""
    root, clock = tmp_path / "alerts", Clock()
    wire = Wire(tg=down, po=down)
    wire.install(world, root, clock=clock)
    assert page(world, priority=4, key="k").json()["status"] == "spooled"
    wire.tg_handler = refused
    r = page(world, priority=5, key="k", message="protect failed")
    assert r.status_code == 503 and r.json()["error"] == "PAGE_LOST", r.text


def test_relay_p5_after_a_spooled_p4_mirror_pushover_refusing_telegram_down_is_503(
    world: World, tmp_path: Path
) -> None:
    root, clock = tmp_path / "alerts", Clock()
    wire = Wire(tg=down, po=down)
    wire.install(world, root, clock=clock)
    assert page(world, priority=4, key="k").json()["status"] == "spooled"
    wire.po_handler = refused
    clock.t += 6
    r = page(world, priority=5, key="k", message="protect failed")
    assert r.status_code == 503 and r.json()["error"] == "PAGE_LOST", r.text


def test_relay_p5_after_the_same_key_sent_at_p3_is_sent_not_suppressed(world: World, tmp_path: Path) -> None:
    wire = Wire()
    wire.install(world, tmp_path / "alerts", pushover=False)
    assert page(world, priority=3, key="k", message="minor note").json()["status"] == "sent"
    r = page(world, priority=5, key="k", message="protect failed")
    assert r.status_code == 200 and r.json()["status"] == "sent", r.text
    assert len(wire.tg) == 2 and "protect failed" in texts(wire.tg)[1]


def test_relay_p5_after_the_same_key_sent_at_p3_with_telegram_down_is_503(world: World, tmp_path: Path) -> None:
    wire = Wire()
    wire.install(world, tmp_path / "alerts", pushover=False)
    assert page(world, priority=3, key="k", message="minor note").json()["status"] == "sent"
    wire.tg_handler = down
    r = page(world, priority=5, key="k", message="protect failed")
    assert r.status_code == 503 and r.json()["error"] == "PAGE_LOST", r.text


def test_relay_p5_with_pushover_absent_and_telegram_refusing_is_503(world: World, tmp_path: Path) -> None:
    Wire(tg=refused).install(world, tmp_path / "alerts", pushover=False)
    r = page(world, priority=5)
    assert r.status_code == 503 and r.json()["codes"] == ["PAGE_LOST", "PAGE_NOT_SPOOLED"]


def test_relay_two_engines_with_the_same_key_each_page(world: World, tmp_path: Path) -> None:
    from quantdesk_api.alerts_relay import AlertIn, relay

    wire = Wire()
    wire.install(world, tmp_path / "alerts", pushover=False)
    body = {"key": "protect-failed", "priority": 3, "title": "Engine", "message": "protect failed", "at": NOW}
    assert relay(world.state, AlertIn.model_validate(body), "engine-a")["status"] == "sent"
    assert relay(world.state, AlertIn.model_validate(body), "engine-b")["status"] == "sent"
    assert relay(world.state, AlertIn.model_validate(body), "engine-a")["status"] == "suppressed"
    assert len(wire.tg) == 2


def test_relay_keys_that_scrub_alike_each_page(world: World, tmp_path: Path) -> None:
    """`AAPL-stop` and `MSFT-stop` both scrub to the same key; the latch tells them apart by a digest of the raw key."""
    wire = Wire()
    wire.install(world, tmp_path / "alerts", pushover=False)
    assert page(world, priority=5, key="AAPL-stop").json()["status"] == "sent"
    assert page(world, priority=5, key="MSFT-stop").json()["status"] == "sent"
    assert len(wire.tg) == 2


def test_relay_the_key_digest_is_in_the_latch_only(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(alerts_relay, "log_event", lambda event, level=0, **f: events.append((event, f)))
    root = tmp_path / "alerts"
    wire = Wire(po=down)
    wire.install(world, root)
    digest = hashlib.sha256(b"AAPL-stop").hexdigest()[:12]
    r = page(world, priority=5, key="AAPL-stop")
    assert r.status_code == 200
    assert digest in (root / "state.json").read_text()  # the latch holds it
    seen = r.text + json.dumps([f for _e, f in events]) + "".join(texts(wire.tg) + texts(wire.po))
    for f in (root / "spool").rglob("*.json"):  # a spooled page: its key, title and message carry no digest
        doc = json.loads(f.read_text())
        seen += json.dumps({k: doc.get(k) for k in ("key", "title", "message")})
    assert digest not in seen and "AAPL" not in seen


def test_relay_priority_5_pages_again_in_the_next_30_minute_window(world: World, tmp_path: Path) -> None:
    """Core's own re-page rule (`REPAGE_S`) for priority 4-5: a key still firing pages again every 30 minutes."""
    wire = Wire()
    wire.install(world, tmp_path / "alerts", pushover=False)
    assert page(world, priority=5).json()["status"] == "sent"
    assert page(world, priority=5).json()["status"] == "suppressed"
    world.clock.advance(1800)
    assert page(world, priority=5).json()["status"] == "sent"
    assert len(wire.tg) == 2


def test_relay_priority_3_stays_once_per_new_york_day(world: World, tmp_path: Path) -> None:
    wire = Wire()
    wire.install(world, tmp_path / "alerts", pushover=False)
    assert page(world, priority=3).json()["status"] == "sent"
    world.clock.advance(1800)
    assert page(world, priority=3).json()["status"] == "suppressed"
    assert len(wire.tg) == 1


def test_relay_with_a_new_alerts_per_request_spools_then_answers_503_for_p5(world: World, tmp_path: Path) -> None:
    root = tmp_path / "alerts"
    wire = Wire(tg=down, po=down)
    wire.install_fresh(world, root)
    assert page(world, priority=4, key="a").json() == {
        "status": "spooled",
        "channels": {"pushover": "spooled", "telegram": "spooled"},
    }
    assert page(world, priority=5, key="b").status_code == 503
    wire.tg_handler, wire.po_handler = ok_tg, ok_po
    r = page(world, priority=5, key="c")
    assert r.json()["status"] == "sent"
    assert spooled(root, "telegram") == 0  # the earlier copies went out on the way


def test_relay_and_the_flush_thread_do_not_post_one_spooled_page_twice(world: World, tmp_path: Path) -> None:
    import threading
    import time

    from quantdesk_api.alerts_flush import AlertsFlush

    root = tmp_path / "alerts"
    wire = Wire(tg=down)
    alerts = wire.install(world, root, pushover=False)
    assert page(world, priority=3, key="first", message="alpha note").json()["status"] == "spooled"

    def slow_ok(req: httpx.Request) -> httpx.Response:
        time.sleep(0.5)
        return httpx.Response(200, json={"ok": True})

    wire.tg_handler = slow_ok
    n0 = len(wire.tg)
    t = threading.Thread(target=AlertsFlush(world.state, lambda: alerts).tick)
    t.start()
    time.sleep(0.1)
    page(world, priority=3, key="second", message="beta note")
    t.join()
    assert len([r for r in wire.tg[n0:] if b"alpha" in r.content]) == 1


def test_relay_goes_on_when_the_pager_lock_is_held_past_its_wait(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A duplicate is acceptable, a delay or a loss is not: past the bounded wait the relay pages without the lock."""
    import fcntl
    import os

    from quantdesk_api import pager_lock

    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(pager_lock, "log_event", lambda event, level=0, **f: events.append((event, f)))
    monkeypatch.setattr(pager_lock, "WAIT_S", 0.2)
    Wire().install(world, tmp_path / "alerts", pushover=False)
    fd = os.open(world.runtime.data_dir / pager_lock.LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)  # another process holds it
    try:
        assert page(world, priority=3).json()["status"] == "sent"
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert ("pager_lock", {"outcome": "timeout", "caller": "relay"}) in events


def test_d032_a_page_from_the_paper_desk_keeps_its_paper_prefix_on_both_channels(world: World, tmp_path: Path) -> None:
    """D-032 Q9: execution starts every page text on the paper account with `PAPER:` (core's pager, from the gateway's
    policy). The relay scrubs the text again with core 0.4.0's sanitiser, which keeps that word: the owner sees it."""
    root = tmp_path / "alerts"
    wire = Wire()
    wire.install(world, root)
    r = page(world, title="PAPER: Engine", message="PAPER: protect failed")
    assert r.json()["status"] == "sent"
    assert len(wire.tg) == 1 and len(wire.po) == 1
    tg = json.loads(wire.tg[0].content)
    assert "PAPER: Engine" in tg["text"] and "PAPER: protect failed" in tg["text"]
    assert b"PAPER%3A+protect+failed" in wire.po[0].content or b"PAPER: protect failed" in wire.po[0].content
