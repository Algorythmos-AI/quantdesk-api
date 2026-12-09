"""The 07:00 health digest is one notice, not three (P1 owner decision: one "execution down" page a day until P5)."""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime
from typing import Any

import pytest

from quantdesk_api import health, jobs


class _Alerts:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, int]] = []

    def notify(self, title: str, body: str, priority: int) -> None:
        self.sent.append((title, body, priority))


class _HC:
    def __init__(self) -> None:
        self.pings: list[tuple[str, str, str]] = []

    def ping(self, slug: str, kind: str, body: str = "") -> None:
        self.pings.append((slug, kind, body))


class _State:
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
    assert [p for _t, _b, p in alerts.sent] == [priority]
    assert hc.pings == [(jobs.SLUG_DIGEST, "", alerts.sent[0][1])], "a /fail ping would page a third time"
    if status != "ok":
        assert "execution" in alerts.sent[0][1]


def test_the_digest_names_each_service_and_its_code_and_survives_the_page_scrubber(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """12-09: the page read "2 not ok (execution, market-(sym))". The scrubber takes a short lower-case word before
    ")" for a ticker, so "data)" became "(sym))"; and the page did not say why each service was not ok."""
    from quantdesk_core.sanitise import scrub

    report = {
        "status": "down",
        "services": [
            {"service": "execution", "status": "down", "code": "NEVER_REPORTED"},
            {"service": "market-data", "status": "degraded", "code": "TAPE_ROWS_DROPPED"},
            {"service": "gap-hunter", "status": "degraded", "code": None},
        ],
        "api": {"checks": [{"name": "database", "status": "ok"}]},
    }
    monkeypatch.setattr(health, "aggregate", lambda _state, _s: report)
    alerts = _Alerts()
    jobs.run_digest(_State(), alerts, None)  # type: ignore[arg-type]
    body = alerts.sent[0][1]
    assert "execution NEVER_REPORTED, market-data TAPE_ROWS_DROPPED, gap-hunter degraded" in body
    assert scrub(body) == body, "the page must read the same after core's scrubber"
