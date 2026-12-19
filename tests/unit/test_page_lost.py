"""A priority-5 page the api could not deliver reaches the owner another way: `qd-api-page-lost` on healthchecks.io.

The relay answers an engine's lost priority-5 page with 503 `PAGE_LOST`, and the engine has no egress: it can only
journal it. The api's own pager is the same Pushover and Telegram pair that just failed, so a page of its own would be
lost too. healthchecks.io is a separate channel. Every loss the api sees (the relay's 503, the flush thread's
`page_lost`, a job's exit check) is recorded in `<data>/page-lost.json`, and the desk watch fails `qd-api-page-lost`
with the fixed word `PAGE_LOST` from that record. The check stays failed until the owner runs
`python -m quantdesk_api clear-page-lost`: it never heals by itself on a good tick, a later delivered page or a
restart. It is a check of its own, so a held loss never masks a later `SNAPSHOT_STALE` on `qd-api-desk-watch`.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine

from quantdesk_api import __main__ as entry
from quantdesk_api import alerts_flush, jobs, page_lost
from quantdesk_api.alerts_flush import AlertsFlush
from quantdesk_api.db import make_sessionmaker
from quantdesk_api.desk_watch import PAGE_LOST, SLUG_CLONE, SLUG_DESK, SLUG_PAGES, DeskWatch
from tests.conftest import World
from tests.unit.test_alerts_relay import Clock, Wire, down, page
from tests.unit.test_alerts_roles import GRACE, production
from tests.unit.test_desk_watch import _HC, _session


def _watch(world: World, hc: _HC | None = None) -> DeskWatch:
    return DeskWatch(world.state, hc or _HC(), session=_session())


def _pages(sent: dict[str, tuple[str, str]]) -> tuple[str, str] | None:
    return sent.get(SLUG_PAGES)


def _record(world: World) -> Path:
    return world.runtime.data_dir / page_lost.FILE


def test_a_relayed_priority_5_page_lost_fails_qd_api_page_lost_while_the_desk_is_quiet(
    world: World, tmp_path: Path
) -> None:
    """Disarmed and flat (the desk check is `quiet`), both channels down: the engine's priority-5 page is answered 503
    and nothing else would ever tell the owner. The page check fails within two ticks, the desk check stays quiet."""
    Wire(tg=down, po=down).install(world, tmp_path / "alerts")
    w = _watch(world)
    assert _pages(w.tick()) == ("", "none_lost")
    assert page(world, priority=5).status_code == 503
    w.tick()
    sent = w.tick()
    assert _pages(sent) == ("fail", PAGE_LOST)
    assert sent[SLUG_DESK] == ("", "quiet"), "a page loss is its own check, never mixed into the desk's"


def test_the_page_lost_check_stays_failed_across_ticks_a_delivered_page_and_a_restart(
    world: World, tmp_path: Path
) -> None:
    """Never self-healing: twenty good minutes, a later page that goes out, and a new watcher (an api restart) all
    leave it failed. Only the owner's clear ends it."""
    wire = Wire(tg=down, po=down)
    wire.install(world, tmp_path / "alerts")
    assert page(world, priority=5).status_code == 503
    w = _watch(world)
    for _ in range(20):
        world.clock.advance(60)
        assert _pages(w.tick()) in (None, ("fail", PAGE_LOST))
    assert _pages(w.tick()) == ("fail", PAGE_LOST)
    wire.tg_handler = wire.po_handler = lambda req: (
        Wire().tg_handler(req) if "telegram" in str(req.url) else Wire().po_handler(req)
    )
    assert page(world, priority=5, key="later").status_code == 200
    assert _pages(w.tick()) == ("fail", PAGE_LOST)
    restarted = _watch(world)
    restarted.tick()
    assert _pages(restarted.tick()) == ("fail", PAGE_LOST)


def test_the_page_lost_check_clears_only_when_the_owner_runs_clear_page_lost(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    Wire(tg=down, po=down).install(world, tmp_path / "alerts")
    assert page(world, priority=5).status_code == 503
    w = _watch(world)
    w.tick()
    assert _pages(w.tick()) == ("fail", PAGE_LOST)
    logged: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(page_lost, "log_event", lambda ev, **kw: logged.append((ev, kw)))
    monkeypatch.setenv("QD_DATA_DIR", str(world.runtime.data_dir))
    held = json.loads(_record(world).read_text())
    assert entry.main(["clear-page-lost", "--through", held["last_at"]]) == 0
    assert not _record(world).exists()
    assert ("page_lost", {"outcome": "cleared", **held}) in logged
    w.tick()  # one good tick: two bad ones are still in the window of three
    assert _pages(w.tick()) == ("", "none_lost")
    assert entry.main(["clear-page-lost"]) == 0, "clearing nothing is not an error"
    assert ("page_lost", {"outcome": "none_held"}) in logged


def test_a_priority_4_page_spooled_everywhere_records_no_loss(world: World, tmp_path: Path) -> None:
    Wire(tg=down, po=down).install(world, tmp_path / "alerts")
    assert page(world, priority=4).status_code == 200
    w = _watch(world)
    w.tick()
    assert _pages(w.tick()) == ("", "none_lost")
    assert not _record(world).exists()


def test_a_loss_the_flush_thread_finds_is_recorded(world: World, tmp_path: Path) -> None:
    """A loss the relay did not answer (claimed by the flush round at 60 s, e.g. a page relayed before a restart)."""
    clock = Clock()
    alerts = Wire(tg=down, po=down).install(world, tmp_path / "alerts", clock=clock)
    assert page(world, priority=5).status_code == 503
    _record(world).unlink()  # as if the 503's own record were cleared already: the flush's loss must stand alone
    clock.t += 61
    assert AlertsFlush(world.state, lambda: alerts).tick() == "page_lost"
    assert _record(world).exists()


def test_a_loss_a_jobs_exit_check_finds_is_recorded(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.test_audit import put

    clock = Clock()
    production(monkeypatch, world, Wire(tg=down, po=down), clock)
    put(world, 3)
    assert page(world, priority=5).status_code == 503
    _record(world).unlink()
    clock.t += GRACE + 1
    assert jobs.run_anchor(world.state, entry._pagers(world.runtime)[0], None) == 1
    assert _record(world).exists()


def test_an_unreadable_loss_record_fails_the_check(world: World) -> None:
    """Fail closed (rule 8): a record that cannot be read is a loss, never `none_lost`."""
    _record(world).write_text("{not json")
    w = _watch(world)
    w.tick()
    assert _pages(w.tick()) == ("fail", PAGE_LOST)


def test_the_loss_record_carries_no_page_text(world: World, tmp_path: Path) -> None:
    Wire(tg=down, po=down).install(world, tmp_path / "alerts")
    assert page(world, priority=5, key="AAPL-stop", message="Bought AAPL at $123.45").status_code == 503
    assert page(world, priority=5, key="MSFT-stop", message="Bought MSFT at $1.00").status_code == 503
    text = _record(world).read_text()
    for word in ("AAPL", "MSFT", "123.45", "Bought", "stop"):
        assert word not in text
    doc = json.loads(text)
    assert set(doc) == {"first_at", "last_at", "count"} and doc["count"] == 2


def test_the_page_lost_check_is_judged_when_the_database_is_unreadable(world: World, tmp_path: Path) -> None:
    """It reads a file, not the database: an outage of the database must not hold back the page check."""
    _record(world).write_text(
        json.dumps({"first_at": "2026-12-19T00:00:00+00:00", "last_at": "2026-12-19T00:00:00+00:00", "count": 1})
    )
    broken = create_engine(f"sqlite:///{tmp_path / 'missing' / 'no.db'}")
    state = dataclasses.replace(world.state, session_factory=make_sessionmaker(broken))
    w = DeskWatch(state, _HC(), session=_session())
    w.tick()
    sent = w.tick()
    assert _pages(sent) == ("fail", PAGE_LOST)
    assert sent[SLUG_CLONE][0] == "fail"


def test_the_flush_log_is_unchanged(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The flush still logs its one fixed word; the record is in addition."""
    events: list[tuple[str, int, dict[str, object]]] = []
    monkeypatch.setattr(alerts_flush, "log_event", lambda event, level=20, **f: events.append((event, level, f)))
    clock = Clock()
    alerts = Wire(tg=down, po=down).install(world, tmp_path / "alerts", clock=clock)
    assert page(world, priority=5).status_code == 503
    clock.t += 61
    assert AlertsFlush(world.state, lambda: alerts).tick() == "page_lost"
    assert events == [("alerts_flush", 40, {"outcome": "page_lost", "code": "PAGE_LOST"})]


def test_the_anchors_own_lost_priority_5_page_is_recorded(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Core raises a lost page once and marks it raised before it raises: the anchor's own `fire` is the only place
    that sees its loss, and the exit check will not see it again. It is recorded there."""
    from quantdesk_core.alerts import PageLostError

    from tests.unit.test_alerts_roles import _break_the_chain

    production(monkeypatch, world, Wire(tg=down, po=down), Clock())
    alerts = entry._pagers(world.runtime)[0]
    assert alerts is not None

    def lost(*a: object, **k: object) -> None:
        raise PageLostError()

    monkeypatch.setattr(alerts, "fire", lost)
    _break_the_chain(world)
    assert jobs.run_anchor(world.state, alerts, None) == 1
    assert _record(world).exists()


def test_a_loss_that_cannot_be_written_still_fails_the_check_and_lands_once_it_can(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail closed: a record that cannot be written is held in the process, the check pings PAGE_LOST, and the loss is
    written as soon as the folder takes it, so it then waits for the owner's clear like any other."""
    monkeypatch.setattr(page_lost, "_unrecorded", [])
    real = page_lost._write

    def refused(*a: object, **k: object) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(page_lost, "_write", refused)
    page_lost.record(world.runtime.data_dir, world.state.now(), "relay")
    assert not _record(world).exists()
    w = _watch(world)
    w.tick()
    assert _pages(w.tick()) == ("fail", PAGE_LOST)
    monkeypatch.setattr(page_lost, "_write", real)
    w.tick()
    assert _record(world).exists() and json.loads(_record(world).read_text())["count"] == 1
    for _ in range(3):
        assert _pages(w.tick()) == ("fail", PAGE_LOST)


@pytest.mark.parametrize("how", ["missing", "unreadable", "a file"])
def test_a_data_folder_that_cannot_be_read_or_written_fails_the_check(world: World, how: str) -> None:
    data = world.runtime.data_dir
    if how == "missing":
        state = dataclasses.replace(world.state, runtime=dataclasses.replace(world.runtime, data_dir=data / "gone"))
    elif how == "a file":
        (data / "plain").write_text("x")
        state = dataclasses.replace(world.state, runtime=dataclasses.replace(world.runtime, data_dir=data / "plain"))
    else:
        state = world.state
        data.chmod(0o500)  # readable, not writable: a loss could not be recorded there
    try:
        w = DeskWatch(state, _HC(), session=_session())
        w.tick()
        assert _pages(w.tick()) == ("fail", PAGE_LOST)
    finally:
        data.chmod(0o700)


def test_clear_names_the_last_loss_the_owner_saw(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--through <last_at>` must equal the record's `last_at`: a loss recorded after the owner looked is never cleared
    unseen. Without it, or on a mismatch, nothing is cleared and the current count and last_at are printed."""
    monkeypatch.setenv("QD_DATA_DIR", str(world.runtime.data_dir))
    page_lost.record(world.runtime.data_dir, world.state.now(), "relay")
    seen = json.loads(_record(world).read_text())
    world.clock.advance(60)
    page_lost.record(world.runtime.data_dir, world.state.now(), "flush")  # after the owner looked
    now = json.loads(_record(world).read_text())
    capsys.readouterr()
    assert entry.main(["clear-page-lost"]) == 2
    out = capsys.readouterr().out
    assert f"count {now['count']}" in out and now["last_at"] in out
    assert entry.main(["clear-page-lost", "--through", seen["last_at"]]) == 1
    out = capsys.readouterr().out
    assert "refused" in out and f"count {now['count']}" in out and now["last_at"] in out
    assert _record(world).exists()
    assert entry.main(["clear-page-lost", "--through", now["last_at"]]) == 0
    assert not _record(world).exists()


def test_the_record_and_its_folder_are_fsynced(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    synced: list[int] = []
    real = os.fsync

    def fsync(fd: int) -> None:
        synced.append(fd)
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    page_lost.record(world.runtime.data_dir, world.state.now(), "relay")
    assert len(synced) >= 2, "the temporary file and the folder"
