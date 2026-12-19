"""The 07:00 health digest is one notice, not three (P1 owner decision: one "execution down" page a day until P5)."""

from __future__ import annotations

import contextlib
import tempfile
import types
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from quantdesk_api import health, jobs


class _Alerts:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, int]] = []
        self.exits: list[bool] = []

    def notify(self, title: str, body: str, priority: int) -> None:
        self.sent.append((title, body, priority))

    def flush_and_check(self, *, exiting: bool = False) -> None:  # the job's exit check (core 0.3.1)
        self.exits.append(exiting)


class _HC:
    def __init__(self) -> None:
        self.pings: list[tuple[str, str, str]] = []

    def ping(self, slug: str, kind: str, body: str = "") -> None:
        self.pings.append((slug, kind, body))


class _State:
    runtime = types.SimpleNamespace(data_dir=Path(tempfile.mkdtemp(prefix="qd-digest-")))  # the pager lock's folder

    @contextlib.contextmanager
    def session_factory(self) -> Any:
        yield object()

    def now(self) -> datetime:
        return datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def _report(status: str, services: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "status": status,
        "services": [{"service": n, "status": s} for n, s in services],
        "api": {"checks": [{"name": "database", "status": "ok"}]},
    }


@pytest.mark.parametrize(
    ("status", "services", "priority"),
    [
        ("ok", [("market-data", "ok"), ("execution", "ok")], 2),
        ("degraded", [("market-data", "ok"), ("execution", "down")], 4),
    ],
)
def test_the_digest_exits_zero_and_pings_success_so_a_degraded_desk_pages_once(
    monkeypatch: pytest.MonkeyPatch, status: str, services: list[tuple[str, str]], priority: int
) -> None:
    monkeypatch.setattr(health, "aggregate", lambda _state, _s: _report(status, services))
    alerts, hc = _Alerts(), _HC()
    rc = jobs.run_digest(_State(), alerts, hc)  # type: ignore[arg-type]
    assert rc == 0, "a non-zero exit makes qd-alert@ page a second time"
    assert alerts.exits == [True], "the digest ends with core's exit check"
    assert [p for _t, _b, p in alerts.sent] == [priority]
    assert hc.pings == [(jobs.SLUG_DIGEST, "", alerts.sent[0][1])], "a /fail ping would page a third time"
    if status != "ok":
        assert "execution" in alerts.sent[0][1]


def test_the_digest_exits_1_when_core_reports_an_earlier_priority_5_page_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    """Core's `notify` raises PageLostError after sending the digest when an earlier priority-5 page went out on no
    channel in time (another role's page: 120 s after it was raised, core 0.3.1). The job must not crash with a traceback nor exit 0: it exits 1 so `OnFailure` pages."""
    from quantdesk_core.alerts import PageLostError

    class _Lost(_Alerts):
        def notify(self, title: str, body: str, priority: int) -> None:
            super().notify(title, body, priority)
            raise PageLostError()

    monkeypatch.setattr(health, "aggregate", lambda _state, _s: _report("ok", [("execution", "ok")]))
    alerts, hc = _Lost(), _HC()
    assert jobs.run_digest(_State(), alerts, hc) == 1  # type: ignore[arg-type]
    assert len(alerts.sent) == 1 and hc.pings == [(jobs.SLUG_DIGEST, "", alerts.sent[0][1])]


def test_the_digest_exits_1_when_its_exit_check_finds_a_lost_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same rule for a loss the exit check finds after the digest's own page went out."""
    from quantdesk_core.alerts import PageLostError

    class _LostAtExit(_Alerts):
        def flush_and_check(self, *, exiting: bool = False) -> None:
            super().flush_and_check(exiting=exiting)
            raise PageLostError()

    monkeypatch.setattr(health, "aggregate", lambda _state, _s: _report("ok", [("execution", "ok")]))
    alerts, hc = _LostAtExit(), _HC()
    assert jobs.run_digest(_State(), alerts, hc) == 1  # type: ignore[arg-type]
    assert len(alerts.sent) == 1 and alerts.exits == [True]


SERVICES = ["execution", "market-data", "gap-hunter", "options-clone", "research", "console", "engine-a", "engine-b"]


@pytest.mark.parametrize("code", [None, "NEVER_REPORTED", "STALE", "CONTRACT_MISMATCH", "TAPE_ROWS_DROPPED", "AB"])
def test_the_digest_names_each_service_and_its_code_and_survives_the_page_scrubber(
    monkeypatch: pytest.MonkeyPatch, code: str | None
) -> None:
    """12-09: the page read "2 not ok (execution, market-(sym))". The scrubber takes a short lower-case word before
    ")" and a short upper-case word ("STALE") for a ticker; and the page did not say why each service was not ok."""
    from quantdesk_core.sanitise import scrub

    report = {
        "status": "down",
        "services": [{"service": n, "status": "degraded", "code": code} for n in SERVICES],
        "api": {"checks": [{"name": "database", "status": "down"}, {"name": "audit_chain", "status": "down"}]},
    }
    monkeypatch.setattr(health, "aggregate", lambda _state, _s: report)
    alerts = _Alerts()
    jobs.run_digest(_State(), alerts, None)  # type: ignore[arg-type]
    body = alerts.sent[0][1]
    want = code.lower() if code else "degraded"
    assert f": execution {want}, market-data {want}, gap-hunter {want}" in body
    assert "api checks failing: database, audit_chain" in body
    assert scrub(body) == body, "the page must read the same after core's scrubber"
