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
cursor, then rejoins. A client that is behind reads at most `PER_POLL` rows of each kind per `poll_s`, as one poll per
client did, so a resume from far back cannot read the tables at full speed.

A keep-alive means "the poller is reading and there is nothing new", never less. A poll that fails ends every stream;
so does a poll that has not completed for `stale_s` (a read that hangs), and on Postgres each read is bounded by a
statement timeout so that a hung read becomes a failed one. Clients reconnect and resume. A stream also ends when its
caller's authorization no longer holds (`authorized`, asked every `recheck_s`), and when the app shuts down (`close`).

A stream that ends because it cannot be served (a failed or stale poll, a poller that is busy or does not start, the
hub closed) sends `UNAVAILABLE` last. At a real shutdown uvicorn cancels open streams before the lifespan closes the
hub, so those end without it. The frame is `retry: 10000` and `event: unavailable`, so a client waits 10 s before it
reconnects instead of reconnecting at once into the same failure. `retry` stays in force for that connection's later
reconnects too. An event without `id:` does not change the client's Last-Event-ID, so the resume cursor holds.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import re
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Final

from anyio import to_thread
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from quantdesk_api.logs import log_event
from quantdesk_api.models import OrderEvent, Snapshot
from quantdesk_api.state import AppState

CURSOR_RE: Final = re.compile(r"o(\d{1,18});s(\d{1,18})")
PER_POLL: Final = 100
QUEUE_BATCHES: Final = 64  # batches a client may have waiting before it reads the database itself instead
STALE_S: Final = 10.0  # no completed poll for this long: the streams end instead of sending keep-alives
READ_TIMEOUT_MS = 5000  # Postgres statement timeout of every read made here (under STALE_S, so it is what ends a hang)
# Sent last on a stream that ends because it cannot be served (module docstring). The same bytes as the console's own
# outage reply (quantdesk-console src/app/api/stream/route.ts). The console relays only the event types it knows
# (src/lib/stream-relay.ts), so it sends its own copy of this frame when it reads it; the api's text is never relayed.
UNAVAILABLE: Final = "retry: 10000\nevent: unavailable\ndata: {}\n\n"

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


def _bound(s: Session) -> None:
    """Limit how long this session's statements may run (its transaction only). Postgres; elsewhere nothing to set."""
    if s.get_bind().dialect.name == "postgresql":
        s.execute(text(f"SET LOCAL statement_timeout = {int(READ_TIMEOUT_MS)}"))


def _head(state: AppState) -> Cursor:
    with state.session_factory() as s:
        _bound(s)
        o = s.execute(select(func.coalesce(func.max(OrderEvent.id), 0))).scalar_one()
        sn = s.execute(select(func.coalesce(func.max(Snapshot.id), 0))).scalar_one()
    return Cursor(int(o), int(sn))


def _since(state: AppState, cur: Cursor) -> tuple[list[Row], Cursor]:
    out: list[Row] = []
    o, sn = cur.orders, cur.snapshots
    with state.session_factory() as s:
        _bound(s)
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
        self.closed = False  # the poller failed or the app is shutting down: end the stream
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

    def __init__(
        self, state: AppState, *, poll_s: float = 1.0, queue_batches: int = QUEUE_BATCHES, stale_s: float = STALE_S
    ) -> None:
        self.state = state
        self.poll_s = poll_s
        self.queue_batches = queue_batches
        self.stale_s = stale_s
        self.polls = 0  # database polls made, ever (one per `poll_s` while anyone is connected)
        self._subs: set[_Subscriber] = set()
        self._task: asyncio.Task[None] | None = None
        self._reading = 0  # poller reads now running in a worker thread (a cancelled poller's read runs on)
        self._lock = threading.Lock()
        self._ready = asyncio.Event()
        self._polled_at = 0.0  # loop time of the last completed poll

    @property
    def subscribers(self) -> int:
        return len(self._subs)

    @property
    def polling(self) -> bool:
        return self._task is not None and not self._task.done()

    def _read(self, fn: Callable[..., Any], *args: Any) -> Any:
        """In a worker thread: one read for the poller, counted while it runs."""
        with self._lock:
            self._reading += 1
        try:
            return fn(self.state, *args)
        finally:
            with self._lock:
                self._reading -= 1

    async def _run(self, ready: asyncio.Event) -> None:
        try:
            loop = asyncio.get_running_loop()
            cur = await to_thread.run_sync(self._read, _head)
            self._polled_at = loop.time()
            ready.set()  # from here on, every row past `cur` reaches whoever is subscribed when it is read
            while True:
                rows, cur = await to_thread.run_sync(self._read, _since, cur)
                self._polled_at = loop.time()
                self.polls += 1
                if rows:
                    for sub in list(self._subs):
                        sub.offer(rows)
                await asyncio.sleep(self.poll_s)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - any failure ends the streams; clients reconnect and resume
            self._close_all()  # before the log line: a line that cannot be written must not keep them open
            log_event("sse", outcome="poll_failed", error=type(e).__name__, level=logging.ERROR)
        finally:
            ready.set()
            if self._task is asyncio.current_task():
                self._close_all()  # however this poller ends, nobody stays subscribed to it

    def _close_all(self) -> None:
        for sub in list(self._subs):
            sub.close()

    async def close(self) -> None:
        """App shutdown: stop the poller and end every open stream (each returns cleanly at its next step)."""
        task, self._task = self._task, None
        self._close_all()
        if task is not None and task.get_loop() is asyncio.get_running_loop() and not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=1.0)

    async def _subscribe(self) -> _Subscriber | None:
        loop = asyncio.get_running_loop()
        waited = loop.time()
        while self._reading and not self._alive(loop):
            # A poller that was stopped is still inside a read (its thread cannot be interrupted). Never start a second
            # one beside it: a read that hangs would otherwise take one more worker thread per reconnect.
            if loop.time() - waited > self.stale_s:
                return None
            await asyncio.sleep(min(self.poll_s, 0.05))
        sub = _Subscriber(self.queue_batches)
        self._subs.add(sub)
        if not self._alive(loop):
            self._ready = asyncio.Event()
            self._polled_at = loop.time()
            # A context of its own: the poller outlives the request that happened to start it.
            self._task = loop.create_task(self._run(self._ready), context=contextvars.Context())
        try:
            # The poller's start position is fixed before this client fixes its own. Its first read is bounded like
            # any other poll, by `stale_s`; with the wait for a busy poller above, a client waits at most twice that.
            await asyncio.wait_for(self._ready.wait(), timeout=self.stale_s)
        except TimeoutError:
            self._unsubscribe(sub)
            return None
        except BaseException:
            self._unsubscribe(sub)
            raise
        return sub

    def _alive(self, loop: asyncio.AbstractEventLoop) -> bool:
        return self._task is not None and not self._task.done() and self._task.get_loop() is loop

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
        if sub is None:
            log_event("sse", outcome="poller_busy", level=logging.ERROR)
            yield UNAVAILABLE
            return
        try:
            cur: Cursor = start if start is not None else await to_thread.run_sync(_head, self.state)
            yield f": quantdesk-api sse, resume with Last-Event-ID {cur.text()}\n\n"
            loop = asyncio.get_running_loop()
            sent = checked = loop.time()
            behind = start is not None  # a resumed client may be anywhere behind the poller
            full = False  # its last read of its own came back full
            while not await stopped():
                if authorized is not None and loop.time() - checked >= recheck_s:
                    checked = loop.time()
                    if not await to_thread.run_sync(authorized):
                        log_event("sse", outcome="authorization_ended")
                        return
                if sub.closed:
                    yield UNAVAILABLE  # the poll failed (or the app is stopping): reconnect later, not at once
                    return
                if loop.time() - self._polled_at > self.stale_s:
                    log_event("sse", outcome="poll_stale", level=logging.ERROR)
                    yield UNAVAILABLE  # a keep-alive now would say "nothing new" with nothing behind it
                    return
                rows: list[Row] = []
                if behind or sub.lagged:
                    if full:
                        await asyncio.sleep(self.poll_s)  # a client that is behind reads at the poller's pace
                    # Its own read of the database from its own cursor. Cleared first, so whatever the poller hands
                    # over from now on is either in this read (and dropped below as a repeat) or still in the queue.
                    behind = sub.lagged = False
                    sub.drain()
                    rows, _ = await to_thread.run_sync(_since, self.state, cur)
                    behind = bool(rows)  # read again until the database has nothing more
                    orders = sum(kind == "order" for kind, _, _ in rows)
                    full = max(orders, len(rows) - orders) >= PER_POLL  # more may be waiting: pace the next read
                else:
                    full = False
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
