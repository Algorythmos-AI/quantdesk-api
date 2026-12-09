"""The shared SSE poller: one database poll for any number of clients, the same bytes on the wire, per-client cursors,
a slow client that catches up, a failed poll that ends the streams, and authorization asked again while a stream is
open."""

from __future__ import annotations

import asyncio
import functools
import json
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, MutableMapping
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.requests import Request

from quantdesk_api import cfaccess, filecache, security, sse
from quantdesk_api.logs import log_event
from tests.conftest import World, order_event, snapshot

INTENT = "qd-gap_hunter-20261201-0123456789abcdef"

# Captured from the per-client poller this replaced, for the same documents: the wire format, byte for byte.
GOLDEN_ORDER = (
    'id: o2;s0\nevent: order\ndata: {"account_ref":"live-main","avg_price":null,"broker_order_id":null,'
    '"broker_status":null,"client_order_id":"qd-gap_hunter-20261201-0123456789abcdef-e0","engine":"gap_hunter",'
    '"event":"sent","intent_id":"qd-gap_hunter-20261201-0123456789abcdef","qty_filled":null,"raw":null,'
    '"reason_code":null,"schema":"quantdesk/order_event@1","seq":2,"ts":"2026-12-01T15:00:00Z"}\n\n'
)
GOLDEN_SNAPSHOT = (
    'id: o2;s1\nevent: snapshot\ndata: {"account_ref":"live-main","arm_expires_at":"2026-12-01T21:00:00Z",'
    '"armed":true,"as_of":"2026-12-01T15:00:00Z","engines":[{"armed":true,"budget_usd":50,"engine":"gap_hunter",'
    '"health":{"codes":[],"status":"ok"},"kill_state":0,"latches":[],"left_usd":40,"positions":[{"asset_class":"stock",'
    '"avg_price":10.5,"occ":null,"protected_at_broker":true,"qty":1,"stop_order_ids":["b-1"],"symbol":"AAA"}],'
    '"slo":{"heartbeat_age_s":1,"journal_lag_ms":3,"order_ack_p95_ms":120,"quote_age_ms":200},"used_usd":10,'
    '"working_orders":[]}],"kill_state":0,"schema":"quantdesk/snapshot@1"}\n\n'
)
HELLO = ": quantdesk-api sse, resume with Last-Event-ID {}\n\n"
KEEP_ALIVE = ": keep-alive\n\n"


def events(frames: list[str]) -> list[str]:
    return [f for f in frames if f.startswith("id:")]


def ids(frames: list[str]) -> list[str]:
    return [f.split("\n")[0][4:] for f in events(frames)]


async def polls(hub: sse.Hub, n: int = 2) -> None:
    """Wait until the poller has read the database `n` more times (or has stopped)."""
    seen = hub.polls
    while hub.polling and hub.polls < seen + n:
        await asyncio.sleep(0.001)


def until(hub: sse.Hub, done: Callable[[], bool], limit_s: float = 5.0) -> Callable[[], Awaitable[bool]]:
    """A `stopped` that ends the stream once `done()` holds (after two more polls), or at `limit_s`."""
    started: list[float] = []

    async def stopped() -> bool:
        now = asyncio.get_running_loop().time()
        started.append(now)
        if done() or now - started[0] > limit_s:
            return True
        await asyncio.sleep(0.001)
        return False

    return stopped


async def collect(stream: AsyncIterator[str], into: list[str]) -> None:
    async for f in stream:
        into.append(f)


def test_the_wire_format_is_byte_for_byte_what_one_poll_per_client_sent(world: World) -> None:
    world.post("/ingest/order_events", order_event(1))

    async def go() -> list[str]:
        hub = sse.Hub(world.state, poll_s=0.005)
        out: list[str] = []
        task = asyncio.create_task(collect(hub.stream(None, until(hub, lambda: len(events(out)) == 2)), out))
        while not out:
            await asyncio.sleep(0.001)
        world.post("/ingest/order_events", order_event(2))
        world.post("/ingest/snapshot", snapshot())
        await task
        return out

    frames = asyncio.run(go())
    assert frames == [HELLO.format("o1;s0"), GOLDEN_ORDER, GOLDEN_SNAPSHOT]


def test_keep_alive_comes_only_after_the_idle_interval_and_is_the_same_comment(world: World) -> None:
    async def go(heartbeat_s: float) -> list[str]:
        hub = sse.Hub(world.state, poll_s=0.005)
        out: list[str] = []
        loop = asyncio.get_running_loop()
        end = loop.time() + 0.25
        await collect(hub.stream(None, until(hub, lambda: loop.time() > end), heartbeat_s=heartbeat_s), out)
        return out

    assert asyncio.run(go(15.0)) == [HELLO.format("o0;s0")]  # nothing but the greeting inside the interval
    quick = asyncio.run(go(0.05))
    assert quick[0] == HELLO.format("o0;s0") and 2 <= len(quick[1:]) <= 6 and set(quick[1:]) == {KEEP_ALIVE}


def test_many_clients_share_one_poller_and_each_keeps_its_own_cursor(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.post("/ingest/order_events", [order_event(1), order_event(2)])
    reads: list[sse.Cursor] = []
    real = sse._since

    def counted(state: Any, cur: sse.Cursor) -> Any:
        reads.append(cur)
        return real(state, cur)

    monkeypatch.setattr(sse, "_since", counted)

    async def go() -> tuple[list[list[str]], int, int, bool]:
        hub = sse.Hub(world.state, poll_s=0.005)
        outs: list[list[str]] = [[] for _ in range(6)]
        want = [2] * 5 + [4]  # five new clients see the two new events; the resumed one also the two it missed
        tasks = []
        for i, out in enumerate(outs):
            start = sse.parse_cursor("o0;s0") if i == 5 else None
            done = functools.partial(lambda o, n: len(events(o)) == n, out, want[i])
            tasks.append(asyncio.create_task(collect(hub.stream(start, until(hub, done)), out)))
        while not all(outs) or hub.subscribers < 6:
            await asyncio.sleep(0.001)
        await polls(hub)
        world.post("/ingest/order_events", order_event(3))
        world.post("/ingest/snapshot", snapshot())
        await asyncio.gather(*tasks)
        return outs, hub.polls, hub.subscribers, hub.polling

    outs, hub_polls, left, polling = asyncio.run(go())
    for out in outs[:5]:
        assert out[0] == HELLO.format("o2;s0") and ids(out) == ["o3;s0", "o3;s1"]
    assert outs[5][0] == HELLO.format("o0;s0") and ids(outs[5]) == ["o1;s0", "o2;s0", "o3;s0", "o3;s1"]  # none twice
    # Every read past the poller's own is the resumed client catching up from its own cursor (a few at most); with one
    # poll per client there would be six reads per interval instead of one.
    assert sse.Cursor(0, 0) in reads and 1 <= len(reads) - hub_polls <= 4
    assert left == 0 and polling is False  # nobody connected: nobody polls


def test_a_client_too_slow_for_its_queue_reads_the_database_itself_and_misses_nothing(world: World) -> None:
    async def go() -> list[str]:
        hub = sse.Hub(world.state, poll_s=0.005, queue_batches=1)
        stream = hub.stream(None, until(hub, lambda: False, limit_s=3.0))
        out = [await anext(stream)]  # connected, then it stops reading
        for seq in range(1, 6):
            world.post("/ingest/order_events", order_event(seq))
            await polls(hub)
        world.post("/ingest/snapshot", snapshot())
        await polls(hub)
        while len(events(out)) < 6:
            out.append(await anext(stream))
        await stream.aclose()  # type: ignore[attr-defined]
        assert hub.subscribers == 0
        return out

    frames = asyncio.run(go())
    assert ids(frames) == ["o1;s0", "o2;s0", "o3;s0", "o4;s0", "o5;s0", "o5;s1"]
    assert [json.loads(f.split("data: ")[1])["seq"] for f in events(frames)[:5]] == [1, 2, 3, 4, 5]


def test_a_failed_poll_ends_every_stream_and_the_next_client_starts_a_new_poller(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = sse._since
    broken = {"on": False}

    def flaky(state: Any, cur: sse.Cursor) -> Any:
        if broken["on"]:
            raise RuntimeError("database gone")
        return real(state, cur)

    monkeypatch.setattr(sse, "_since", flaky)

    async def go() -> tuple[list[list[str]], list[str]]:
        hub = sse.Hub(world.state, poll_s=0.005)
        outs: list[list[str]] = [[], []]
        tasks = [asyncio.create_task(collect(hub.stream(None, until(hub, lambda: False)), o)) for o in outs]
        while not all(outs):
            await asyncio.sleep(0.001)
        broken["on"] = True
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=2.0)  # both end; neither sits on keep-alives
        assert hub.subscribers == 0 and not hub.polling
        broken["on"] = False
        again: list[str] = []
        task = asyncio.create_task(collect(hub.stream(None, until(hub, lambda: len(events(again)) == 1)), again))
        while not again:
            await asyncio.sleep(0.001)
        world.post("/ingest/order_events", order_event(1))
        await task
        return outs, again

    outs, again = asyncio.run(go())
    assert all(o == [HELLO.format("o0;s0"), sse.UNAVAILABLE] for o in outs) and ids(again) == ["o1;s0"]


def test_a_poll_that_hangs_ends_the_streams_instead_of_leaving_them_on_keep_alives(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = sse._since
    hang, release = {"on": False}, threading.Event()

    def stuck(state: Any, cur: sse.Cursor) -> Any:
        if hang["on"]:
            release.wait(10)
        return real(state, cur)

    monkeypatch.setattr(sse, "_since", stuck)

    async def go() -> tuple[list[list[str]], list[str]]:
        hub = sse.Hub(world.state, poll_s=0.005)
        hub.stale_s = 0.1
        outs: list[list[str]] = [[], []]
        try:
            streams = [hub.stream(None, until(hub, lambda: False), heartbeat_s=0.02) for _ in outs]
            tasks = [asyncio.create_task(collect(s, o)) for s, o in zip(streams, outs, strict=True)]
            while not all(outs):
                await asyncio.sleep(0.001)
            hang["on"] = True
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=2.0)  # they end: no keep-alive over a dead poll
            assert hub.subscribers == 0
            # The stuck poller is still inside its read: a new client is not given a second poller beside it.
            late: list[str] = []
            await asyncio.wait_for(collect(hub.stream(None, until(hub, lambda: False)), late), timeout=2.0)
            return outs, late
        finally:
            hang["on"] = False
            release.set()

    outs, late = asyncio.run(go())
    # Each ends with the outage frame: the browser waits 10 s instead of reconnecting into the same hung read.
    assert all(o[0] == HELLO.format("o0;s0") and not events(o) and o[-1] == sse.UNAVAILABLE for o in outs)
    assert late == [sse.UNAVAILABLE]


def test_a_first_read_that_hangs_ends_the_waiting_client_at_the_stale_limit(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The poller's first read fixes where every client starts; a client waits for it no longer than `stale_s`."""
    real = sse._head
    release = threading.Event()

    def stuck(state: Any) -> Any:
        release.wait(10)
        return real(state)

    monkeypatch.setattr(sse, "_head", stuck)

    async def go() -> tuple[list[str], int]:
        hub = sse.Hub(world.state, poll_s=0.005)
        hub.stale_s = 0.1
        got: list[str] = []
        try:
            await asyncio.wait_for(collect(hub.stream(None, until(hub, lambda: False)), got), timeout=2.0)
            return got, hub.subscribers
        finally:
            release.set()

    got, subs = asyncio.run(go())
    assert got == [sse.UNAVAILABLE] and subs == 0


def test_reads_are_bounded_by_a_statement_timeout_on_postgres(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sse, "READ_TIMEOUT_MS", 50)
    with world.state.session_factory() as s:
        sse._bound(s)
        if s.get_bind().dialect.name != "postgresql":
            return  # nothing to set; the call must simply be harmless
        with pytest.raises(DBAPIError):
            s.execute(text("select pg_sleep(2)"))
    assert sse._head(world.state) == sse.Cursor(0, 0)  # the limit was the transaction's, not the connection's


def test_streams_end_on_a_failed_poll_even_when_its_log_line_cannot_be_written(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_log(event: str, **fields: Any) -> None:
        if fields.get("outcome") == "poll_failed":
            raise OSError("stdout is gone")
        log_event(event, **fields)

    def broken(state: Any, cur: sse.Cursor) -> Any:
        raise RuntimeError("database gone")

    async def go() -> list[list[str]]:
        hub = sse.Hub(world.state, poll_s=0.005)
        outs: list[list[str]] = [[], []]
        tasks = [asyncio.create_task(collect(hub.stream(None, until(hub, lambda: False)), o)) for o in outs]
        while not all(outs):
            await asyncio.sleep(0.001)
        monkeypatch.setattr(sse, "log_event", no_log)
        monkeypatch.setattr(sse, "_since", broken)
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=2.0)
        assert hub.subscribers == 0 and not hub.polling
        return outs

    assert all(o == [HELLO.format("o0;s0"), sse.UNAVAILABLE] for o in asyncio.run(go()))


def test_a_client_far_behind_catches_up_at_the_pollers_pace(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sse, "PER_POLL", 5)
    for seq in range(1, 13):
        world.post("/ingest/order_events", order_event(seq))

    async def go() -> tuple[list[str], list[float]]:
        hub = sse.Hub(world.state, poll_s=0.1)
        loop = asyncio.get_running_loop()
        out: list[str] = []
        at: list[float] = []
        async for f in hub.stream(sse.Cursor(0, 0), until(hub, lambda: len(events(out)) == 12)):
            out.append(f)
            if f.startswith("id:"):
                at.append(loop.time())
        return out, at

    out, at = asyncio.run(go())
    assert ids(out) == [f"o{n};s0" for n in range(1, 13)]  # everything, once, in order
    # Five rows a read, one read per `poll_s` while more are waiting: rows 6 and 11 each wait for the next read.
    assert at[5] - at[4] >= 0.08 and at[10] - at[9] >= 0.08
    assert at[4] - at[0] < 0.08 and at[11] - at[10] < 0.08


def test_closing_the_hub_stops_the_poller_and_ends_every_stream(world: World) -> None:
    async def go() -> list[list[str]]:
        hub = sse.Hub(world.state, poll_s=0.005)
        outs: list[list[str]] = [[], []]
        tasks = [asyncio.create_task(collect(hub.stream(None, until(hub, lambda: False)), o)) for o in outs]
        while not all(outs):
            await asyncio.sleep(0.001)
        was_polling = hub.polling
        await hub.close()
        assert was_polling
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=2.0)  # each returns; none is cancelled
        assert hub.subscribers == 0 and not hub.polling
        return outs

    assert all(o == [HELLO.format("o0;s0"), sse.UNAVAILABLE] for o in asyncio.run(go()))


def test_app_shutdown_closes_the_hub(world: World) -> None:
    app: Any = world.client.app
    hub: sse.Hub = app.state.sse_hub

    async def go() -> list[str]:
        out: list[str] = []
        async with app.router.lifespan_context(app):
            task = asyncio.create_task(collect(hub.stream(None, until(hub, lambda: False)), out))
            while not out:
                await asyncio.sleep(0.001)
        await asyncio.wait_for(task, timeout=2.0)
        assert hub.subscribers == 0 and not hub.polling
        return out

    assert asyncio.run(go()) == [HELLO.format("o0;s0"), sse.UNAVAILABLE]


def test_a_stream_ends_when_its_caller_is_no_longer_authorized(world: World) -> None:
    async def go() -> tuple[list[str], int]:
        hub = sse.Hub(world.state, poll_s=0.005)
        asked: list[int] = []

        def authorized() -> bool:
            asked.append(1)
            return len(asked) < 3

        out: list[str] = []
        stream = hub.stream(None, until(hub, lambda: False), authorized, recheck_s=0.02)
        await asyncio.wait_for(collect(stream, out), timeout=2.0)
        assert hub.subscribers == 0
        return out, len(asked)

    out, asked = asyncio.run(go())
    assert out == [HELLO.format("o0;s0")] and asked == 3  # ended by the third answer; no extra frame is sent


# ---- what "still authorized" means ---------------------------------------------------------------------------------


def request_of(headers: dict[str, str], path: str = "/sse") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "query_string": b"",
            "scheme": "http",
            "server": ("testserver", 80),
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        }
    )


def machine_check(w: World, key_id: str = "console") -> Callable[[], bool]:
    request = request_of(w.sign(key_id, b"GET /sse"))
    who = security.read_auth(w.state, request, "sse")
    return security.still_authorized(w.state, request, who, "sse")


def test_a_machine_stream_stays_authorized_past_the_signature_window_but_not_past_its_key_or_scope(
    world: World,
) -> None:
    keys_file, scopes_file = world.runtime.secrets_dir / "qd_ingest_keys", world.runtime.scopes_path
    still = machine_check(world)
    assert still() is True
    world.clock.advance(3600)  # long after the ±300 s window of the signature that opened it
    assert still() is True
    keys = dict(world.keys)
    keys_file.write_text(json.dumps({**keys, "console": "0" * 48}))  # the secret was replaced
    assert still() is False
    keys_file.write_text(json.dumps({k: v for k, v in keys.items() if k != "console"}))  # the key was removed
    assert still() is False
    keys_file.unlink()
    assert still() is False
    keys_file.write_text(json.dumps(keys))
    assert still() is True
    scopes = json.loads(scopes_file.read_text())
    scopes["keys"]["console"]["read"].remove("sse")
    scopes_file.write_text(json.dumps(scopes))
    assert still() is False  # the scope no longer lists the read
    scopes_file.write_text("{")
    assert still() is False  # unreadable scopes: not confirmed is not authorized
    scopes_file.unlink()
    assert still() is False


def test_an_owner_stream_is_authorized_only_while_its_token_is(world: World) -> None:
    request = request_of(world.owner())
    who = security.read_auth(world.state, request, "sse")
    still = security.still_authorized(world.state, request, who, "sse")
    assert isinstance(who, security.Owner) and still() is True
    world.clock.advance(3600 + 31)  # past `exp` and the leeway
    assert still() is False
    world.clock.advance(-3631)
    assert still() is True
    world.state.config.access.jwks_path.unlink()
    assert still() is False  # no JWKS file: not confirmed


def test_the_check_reads_the_keys_and_jwks_files_once_while_they_do_not_change(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys_file = world.runtime.secrets_dir / "qd_ingest_keys"
    # A just-written file is never served from memory: let the cache's clock run on past the settle time (setting the
    # mtime back would not do: the cache also counts the ctime, which that moves to now).
    later = time.time_ns() + 60 * 10**9
    monkeypatch.setattr(filecache, "time", type("Clock", (), {"time_ns": staticmethod(lambda: later)}))
    machine = machine_check(world)
    request = request_of(world.owner())
    owner = security.still_authorized(world.state, request, security.read_auth(world.state, request, "sse"), "sse")
    reads: list[str] = []

    def spy(module: Any, name: str, label: str) -> None:
        real = getattr(module, name)

        def counted(*a: Any) -> Any:
            reads.append(label)
            return real(*a)

        monkeypatch.setattr(module, name, counted)

    spy(security, "load_ingest_keys", "keys")
    spy(cfaccess, "load_jwks", "jwks")
    assert all(machine() and owner() for _ in range(5))
    assert reads == []  # both files were parsed when the stream was admitted, and have not changed since
    keys_file.write_text(json.dumps({**world.keys, "console": "0" * 48}))
    assert machine() is False and "keys" in reads  # a changed file is read again, at once


# ---- the route ------------------------------------------------------------------------------------------------------


def test_the_route_streams_through_the_apps_one_hub_and_lets_go_when_the_client_leaves(world: World) -> None:
    app = world.client.app
    hub: sse.Hub = app.state.sse_hub  # type: ignore[attr-defined]
    world.post("/ingest/order_events", order_event(1))

    async def go() -> tuple[dict[str, str], bytes, int]:
        sent: list[MutableMapping[str, Any]] = []
        leave = asyncio.Event()
        first = True

        async def receive() -> MutableMapping[str, Any]:
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": b"", "more_body": False}
            await leave.wait()
            return {"type": "http.disconnect"}

        async def send(message: MutableMapping[str, Any]) -> None:
            sent.append(message)
            if b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").count(b"\n\n") >= 2:
                leave.set()

        headers = {**world.sign("console", b"GET /sse"), "last-event-id": "o0;s0"}
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "path": "/sse",
            "raw_path": b"/sse",
            "root_path": "",
            "query_string": b"",
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 1),
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        }
        during = 0

        async def watch() -> None:
            nonlocal during
            while not leave.is_set():
                during = max(during, hub.subscribers)
                await asyncio.sleep(0.001)

        watcher = asyncio.create_task(watch())
        await asyncio.wait_for(app(scope, receive, send), timeout=5.0)
        await watcher
        start = next(m for m in sent if m["type"] == "http.response.start")
        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        return {k.decode(): v.decode() for k, v in start["headers"]}, body, during

    headers, body, during = asyncio.run(go())
    assert headers["content-type"].startswith("text/event-stream") and headers["cache-control"] == "no-store"
    assert headers["x-accel-buffering"] == "no" and "content-encoding" not in headers
    text = body.decode()
    assert text.startswith(HELLO.format("o0;s0") + "id: o1;s0\nevent: order\ndata: {")
    assert during == 1 and hub.subscribers == 0 and not hub.polling
