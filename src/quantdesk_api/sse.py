"""`GET /sse`: server-sent events of snapshots and order events.

The stream polls the database for rows past a cursor, so it works with any number of api processes and needs no
in-process fan-out. The cursor is `o<last order event id>;s<last snapshot id>`, sent as each event's `id`, and a client
that reconnects with `Last-Event-ID` resumes after it (events are not replayed from before the cursor's position). A new
connection starts at the current end. Order events are sent without their `raw` text. A comment line every
`heartbeat_s` keeps idle connections open and lets proxies see the stream is alive.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Final

from anyio import to_thread
from sqlalchemy import func, select

from quantdesk_api.models import OrderEvent, Snapshot
from quantdesk_api.state import AppState

CURSOR_RE: Final = re.compile(r"o(\d{1,18});s(\d{1,18})")
PER_POLL: Final = 100


@dataclass(frozen=True)
class Cursor:
    orders: int
    snapshots: int

    def text(self) -> str:
        return f"o{self.orders};s{self.snapshots}"


def parse_cursor(value: str | None) -> Cursor | None:
    m = CURSOR_RE.fullmatch(value or "")
    return Cursor(int(m.group(1)), int(m.group(2))) if m else None


def _head(state: AppState) -> Cursor:
    with state.session_factory() as s:
        o = s.execute(select(func.coalesce(func.max(OrderEvent.id), 0))).scalar_one()
        sn = s.execute(select(func.coalesce(func.max(Snapshot.id), 0))).scalar_one()
    return Cursor(int(o), int(sn))


def _since(state: AppState, cur: Cursor) -> tuple[list[tuple[str, int, dict[str, Any]]], Cursor]:
    out: list[tuple[str, int, dict[str, Any]]] = []
    o, sn = cur.orders, cur.snapshots
    with state.session_factory() as s:
        for ev in s.execute(
            select(OrderEvent).where(OrderEvent.id > o).order_by(OrderEvent.id).limit(PER_POLL)
        ).scalars():
            out.append(("order", ev.id, {**ev.doc, "raw": None}))
            o = ev.id
        for snap in s.execute(select(Snapshot).where(Snapshot.id > sn).order_by(Snapshot.id).limit(PER_POLL)).scalars():
            out.append(("snapshot", snap.id, snap.doc))
            sn = snap.id
    return out, Cursor(o, sn)


def frame(event: str, cursor: Cursor, data: dict[str, Any]) -> str:
    return f"id: {cursor.text()}\nevent: {event}\ndata: {json.dumps(data, sort_keys=True, separators=(',', ':'))}\n\n"


async def event_stream(
    state: AppState,
    start: Cursor | None,
    stopped: Callable[[], Awaitable[bool]],
    *,
    poll_s: float = 1.0,
    heartbeat_s: float = 15.0,
) -> AsyncIterator[str]:
    cur: Cursor = start if start is not None else await to_thread.run_sync(_head, state)
    yield f": quantdesk-api sse, resume with Last-Event-ID {cur.text()}\n\n"
    idle = 0.0
    while not await stopped():
        rows, nxt = await to_thread.run_sync(_since, state, cur)
        if rows:
            o, sn = cur.orders, cur.snapshots
            for kind, row_id, data in rows:
                o, sn = (row_id, sn) if kind == "order" else (o, row_id)
                yield frame(kind, Cursor(o, sn), data)
            cur, idle = nxt, 0.0
        else:
            idle += poll_s
            if idle >= heartbeat_s:
                idle = 0.0
                yield ": keep-alive\n\n"
        await asyncio.sleep(poll_s)
