"""The periodic flush of the api's pager spools: retries without a next page, logs a loss, one per data folder."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from quantdesk_core.alerts import Alerts

from quantdesk_api import alerts_flush
from quantdesk_api.alerts_flush import AlertsFlush
from quantdesk_api.app import create_app
from quantdesk_api.errors import ApiError
from tests.conftest import World
from tests.unit.test_alerts_relay import Clock, Wire, down, ok_po, ok_tg, page, spooled


def test_flush_retries_a_spooled_relay_page_without_waiting_for_the_next_page(world: World, tmp_path: Path) -> None:
    root, clock = tmp_path / "alerts", Clock()
    wire = Wire(tg=down, po=down)
    alerts = wire.install(world, root, clock=clock)
    assert page(world, priority=4).json()["status"] == "spooled"
    wire.tg_handler, wire.po_handler = ok_tg, ok_po  # both channels are back; no new page comes
    clock.t += 6  # past Pushover's 5 s gap between requests
    assert AlertsFlush(world.state, lambda: alerts).tick() == "ok"
    assert spooled(root, "telegram") == 0 and spooled(root, "pushover") == 0
    assert len(wire.tg) == 2 and len(wire.po) == 2  # the failed try, then the flush's retry, on each


def test_flush_finds_a_loss_logs_it_once_and_never_raises(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A priority-5 page spooled everywhere: the relay answers its own 503; 60 s on, the flush's round finds the same
    page unsent, logs one fixed word with no page text and claims core's marker, so no later caller gets that loss."""
    events: list[tuple[str, int, dict[str, object]]] = []
    monkeypatch.setattr(alerts_flush, "log_event", lambda event, level=20, **f: events.append((event, level, f)))
    root, clock = tmp_path / "alerts", Clock()
    alerts = Wire(tg=down, po=down).install(world, root, clock=clock)
    assert page(world, priority=5, message="Bought AAPL at $123.45").status_code == 503
    clock.t += 61
    flush = AlertsFlush(world.state, lambda: alerts)
    assert flush.tick() == "page_lost"
    assert events == [("alerts_flush", 40, {"outcome": "page_lost", "code": "PAGE_LOST"})]
    assert flush.tick() == "ok"  # raised once
    assert page(world, priority=3, key="later").status_code == 200  # and not again to the next caller
    assert spooled(root, "telegram") >= 1  # the copy is kept and retried


def test_flush_a_pager_that_cannot_be_built_is_logged_not_raised(world: World) -> None:
    def broken() -> Alerts:
        raise ApiError(503, "PAGER_UNAVAILABLE")

    assert AlertsFlush(world.state, broken).tick() == "pager_unavailable"


def test_flush_thread_runs_off_the_event_loop_outlives_a_failing_round_and_stops_cleanly(world: World) -> None:
    calls: list[str] = []
    ran = threading.Event()

    def factory() -> Any:
        calls.append(threading.current_thread().name)
        if len(calls) >= 3:
            ran.set()
        raise RuntimeError("a fault in one round")

    flush = AlertsFlush(world.state, factory, tick_s=0.01)
    with TestClient(create_app(world.state, None, flush)) as client:
        assert flush.alive()
        assert client.get("/livez").status_code == 200
        assert ran.wait(10), "the thread kept running after rounds that raised"
    assert not flush.alive(), "shutdown stops the thread"
    assert set(calls) == {alerts_flush.THREAD_NAME}
    other = AlertsFlush(world.state, factory)
    assert other._own_lock(), "the stopped thread released the data folder's lock"
    other._release_lock()


def test_flush_one_flusher_per_data_folder(world: World) -> None:
    rounds: list[int] = []

    def factory() -> Any:
        rounds.append(1)
        raise RuntimeError("unused")

    first, second = AlertsFlush(world.state, factory), AlertsFlush(world.state, factory, tick_s=0.01)
    assert first._own_lock()
    try:
        second.start()
        threading.Event().wait(0.1)
        assert second.stop() and rounds == [], "a second process on the same data folder flushes nothing"
    finally:
        first._release_lock()


def test_stop_without_start_is_true(world: World) -> None:
    assert AlertsFlush(world.state, lambda: None).stop()  # type: ignore[arg-type,return-value]
