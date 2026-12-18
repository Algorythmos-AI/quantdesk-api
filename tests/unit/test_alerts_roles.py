"""Core 0.3.1 roles on the api's one pager folder: the relay's requests and the flush thread page as `api`, the anchor
and digest jobs as `api-jobs`, and each job ends with core's exit check.

Every `Alerts` here is a real core `Alerts` on a tmp folder whose channels fail (in-memory transports) and whose clock
the test moves. The production construction sites run unchanged: `Alerts.from_secrets` is replaced by a builder that
keeps the `owner` each site passes and swaps only the secrets for test transports.
"""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from quantdesk_core import alerts as core_alerts
from quantdesk_core import pushover as core_pushover
from quantdesk_core.alerts import Alerts
from quantdesk_core.config import ConfigError

from quantdesk_api import __main__ as entry
from quantdesk_api import alerts_flush, alerts_relay, health, jobs
from tests.conftest import World
from tests.unit.test_alerts_relay import PO, TARGET, Clock, Wire, down, page, spooled

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "quantdesk_api"
GRACE = core_alerts.P5_SEND_WITHIN_S + core_alerts.P5_FALLBACK_GRACE_S  # 120 s: another instance's claim


def production(
    monkeypatch: pytest.MonkeyPatch, world: World, wire: Wire, clock: Clock, *, pushover: bool = True
) -> list[str | None]:
    """Route every `Alerts.from_secrets` (the relay's `alerts_for`, which the flush thread shares, and the jobs'
    `_pagers`) to a real core `Alerts` on the same folder with the wire's transports and the test clock; returns each
    build's owner. Pushover is on when its two secret files (test values) form a usable pair, as in core."""
    if pushover:
        write_pushover(world)
    owners: list[str | None] = []

    def build(
        cls: type[Alerts], /, root: Path, secrets_dir: Path, base: str = "", proxy: str | None = None, **kw: Any
    ) -> Alerts:
        if (secrets_dir / "telegram-broken").exists():
            raise ConfigError("TELEGRAM_SECRETS")
        owners.append(kw.get("owner"))
        return Alerts(
            root,
            TARGET,
            transport=httpx.MockTransport(wire._tg),
            pushover_target=PO if core_pushover.load(secrets_dir).configured else None,
            pushover_transport=httpx.MockTransport(wire._po),
            clock=clock,
            owner=kw.get("owner"),
        )

    monkeypatch.setattr(Alerts, "from_secrets", classmethod(build))
    return owners


def write_pushover(world: World) -> None:
    d = world.runtime.secrets_dir
    (d / core_pushover.TOKEN_FILE).write_text("t" * 30)  # test values, the shape of a token and a user key
    (d / core_pushover.USER_FILE).write_text("u" * 30)


def markers(root: Path) -> tuple[list[str], list[str]]:
    d = root / "spool" / ".p5"
    return sorted(p.stem for p in d.glob("*.json")), sorted(p.stem for p in d.glob("*.taken"))


def quiet_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health, "aggregate", lambda _state, _s: {"status": "ok", "services": [], "api": {"checks": []}})


def events_of(monkeypatch: pytest.MonkeyPatch, *modules: Any) -> list[tuple[str, int, dict[str, Any]]]:
    seen: list[tuple[str, int, dict[str, Any]]] = []
    for m in modules:
        monkeypatch.setattr(m, "log_event", lambda event, level=20, **f: seen.append((event, level, f)))
    return seen


# ---- every construction site passes its role ---------------------------------------------------------------------


def test_every_construction_site_passes_its_role(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """One site without an owner keeps core 0.3.0's claim-everything rule for the whole folder: a job would take a
    relayed page's marker at 60 s, inside the grace the flush thread has."""
    owners = production(monkeypatch, world, Wire(), Clock())
    assert world.state.alerts_factory is None  # the production path, not a test's injected Alerts
    assert alerts_relay.alerts_for(world.state).owner == "api"  # the relay's requests
    assert entry.build_flush(world.state).alerts().owner == "api"  # the flush rounds (the same instance)
    built, _hc = entry._pagers(world.runtime)  # the anchor and digest jobs
    assert built is not None and built.owner == "api-jobs"
    assert owners == ["api", "api-jobs"]
    assert alerts_relay.ROLE == "api" and jobs.ROLE == "api-jobs"


def test_the_relay_and_the_flush_thread_share_one_alerts_per_process(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One long-lived `api` instance, built on first use: every request and every flush round is the raising instance
    of the api's own markers, so core's 60 s first claim and its hold of a repeat apply to relayed pages."""
    owners = production(monkeypatch, world, Wire(), Clock())
    first = alerts_relay.alerts_for(world.state)
    flush = entry.build_flush(world.state)
    assert flush.alerts() is first
    assert page(world, priority=3).status_code == 200
    assert alerts_relay.alerts_for(world.state) is first and flush.alerts() is first
    assert owners == ["api"], "built once"


def test_a_pager_that_cannot_be_built_is_not_cached(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A bad Telegram pair is 503 `PAGER_UNAVAILABLE` on each request, as with a new `Alerts` per request: once the
    pair is fixed, the next request builds the pager, without a restart."""
    from quantdesk_api.errors import ApiError

    owners = production(monkeypatch, world, Wire(), Clock())
    broken = world.runtime.secrets_dir / "telegram-broken"
    broken.write_text("")
    for _ in range(2):
        with pytest.raises(ApiError):
            alerts_relay.alerts_for(world.state)
        assert page(world, priority=3).status_code == 503
    broken.unlink()
    assert page(world, priority=3).status_code == 200
    assert owners == ["api"]


def test_a_pushover_pair_that_appears_later_is_picked_up_and_one_that_works_is_kept(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core reads Pushover as optional: an unusable pair builds a Telegram-only pager. That state is not kept forever
    (a new `Alerts` per request picked the pair up): while the pager has no Pushover, each use checks the two files
    and rebuilds once they form a usable pair. A pager with both channels is kept until the api restarts."""
    owners = production(monkeypatch, world, Wire(), Clock(), pushover=False)
    first = alerts_relay.alerts_for(world.state)
    assert not first.pushover_configured
    assert alerts_relay.alerts_for(world.state) is first  # nothing changed: no rebuild
    write_pushover(world)
    second = alerts_relay.alerts_for(world.state)
    assert second is not first and second.pushover_configured
    (world.runtime.secrets_dir / core_pushover.USER_FILE).write_text("")  # a rotation needs a restart
    assert alerts_relay.alerts_for(world.state) is second
    assert owners == ["api", "api"]


CONSTRUCTORS = {"Alerts", "from_secrets", "for_relay", "for_relay_from_secrets"}


def _calls(tree: ast.AST) -> list[ast.Call]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call)]


def _name(call: ast.Call) -> str:
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""


def test_no_alerts_in_src_is_built_without_an_owner_and_only_the_jobs_exit_with_exiting() -> None:
    """A new construction site that forgets `owner=` fails here, before it reaches the folder. `exiting=True` is a
    job's last call only: a request handler or a flush round that passed it would count every spooled page lost."""
    built: list[str] = []
    exiting: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for call in _calls(tree):
            name = _name(call)
            where = f"{path.name}:{call.lineno}"
            if name in CONSTRUCTORS:
                built.append(where)
                assert any(k.arg == "owner" for k in call.keywords), f"{where} builds core Alerts without owner="
            assert name != "Pager", f"{where}: a Pager here needs its own exit check (Pager.close)"
            if any(k.arg == "exiting" for k in call.keywords):
                exiting.append(f"{path.name}:{name}")
    assert sorted(w.split(":")[0] for w in built) == ["__main__.py", "alerts_relay.py"], built  # the two sites
    assert exiting == ["jobs.py:flush_and_check"]


def test_the_api_roles_are_role_names_core_accepts(tmp_path: Path) -> None:
    for role in (alerts_relay.ROLE, jobs.ROLE):
        assert re.fullmatch(core_alerts.ROLE_PATTERN, role)
        assert Alerts(tmp_path, TARGET, owner=role).owner == role


# ---- the relay, the flush thread and the jobs on one folder -------------------------------------------------------


def test_a_jobs_alerts_never_claims_a_relay_requests_marker_before_the_grace(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relayed priority-5 page spooled everywhere: the engine is answered 503 at once. The digest that runs 90 s
    later leaves the request's marker for the flush thread (core 0.3.0, and any site without an owner, took it at 60 s
    and made the job exit 1); past 120 s anyone may claim it, and the job that does exits 1."""
    clock = Clock()
    root = world.runtime.data_dir / "alerts"
    production(monkeypatch, world, Wire(tg=down, po=down), clock)
    quiet_digest(monkeypatch)
    r = page(world, priority=5)
    assert r.status_code == 503 and r.json()["codes"] == ["PAGE_LOST", "PAGE_NOT_SENT"]  # failed closed at once
    relayed, _ = markers(root)
    assert len(relayed) == 1
    clock.t += 90
    assert jobs.run_digest(world.state, entry._pagers(world.runtime)[0], None) == 0
    assert markers(root) == (relayed, []), "the job took the request's marker inside the grace"
    clock.t += GRACE - 90 + 1
    assert jobs.run_digest(world.state, entry._pagers(world.runtime)[0], None) == 1
    assert markers(root) == ([], relayed)  # claimed once, a tombstone left for the raising instance


def test_the_flush_thread_claims_a_requests_lost_page_at_60_s_and_logs_it_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request and the flush rounds share the `api` instance that raised the page, so its 60 s first claim applies:
    the flush thread finds it 60 s after the page, logs one fixed word, and no later round or caller sees it again.
    (With a new `Alerts` per request it was 120 s: another instance's claim.)"""
    clock = Clock()
    root = world.runtime.data_dir / "alerts"
    production(monkeypatch, world, Wire(tg=down, po=down), clock)
    events = events_of(monkeypatch, alerts_flush)
    assert page(world, priority=5, message="Bought AAPL at $123.45").status_code == 503
    flush = entry.build_flush(world.state)
    clock.t = Clock().t + 59
    assert flush.tick() == "ok"
    assert events == []
    clock.t = Clock().t + 61
    assert flush.tick() == "page_lost"
    assert events == [("alerts_flush", 40, {"outcome": "page_lost", "code": "PAGE_LOST"})]
    clock.t += 30
    assert flush.tick() == "ok"  # once: the marker was claimed
    clock.t += GRACE
    assert flush.tick() == "ok"
    assert page(world, priority=3, key="later").status_code == 200  # and not again to the next caller
    assert len(events) == 1
    assert markers(root) == ([], [])  # the raising instance claimed it: no tombstone left behind
    assert spooled(root, "telegram") >= 1 and spooled(root, "pushover") >= 1  # the copies are kept and retried


def test_a_request_after_60_s_is_answered_an_earlier_loss(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """`EARLIER_PAGE_LOST`: a caller that finds an earlier priority-5 page unsent past its 60 s is answered 503, before
    the flush thread's next round if it comes first. Inside the 60 s it is not."""
    clock = Clock()
    production(monkeypatch, world, Wire(tg=down, po=down), clock)
    assert page(world, priority=5).status_code == 503
    clock.t += 59
    assert page(world, priority=3, key="inside").status_code == 200
    clock.t += 2
    r = page(world, priority=3, key="after")
    assert r.status_code == 503 and r.json()["codes"] == ["PAGE_LOST", "EARLIER_PAGE_LOST"]


def test_a_repeat_of_a_waiting_priority_5_page_is_held_behind_the_first_copy_and_still_503(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core holds a repeat behind a copy its own instance raised. With one `api` instance per process, an engine that
    posts the same priority-5 page three times while both channels are down gets the loss each time, and the spools
    hold one copy under one marker: one emergency when a channel is back, and no spool filling with repeats."""
    clock = Clock()
    root = world.runtime.data_dir / "alerts"
    production(monkeypatch, world, Wire(tg=down, po=down), clock)
    for _ in range(3):
        r = page(world, priority=5)
        assert r.status_code == 503 and r.json()["error"] == "PAGE_LOST", r.text
    assert spooled(root, "pushover") == 1 and spooled(root, "telegram") == 1
    assert len(markers(root)[0]) == 1


# ---- the jobs' exit check -----------------------------------------------------------------------------------------


def _break_the_chain(world: World) -> None:
    from sqlalchemy import update

    from quantdesk_api.models import AuditRow
    from tests.unit.test_audit import put

    put(world, 3)
    with world.engine.begin() as c:
        c.execute(update(AuditRow).where(AuditRow.seq == 2).values(actor="intruder"))


def test_a_job_exits_non_zero_with_its_own_unsent_priority_5_page(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The anchor's priority-5 page is spooled on every channel and the job ends inside its 60 s: no later sweep of this
    process will see it, so the exit check counts it lost now, logs it and the job exits 1 (`OnFailure` pages). The
    marker stays: the api's flush thread raises it again after the grace if it is still unsent."""
    clock = Clock()
    root = world.runtime.data_dir / "alerts"
    production(monkeypatch, world, Wire(tg=down, po=down), clock)
    events = events_of(monkeypatch, jobs, alerts_flush)
    _break_the_chain(world)
    assert jobs.run_anchor(world.state, entry._pagers(world.runtime)[0], None) == 1
    assert ("anchor", 40, {"outcome": "page_lost", "code": "PAGE_LOST"}) in events
    own, _ = markers(root)
    assert len(own) == 1, "the marker stays for another process after the grace"
    flush = entry.build_flush(world.state)
    clock.t += GRACE - 1
    assert flush.tick() == "ok"
    clock.t += 2
    assert flush.tick() == "page_lost"


def test_a_job_that_otherwise_succeeds_exits_1_when_its_exit_check_finds_a_lost_page(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The anchor's chain is fine, but a relayed priority-5 page went out on no channel 120 s ago and no flush round
    claimed it yet: the anchor's exit check finds it, and the job exits 1, the digest's rule for a lost page."""
    from tests.unit.test_audit import put

    clock = Clock()
    production(monkeypatch, world, Wire(tg=down, po=down), clock)
    events = events_of(monkeypatch, jobs)
    put(world, 3)
    assert page(world, priority=5).status_code == 503
    clock.t += GRACE + 1
    assert jobs.run_anchor(world.state, entry._pagers(world.runtime)[0], None) == 1
    assert ("anchor", 40, {"outcome": "page_lost", "code": "PAGE_LOST"}) in events
    clock.t += 30
    assert jobs.run_anchor(world.state, entry._pagers(world.runtime)[0], None) == 0  # raised once


def test_the_exit_check_runs_when_the_job_body_raises(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """In a `finally`: a digest that cannot be built still flushes and counts its pager's losses before it fails."""
    calls: list[bool] = []

    class _A:
        def flush_and_check(self, *, exiting: bool = False) -> None:
            calls.append(exiting)

    def broken(_state: Any, _s: Any) -> Any:
        raise RuntimeError("no report")

    monkeypatch.setattr(health, "aggregate", broken)
    with pytest.raises(RuntimeError):
        jobs.run_digest(world.state, _A(), None)  # type: ignore[arg-type]
    assert calls == [True]


def test_a_job_without_a_pager_has_nothing_to_check(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    quiet_digest(monkeypatch)
    assert jobs.exit_check(world.state, None, "digest") is False
    assert jobs.run_digest(world.state, None, None) == 0


# ---- the pin -----------------------------------------------------------------------------------------------------


SHA = re.compile(r"quantdesk-core@([0-9a-f]{7,40})")
TEXT = {".md", ".py", ".txt", ".toml", ".yml", ".yaml", ".json", ""}


def test_the_core_pin_is_the_same_everywhere() -> None:
    """`CORE_SHA` is what CI and the image install; `contracts/VENDORED_FROM` and every doc that names a core commit
    must name the same one, and that core must take a role."""
    pin = (ROOT / "CORE_SHA").read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"[0-9a-f]{40}", pin)
    named: dict[str, set[str]] = {}
    for path in sorted(ROOT.rglob("*")):
        rel = path.relative_to(ROOT)
        if not path.is_file() or rel.parts[0] in {".git", ".core", ".venv", "node_modules"} or path.suffix not in TEXT:
            continue
        if path == Path(__file__).resolve():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for sha in SHA.findall(text):
            named.setdefault(sha, set()).add(str(rel))
    assert "contracts/VENDORED_FROM" in named.get(pin, set())
    assert set(named) == {pin}, {s: sorted(p) for s, p in named.items() if s != pin}
    assert "owner" in inspect.signature(Alerts.from_secrets).parameters
