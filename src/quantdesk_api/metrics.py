"""In-process counters for `GET /metrics`: requests and latency per route, kept in memory since the process started.

Nothing here leaves the host by itself and no library is involved: the console reads the JSON and draws it. Labels are
bounded on purpose: the route is the route's template (`/snapshot/{engine}`, never the path that was asked for; anything
that matched no route is `unmatched`), the method one of a fixed set, the status the number. No query string, header,
key id or body is ever a label.

Latency is a histogram of whole-request time in milliseconds: `counts[i]` is the number of requests that took at most
`BUCKETS_MS[i]` and more than the bucket before; the last entry counts those over the top bucket. `/sse` is counted as
a request but not timed (a stream's duration is how long the client stayed).
"""

from __future__ import annotations

import datetime as dt
import threading
from bisect import bisect_left
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from quantdesk_api.models import HealthBeat, SnapshotEngine
from quantdesk_api.state import AppState
from quantdesk_api.timeutil import iso_utc

SCHEMA: Final = "quantdesk-api/metrics@1"
BUCKETS_MS: Final = (5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000)
METHODS: Final = frozenset({"GET", "POST", "HEAD", "OPTIONS", "PUT", "PATCH", "DELETE"})
UNMATCHED: Final = "unmatched"
UNTIMED: Final = frozenset({"/sse"})


class Metrics:
    """One per app. `observe` is called once per finished request; `requests` and `latency` read a consistent copy."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: dict[tuple[str, str, int], int] = {}
        self._latency: dict[tuple[str, str], list[float]] = {}  # per bucket counts, then the sum of ms

    def observe(self, method: str, route: str | None, status: int, ms: float) -> None:
        method = method if method in METHODS else "OTHER"
        route = route or UNMATCHED
        with self._lock:
            key = (method, route, status)
            self._requests[key] = self._requests.get(key, 0) + 1
            if route not in UNTIMED:
                row = self._latency.setdefault((method, route), [0.0] * (len(BUCKETS_MS) + 2))
                row[bisect_left(BUCKETS_MS, ms)] += 1
                row[-1] += ms

    def requests(self) -> list[dict[str, Any]]:
        with self._lock:
            items = sorted(self._requests.items())
        return [{"method": m, "route": r, "status": s, "count": n} for (m, r, s), n in items]

    def latency(self) -> list[dict[str, Any]]:
        with self._lock:
            items = sorted((k, list(v)) for k, v in self._latency.items())
        return [
            {
                "method": m,
                "route": r,
                "count": int(sum(row[:-1])),
                "sum_ms": round(row[-1], 1),
                "counts": [int(c) for c in row[:-1]],
            }
            for (m, r), row in items
        ]


def _pool(state: AppState) -> dict[str, int | None]:
    """The connection pool's use, when the engine has a sized pool (the api's always does)."""
    pool: Any = getattr(state.session_factory.kw.get("bind"), "pool", None)

    def read(name: str) -> int | None:
        fn = getattr(pool, name, None)
        try:
            return int(fn()) if callable(fn) else None
        except Exception:  # noqa: BLE001 - a pool without this figure
            return None

    return {
        "size": read("size"),
        "checked_out": read("checkedout"),
        "checked_in": read("checkedin"),
        "overflow": read("overflow"),
    }


def document(
    state: AppState, s: Session, metrics: Metrics, started: dt.datetime, sse: dict[str, Any]
) -> dict[str, Any]:
    """The whole `/metrics` answer. Ages are measured on this api's clock from when it received the document."""
    now = state.now()
    beats = [
        {
            "service": b.service,
            "age_s": round((now - b.received_at).total_seconds(), 3),
            "received_at": iso_utc(b.received_at),
            "clock_skew_s": round((b.received_at - b.ts).total_seconds(), 3),
        }
        for b in s.execute(select(HealthBeat).order_by(HealthBeat.service)).scalars()
    ]
    snaps = [
        {
            "engine": r.engine,
            "account_ref": r.account_ref,
            "age_s": round((now - r.received_at).total_seconds(), 3),
            "received_at": iso_utc(r.received_at),
        }
        for r in s.execute(select(SnapshotEngine).order_by(SnapshotEngine.engine, SnapshotEngine.account_ref)).scalars()
    ]
    return {
        "schema": SCHEMA,
        "now": iso_utc(now),
        "started_at": iso_utc(started),
        "uptime_s": round((now - started).total_seconds(), 3),
        "requests": metrics.requests(),
        "latency_ms": {"buckets": list(BUCKETS_MS), "routes": metrics.latency()},
        "sse": sse,
        "db_pool": _pool(state),
        "heartbeats": beats,
        "snapshots": snaps,
    }
