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


# `quantdesk-infra` `bin/qd-job` line 16: every argument it passes must match this, or it refuses the command.
QD_JOB_ARG = r"[A-Za-z0-9._=:/-]{1,64}"


def test_the_clear_command_the_owner_types_passes_qd_jobs_argument_rule(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`qd-job` refuses any argument with a `+`: the record prints `last_at` in the `...Z` form, the command line built
    from that print passes `qd-job`'s rule, and `--through` takes that form only."""
    import re

    monkeypatch.setenv("QD_DATA_DIR", str(world.runtime.data_dir))
    page_lost.record(world.runtime.data_dir, world.state.now(), "relay")
    capsys.readouterr()
    assert entry.main(["clear-page-lost"]) == 2
    out = capsys.readouterr().out
    told = out.split("clear-page-lost ", 1)[1].split()
    assert told[0] == "--through"
    last_at = told[1]
    assert last_at.endswith("Z") and "+" not in last_at
    assert json.loads(_record(world).read_text())["last_at"] == last_at
    for arg in ["clear-page-lost", "job", "clear-page-lost", "--through", last_at]:
        assert re.fullmatch(QD_JOB_ARG, arg), arg
    offset = last_at.removesuffix("Z") + "+00:00"
    assert entry.main(["clear-page-lost", "--through", offset]) == 2, "the +00:00 form is not accepted"
    assert _record(world).exists()
    assert entry.main(["clear-page-lost", "--through", last_at]) == 0
    assert not _record(world).exists()


def test_through_unreadable_clears_only_a_record_that_cannot_be_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QD_DATA_DIR", str(world.runtime.data_dir))
    page_lost.record(world.runtime.data_dir, world.state.now(), "relay")
    assert entry.main(["clear-page-lost", "--through", page_lost.UNREADABLE]) == 1, "a readable record is refused"
    assert _record(world).exists()
    _record(world).write_text("{not json")
    assert entry.main(["clear-page-lost", "--through", page_lost.UNREADABLE]) == 0
    assert not _record(world).exists()


def test_a_digest_loss_writes_a_record_of_times_and_a_count_only(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from quantdesk_core.alerts import PageLostError

    production(monkeypatch, world, Wire(tg=down, po=down), Clock())
    alerts = entry._pagers(world.runtime)[0]
    assert alerts is not None

    def lost(*a: object, **k: object) -> None:
        raise PageLostError()

    monkeypatch.setattr(alerts, "notify", lost)
    assert jobs.run_digest(world.state, alerts, None) == 1
    doc = json.loads(_record(world).read_text())
    stamp = page_lost.stamp(world.state.now())
    assert doc == {"first_at": stamp, "last_at": stamp, "count": 1}


def test_a_priority_5_page_with_no_pager_is_recorded_and_the_check_fails(world: World) -> None:
    """The pager cannot be built (a bad Telegram pair): the relay answers 503 PAGER_UNAVAILABLE, and a priority-5 page
    it could not send anywhere is a loss like any other."""
    from quantdesk_api.errors import ApiError

    def broken() -> object:
        raise ApiError(503, "PAGER_UNAVAILABLE")

    object.__setattr__(world.state, "alerts_factory", broken)
    assert page(world, priority=4).status_code == 503
    assert not _record(world).exists(), "a priority-4 page is not a priority-5 loss"
    r = page(world, priority=5)
    assert r.status_code == 503 and "PAGER_UNAVAILABLE" in r.text
    assert _record(world).exists()
    w = _watch(world)
    w.tick()
    assert _pages(w.tick()) == ("fail", PAGE_LOST)


def test_the_check_never_pings_success_while_the_api_cannot_page(world: World) -> None:
    """No loss on record, but no page can be sent: the check fails PAGER_UNAVAILABLE, and recovers when it can."""
    from quantdesk_api.errors import ApiError

    can = {"page": False}

    def probe() -> object:
        if not can["page"]:
            raise ApiError(503, "PAGER_UNAVAILABLE")
        return object()

    w = DeskWatch(world.state, _HC(), session=_session(), pager=probe)
    w.tick()
    assert _pages(w.tick()) == ("fail", "PAGER_UNAVAILABLE")
    can["page"] = True
    w.tick()
    w.tick()
    assert _pages(w.tick()) == ("", "none_lost")
    assert not _record(world).exists()


def test_serve_gives_the_watch_the_relays_pager(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    import secrets as pysecrets

    from quantdesk_api import alerts_relay

    (world.runtime.secrets_dir / "qd_hc_ping_key").write_text(pysecrets.token_urlsafe(16))
    w = entry.build_watch(world.state)
    assert w is not None and w.pager is not None
    called: list[object] = []
    monkeypatch.setattr(alerts_relay, "alerts_for", called.append)
    w.pager()
    assert called == [world.state]


def test_an_anchor_with_no_pager_records_its_lost_page(world: World) -> None:
    from tests.unit.test_alerts_roles import _break_the_chain

    _break_the_chain(world)
    assert jobs.run_anchor(world.state, None, None) == 1
    assert _record(world).exists()


def test_a_restart_on_a_folder_that_still_cannot_take_the_record_fails_from_the_first_tick(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The in-process hold dies with the process; a new process on the same unwritable folder fails anyway."""
    monkeypatch.setattr(page_lost, "_unrecorded", [])  # a fresh process: nothing held in memory
    data = world.runtime.data_dir
    data.chmod(0o500)
    try:
        w = _watch(world)
        w.tick()
        assert _pages(w.tick()) == ("fail", PAGE_LOST)
    finally:
        data.chmod(0o700)


def test_every_serve_process_says_so_on_its_own_health(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Not only the watch's leader: each process's /health carries `page_record` down while a loss is held, including
    one this process could not write."""
    monkeypatch.setattr(page_lost, "_unrecorded", [])

    def checks() -> dict[str, Any]:
        body = world.get("/health").json()
        return {c["name"]: c for c in body["api"]["checks"]}

    assert checks()["page_record"]["status"] == "ok"
    real = page_lost._write

    def refused(*a: object, **k: object) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(page_lost, "_write", refused)
    page_lost.record(world.runtime.data_dir, world.state.now(), "relay")
    c = checks()["page_record"]
    assert c["status"] == "down" and c["code"] == "PAGE_LOST"
    monkeypatch.setattr(page_lost, "_write", real)
    assert checks()["page_record"]["status"] == "down", "now written: on record until the owner clears it"


@pytest.mark.parametrize("job", ["anchor", "digest"])
def test_a_job_exits_1_only_because_it_holds_an_unwritten_loss(
    world: World, monkeypatch: pytest.MonkeyPatch, job: str
) -> None:
    """Nothing else is wrong: the chain is intact, the digest is built, no page of this run is lost. The process holds
    a loss it could not write (the folder still refuses it), so the job exits 1 and the host's `OnFailure` pages."""
    run = jobs.run_anchor if job == "anchor" else jobs.run_digest
    assert run(world.state, None, None) == 0, "the same run with nothing held exits 0"

    def refused(*a: object, **k: object) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(page_lost, "_unrecorded", [])
    monkeypatch.setattr(page_lost, "_write", refused)
    page_lost.record(world.runtime.data_dir, world.state.now(), "relay")
    assert page_lost._unrecorded, "the loss is held in the process, unwritten"
    assert run(world.state, None, None) == 1
