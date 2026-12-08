"""`GET /sse`: server-sent events of snapshots and order events.

One poller per process (`Hub`) reads the database for rows past its cursor every `poll_s` and hands each batch to every
connected client, so the number of clients does not change the number of queries. It runs only while someone is
connected. The database stays the source: nothing is kept in memory beyond each client's small queue, and any number of
api processes each run their own poller.

On the wire nothing differs from one poll per client. The cursor is `o<last order event id>;s<last snapshot id>`, sent
as each event's `id`; every client keeps its own, so a client that reconnects with `Last-Event-ID` resumes after it by
reading the database itself up to the present and then joins the shared batches (rows at or before its cursor are
dropped, so nothing is sent twice). A new connection starts at the current end. Order events are sent without their
`raw` text. A comment line after `heartbeat_s` without an event keeps idle connections open.

A client that reads too slowly for its queue is not disconnected: it falls back to reading the database from its own
cursor, then rejoins. A poll that fails ends every stream (clients reconnect and resume), never leaves them on
keep-alives with no data behind them. A stream also ends when its caller's authorization no longer holds
(`authorized`, asked every `recheck_s`).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Final

from anyio import to_thread
from sqlalchemy import func, select

from quantdesk_api.logs import log_event
from quantdesk_api.models import OrderEvent, Snapshot
from quantdesk_api.state import AppState

CURSOR_RE: Final = re.compile(r"o(\d{1,18});s(\d{1,18})")
PER_POLL: Final = 100
QUEUE_BATCHES: Final = 64  # batches a client may have waiting before it reads the database itself instead

Row = tuple[str, int, dict[str, Any]]  # (kind, row id, document)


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


def _since(state: AppState, cur: Cursor) -> tuple[list[Row], Cursor]:
    out: list[Row] = []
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


class _Subscriber:
    """One client's place in the fan-out: a bounded queue of batches, and what the hub needs to tell it."""

    def __init__(self, size: int) -> None:
        self.queue: asyncio.Queue[list[Row]] = asyncio.Queue(maxsize=size)
        self.lagged = False  # a batch did not fit: the queue no longer holds everything
        self.closed = False  # the poller failed: end the stream
        self.wake = asyncio.Event()

    def offer(self, rows: list[Row]) -> None:
        try:
            self.queue.put_nowait(rows)
        except asyncio.QueueFull:
            self.lagged = True
        self.wake.set()

    def close(self) -> None:
        self.closed = True
        self.wake.set()

    def drain(self) -> None:
        while not self.queue.empty():
            self.queue.get_nowait()


class Hub:
    """The process's one poller and its subscribers. Built once per app; everything here runs on the event loop."""

    def __init__(self, state: AppState, *, poll_s: float = 1.0, queue_batches: int = QUEUE_BATCHES) -> None:
        self.state = state
        self.poll_s = poll_s
        self.queue_batches = queue_batches
        self.polls = 0  # database polls made, ever (one per `poll_s` while anyone is connected)
        self._subs: set[_Subscriber] = set()
        self._task: asyncio.Task[None] | None = None
        self._ready = asyncio.Event()

    @property
    def subscribers(self) -> int:
        return len(self._subs)

    @property
    def polling(self) -> bool:
        return self._task is not None and not self._task.done()

    async def _run(self, ready: asyncio.Event) -> None:
        try:
            cur = await to_thread.run_sync(_head, self.state)
            ready.set()  # from here on, every row past `cur` reaches whoever is subscribed when it is read
            while True:
                rows, cur = await to_thread.run_sync(_since, self.state, cur)
                self.polls += 1
                if rows:
                    for sub in list(self._subs):
                        sub.offer(rows)
                await asyncio.sleep(self.poll_s)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - any failure ends the streams; clients reconnect and resume
            log_event("sse", outcome="poll_failed", error=type(e).__name__, level=logging.ERROR)
            for sub in list(self._subs):
                sub.close()
        finally:
            ready.set()

    async def _subscribe(self) -> _Subscriber:
        sub = _Subscriber(self.queue_batches)
        self._subs.add(sub)
        loop = asyncio.get_running_loop()
        if self._task is None or self._task.done() or self._task.get_loop() is not loop:
            self._ready = asyncio.Event()
            # A context of its own: the poller outlives the request that happened to start it.
            self._task = loop.create_task(self._run(self._ready), context=contextvars.Context())
        try:
            await self._ready.wait()  # the poller's start position is fixed before this client fixes its own
        except BaseException:
            self._unsubscribe(sub)
            raise
        return sub

    def _unsubscribe(self, sub: _Subscriber) -> None:
        self._subs.discard(sub)
        if not self._subs and self._task is not None:
            self._task.cancel()  # nobody is listening: no polling
            self._task = None

    async def stream(
        self,
        start: Cursor | None,
        stopped: Callable[[], Awaitable[bool]],
        authorized: Callable[[], bool] | None = None,
        *,
        heartbeat_s: float = 15.0,
        recheck_s: float = 30.0,
    ) -> AsyncIterator[str]:
        sub = await self._subscribe()
        try:
            cur: Cursor = start if start is not None else await to_thread.run_sync(_head, self.state)
            yield f": quantdesk-api sse, resume with Last-Event-ID {cur.text()}\n\n"
            loop = asyncio.get_running_loop()
            sent = checked = loop.time()
            behind = start is not None  # a resumed client may be anywhere behind the poller
            while not await stopped():
                if authorized is not None and loop.time() - checked >= recheck_s:
                    checked = loop.time()
                    if not await to_thread.run_sync(authorized):
                        log_event("sse", outcome="authorization_ended")
                        return
                if sub.closed:
                    return
                rows: list[Row] = []
                if behind or sub.lagged:
                    # Its own read of the database from its own cursor. Cleared first, so whatever the poller hands
                    # over from now on is either in this read (and dropped below as a repeat) or still in the queue.
                    behind = sub.lagged = False
                    sub.drain()
                    rows, _ = await to_thread.run_sync(_since, self.state, cur)
                    behind = bool(rows)  # read again until the database has nothing more
                else:
                    sub.wake.clear()
                    if sub.queue.empty() and not sub.closed and not sub.lagged:
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(sub.wake.wait(), timeout=self.poll_s)
                    if not sub.queue.empty():
                        rows = sub.queue.get_nowait()
                o, sn = cur.orders, cur.snapshots
                wrote = False
                for kind, row_id, data in rows:
                    if row_id <= (o if kind == "order" else sn):
                        continue  # already sent to this client
                    o, sn = (row_id, sn) if kind == "order" else (o, row_id)
                    yield frame(kind, Cursor(o, sn), data)
                    wrote = True
                cur = Cursor(o, sn)
                if wrote:
                    sent = loop.time()
                elif not rows and loop.time() - sent >= heartbeat_s:
                    sent = loop.time()
                    yield ": keep-alive\n\n"
        finally:
            self._unsubscribe(sub)
