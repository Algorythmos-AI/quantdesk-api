"""The shared SSE poller: one database poll for any number of clients, the same bytes on the wire, per-client cursors,
a slow client that catches up, a failed poll that ends the streams, and authorization asked again while a stream is
open."""

from __future__ import annotations

import asyncio
import functools
import json
from collections.abc import AsyncIterator, Awaitable, Callable, MutableMapping
from typing import Any

import pytest
from starlette.requests import Request

from quantdesk_api import security, sse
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
    assert all(o == [HELLO.format("o0;s0")] for o in outs) and ids(again) == ["o1;s0"]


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
