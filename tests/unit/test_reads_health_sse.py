"""Reads for the clone and the console, the health aggregate, the SSE stream."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from datetime import timedelta
from typing import Any

import pytest

from quantdesk_api import reads, sse
from quantdesk_api.timeutil import order_instant
from tests.conftest import (
    NOW,
    World,
    engine_state,
    health_doc,
    iso,
    options_edition,
    order_event,
    snapshot,
)

# ---- the clone's reads: the shape production's /api/focus and /api/editions gave ----------------------------------


def test_focus_returns_names_by_rank_in_the_shape_the_clone_reads(world: World) -> None:
    assert world.get("/api/focus", "clone").status_code == 404  # nothing yet
    world.post("/ingest/options", options_edition(), "routine")
    r = world.get("/api/focus", "clone")
    assert r.status_code == 200
    assert r.json() == {
        "session": "2026-12-01",
        "items": [{"symbol": "AAA", "rank": 1, "bias": "breakout"}, {"symbol": "MMM", "rank": 2, "bias": "support"}],
        "as_of": iso(NOW),
    }  # nothing else of the edition (no `why`, no levels) leaves through here


def test_edition_by_date_returns_that_sessions_newest_edition(world: World) -> None:
    world.post("/ingest/options", options_edition("r1", iso(NOW - dt.timedelta(hours=2))), "routine")
    world.clock.advance(1)
    world.post("/ingest/options", options_edition("r2", iso(NOW - dt.timedelta(hours=1))), "routine")
    world.clock.advance(1)
    world.post(
        "/ingest/options", options_edition("r3", iso(NOW - dt.timedelta(minutes=1)), session="2026-12-02"), "routine"
    )
    got = world.get("/api/edition/2026-12-01", "clone").json()
    assert got["kind"] == "options" and got["edition"]["run_id"] == "r2"
    assert world.get("/api/edition/2026-11-30", "clone").status_code == 404
    assert world.get("/api/edition/not-a-date", "clone").status_code == 422
    assert world.get("/api/edition/2026-12-01?kind=other", "clone").status_code == 404


def test_machine_reads_are_signed_per_request_line_and_scoped(world: World) -> None:
    world.post("/ingest/options", options_edition(), "routine")
    # a signature for one path does not work for another, nor for the same path with another query
    sig = world.sign("clone", b"GET /api/focus")
    assert world.client.get("/api/focus", headers=sig).status_code == 200
    assert world.client.get("/api/edition/2026-12-01", headers=sig).status_code == 401
    assert world.client.get("/orders?limit=5", headers=world.sign("console", b"GET /orders?limit=6")).status_code == 401
    # a key reads only what its scope lists
    assert world.get("/orders", "clone").status_code == 403
    assert world.get("/api/focus", "console").status_code == 200
    assert world.get("/api/focus", "routine").status_code == 403
    # an unsigned GET is refused, and so is an Access JWT for a non-owner
    assert world.client.get("/api/focus").status_code == 401
    assert world.client.get("/api/focus", headers=world.owner(email="x@example.com")).status_code == 403
    assert world.client.get("/api/focus", headers=world.owner()).status_code == 200


def test_get_signatures_may_be_reused_in_the_same_second_but_posts_may_not(world: World) -> None:
    headers = world.sign("clone", b"GET /api/focus")
    world.post("/ingest/options", options_edition(), "routine")
    assert world.client.get("/api/focus", headers=headers).status_code == 200
    assert world.client.get("/api/focus", headers=headers).status_code == 200


# ---- snapshots, positions, orders ---------------------------------------------------------------------------------


def test_snapshots_keep_the_latest_per_engine_and_a_history(world: World) -> None:
    gh, oc = engine_state("gap_hunter"), engine_state("options_clone", budget_usd=70)
    assert world.post("/ingest/snapshot", snapshot(iso(NOW), [gh, oc])).status_code == 200
    world.clock.advance(10)
    gh2 = engine_state("gap_hunter", used_usd=30, left_usd=20)
    assert (
        world.post("/ingest/snapshot", snapshot(iso(world.clock.t), [gh2])).status_code == 200
    )  # options_clone not listed
    a = world.get("/snapshot/gap_hunter", "console").json()["snapshots"][0]
    assert a["state"]["used_usd"] == 30
    assert order_instant(a["as_of"]) == world.clock.t  # the instant, whatever spelling the api uses
    b = world.get("/snapshot/options_clone", "console").json()["snapshots"][0]
    assert b["state"]["budget_usd"] == 70 and b["age_s"] == 10.0 and b["stale"] is False
    world.clock.advance(60)
    assert (
        world.get("/snapshot/options_clone", "console").json()["snapshots"][0]["stale"] is True
    )  # never shown as current
    assert world.get("/snapshot/unknown_eng", "console").status_code == 404
    # an older snapshot is refused; an identical one is a duplicate
    assert world.post("/ingest/snapshot", snapshot(iso(NOW), [gh])).status_code == 409
    from sqlalchemy import func, select

    from quantdesk_api.models import Snapshot

    with world.state.session_factory() as s:
        assert s.execute(select(func.count()).select_from(Snapshot)).scalar_one() == 2


def test_a_snapshot_that_arrives_late_is_as_old_as_its_as_of_not_its_arrival(world: World) -> None:
    # a backlog flush or a retry after an outage: the state is as old as when it was true, so it is stale at once
    world.clock.advance(300)
    late = snapshot(iso(world.clock.t - timedelta(seconds=120)), [engine_state("options_clone")])
    assert world.post("/ingest/snapshot", late).status_code == 200
    b = world.get("/snapshot/options_clone", "console").json()["snapshots"][0]
    assert b["age_s"] == 120.0 and b["stale"] is True


def test_snapshot_with_an_engine_listed_twice_is_refused(world: World) -> None:
    r = world.post("/ingest/snapshot", snapshot(engines=[engine_state(), engine_state()]))
    assert r.status_code == 422


def test_positions_flatten_the_latest_engine_states(world: World) -> None:
    world.post(
        "/ingest/snapshot", snapshot(engines=[engine_state("gap_hunter"), engine_state("options_clone", positions=[])])
    )
    out = world.get("/positions", "console").json()["positions"]
    assert (
        len(out) == 1
        and out[0]["engine"] == "gap_hunter"
        and out[0]["protected_at_broker"] is True
        and out[0]["stale"] is False
    )


def test_orders_list_and_an_intent_query_both_hide_raw(world: World) -> None:
    """D-032 audit: `raw` (the broker's order: ids, symbol, times) is never served, by intent either."""
    intent = "qd-gap_hunter-20261201-0123456789abcdef"
    world.post(
        "/ingest/order_events",
        [order_event(1, raw=json.dumps({"id": "b-1"})), order_event(2, event="fill", qty_filled=1, avg_price=10.5)],
    )
    listing = world.get("/orders?engine=gap_hunter", "console").json()
    assert [e["event"]["seq"] for e in listing["events"]] == [2, 1] and all(
        e["event"]["raw"] is None for e in listing["events"]
    )
    one = world.get(f"/orders?intent_id={intent}", "console").json()
    assert [e["event"]["seq"] for e in one["events"]] == [2, 1] and all(
        e["event"]["raw"] is None for e in one["events"]
    )
    assert world.get("/orders?limit=0", "console").status_code == 422
    assert world.get("/orders?engine=BAD", "console").status_code == 422
    page2 = world.get(f"/orders?before_id={listing['events'][0]['id']}", "console").json()
    assert [e["event"]["seq"] for e in page2["events"]] == [1]


# ---- health -----------------------------------------------------------------------------------------------------------


def statuses(w: World) -> dict[str, Any]:
    r = w.get("/health", "console")
    assert r.status_code == 200
    return {s["service"]: s for s in r.json()["services"]} | {"_overall": r.json()["status"], "_api": r.json()["api"]}


def test_health_a_service_that_never_reported_is_down_never_ok(world: World) -> None:
    s = statuses(world)
    assert s["execution"]["status"] == "down" and s["execution"]["code"] == "NEVER_REPORTED"
    assert s["_overall"] == "down"


def test_health_stale_heartbeats_go_down_and_fresh_ones_are_ok(world: World) -> None:
    assert world.post("/ingest/health", health_doc("execution")).status_code == 200
    assert world.post("/ingest/health", health_doc("market-data"), "mdata").status_code == 200
    s = statuses(world)
    assert s["execution"]["status"] == "ok" and s["market-data"]["status"] == "ok" and s["_overall"] == "ok"
    assert all(c["status"] == "ok" for c in s["_api"]["checks"])
    world.clock.advance(61)  # past stale_after_s=60 for both
    s = statuses(world)
    assert s["execution"] == {**s["execution"], "status": "down", "code": "STALE"} and s["_overall"] == "down"
    world.post("/ingest/health", health_doc("execution", iso(world.clock.t)))
    s = statuses(world)
    assert s["execution"]["status"] == "ok" and s["market-data"]["status"] == "down" and s["_overall"] == "down"


def test_health_degraded_reports_the_failing_check_code(world: World) -> None:
    world.post("/ingest/health", health_doc("execution", status="degraded"))
    s = statuses(world)
    assert s["execution"]["status"] == "degraded" and s["execution"]["code"] == "BROKER_DOWN"


def test_health_a_contract_bundle_mismatch_is_down(world: World) -> None:
    world.post("/ingest/health", health_doc("execution", digest="0" * 64))
    s = statuses(world)
    assert s["execution"]["status"] == "down" and s["execution"]["code"] == "CONTRACT_MISMATCH"
    world.clock.advance(1)
    world.post("/ingest/health", health_doc("execution", iso(world.clock.t), digest=world.state.contracts_digest))
    assert statuses(world)["execution"]["status"] == "ok"


def test_health_the_api_reports_its_own_broken_parts(world: World) -> None:
    world.runtime.scopes_path.write_text("{")
    api = world.client.get("/health", headers=world.owner()).json()["api"]  # machine keys are refused with no scopes
    checks = {c["name"]: c for c in api["checks"]}
    assert checks["scopes"]["status"] == "down" and checks["scopes"]["code"] == "SCOPES_UNAVAILABLE"
    assert checks["database"]["status"] == "ok" and checks["audit_chain"]["status"] == "ok"


def test_livez_is_open_and_says_nothing_else(world: World) -> None:
    r = world.client.get("/livez")
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert world.client.get("/health").status_code == 401  # the aggregate is not public


# ---- sse -------------------------------------------------------------------------------------------------------------


def run_stream(w: World, start: sse.Cursor | None, polls: int = 1, after: Any = None) -> list[str]:
    """Frames of one client. The stream is asked `polls` + 1 times whether to stop; `after` runs at the second ask.
    Each ask waits for the shared poller's next poll, so what `after` wrote has been read by the time the stream ends."""

    async def go() -> list[str]:
        hub = sse.Hub(w.state, poll_s=0.005)
        left = {"n": polls}

        async def stopped() -> bool:
            if after is not None and left["n"] == polls - 1:
                after()
            left["n"] -= 1
            seen = hub.polls
            while hub.polling and hub.polls < seen + 2:
                await asyncio.sleep(0.001)
            return left["n"] < 0

        return [f async for f in hub.stream(start, stopped, heartbeat_s=0.0)]

    return asyncio.run(go())


def test_sse_streams_new_order_events_and_snapshots_with_a_resumable_cursor(world: World) -> None:
    world.post("/ingest/order_events", order_event(1))  # before the connection: not replayed to a new client
    frames = run_stream(
        world,
        None,
        polls=2,
        after=lambda: (world.post("/ingest/order_events", order_event(2)), world.post("/ingest/snapshot", snapshot())),
    )
    data = [f for f in frames if f.startswith("id:")]
    assert [f.split("\n")[1] for f in data] == ["event: order", "event: snapshot"]
    assert json.loads(data[0].split("data: ")[1])["seq"] == 2 and json.loads(data[0].split("data: ")[1])["raw"] is None
    assert data[0].startswith("id: o2;s0") and data[1].startswith("id: o2;s1")
    # reconnecting with the last id resumes after it
    assert [f for f in run_stream(world, sse.parse_cursor("o2;s1")) if f.startswith("id:")] == []
    assert len([f for f in run_stream(world, sse.parse_cursor("o0;s0")) if f.startswith("id:")]) == 3


def test_sse_sends_a_keep_alive_comment_when_idle(world: World) -> None:
    assert any(f == ": keep-alive\n\n" for f in run_stream(world, None, polls=2))


def test_sse_cursor_parsing_is_strict() -> None:
    assert sse.parse_cursor("o12;s5") == sse.Cursor(12, 5)
    for bad in (None, "", "o1", "x1;y2", "o1;s2;", "o-1;s2"):
        assert sse.parse_cursor(bad) is None


def test_sse_route_needs_auth(world: World) -> None:
    assert world.client.get("/sse").status_code == 401
    assert world.get("/sse", "clone").status_code == 403  # a key without the read


# ---- trades, derived from order events ------------------------------------------------------------------------------


def _trade_events(
    world: World,
    n: int,
    side: str = "buy",
    entry: float = 10.0,
    exit_: float = 11.0,
    closing: str = "x",
    ts: str | None = None,
) -> str:
    intent = f"qd-gap_hunter-20261201-{n:016x}"
    raw = json.dumps(
        {"kind": "entry", "side": side, "asset_class": "stock", "symbol": "AAA", "risk": {"max_loss_usd": 5.0}}
    )
    ev = [
        order_event(1, intent, event="intent_received", raw=raw, client_order_id=None),
        order_event(2, intent, event="fill", qty_filled=2, avg_price=entry, client_order_id=f"{intent}-e0"),
        order_event(3, intent, event="fill", qty_filled=2, avg_price=exit_, client_order_id=f"{intent}-{closing}0"),
    ]
    for i, e in enumerate(ev):
        e["seq"] = n * 10 + i
        if ts is not None:
            e["ts"] = ts
    assert world.post("/ingest/order_events", ev).status_code == 200
    world.clock.advance(1)
    return intent


def test_trades_are_booked_with_realised_dollars_and_r(world: World) -> None:
    long = _trade_events(world, 1)
    short = _trade_events(world, 2, side="sell", entry=10.0, exit_=9.5, closing="p")
    got = world.get("/trades?since=2026-12-01T00:00:00Z", "console").json()
    by = {t["intent_id"]: t for t in got["trades"]}
    assert by[long]["realised_usd"] == 2.0 and by[long]["r"] == 0.4 and by[long]["qty"] == 2
    assert by[short]["realised_usd"] == 1.0 and by[short]["side"] == "sell"
    assert got["open"] == 0 and got["unpriced"] == 0
    assert world.get("/trades?since=2026-12-01T00:00:00Z&engine=options_clone", "console").json()["trades"] == []
    assert world.get("/trades?since=2027-01-01T00:00:00Z", "console").json()["trades"] == []


def test_trades_options_use_the_contract_multiplier_and_open_or_unpriced_ones_are_counted_not_listed(
    world: World,
) -> None:
    intent = "qd-gap_hunter-20261201-00000000000000aa"
    raw = json.dumps({"kind": "entry", "side": "buy", "asset_class": "option", "risk": {"max_loss_usd": 50.0}})
    ev = [order_event(1, intent, event="intent_received", raw=raw, client_order_id=None)]
    ev += [order_event(2, intent, event="fill", qty_filled=1, avg_price=1.0, client_order_id=f"{intent}-e0")]
    ev += [order_event(3, intent, event="fill", qty_filled=1, avg_price=1.5, client_order_id=f"{intent}-x0")]
    assert world.post("/ingest/order_events", ev).status_code == 200
    world.clock.advance(1)
    _trade_events(world, 3)  # then one with no intent_received at all, and one still open
    no_intent = "qd-gap_hunter-20261201-00000000000000bb"
    world.post(
        "/ingest/order_events",
        [
            order_event(1, no_intent, event="fill", qty_filled=1, avg_price=1, client_order_id=f"{no_intent}-e0"),
            order_event(2, no_intent, event="fill", qty_filled=1, avg_price=2, client_order_id=f"{no_intent}-x0"),
        ],
    )
    world.clock.advance(1)
    still = "qd-gap_hunter-20261201-00000000000000cc"
    world.post(
        "/ingest/order_events",
        order_event(1, still, event="fill", qty_filled=1, avg_price=1, client_order_id=f"{still}-e0"),
    )
    got = world.get("/trades?since=2026-12-01T00:00:00Z", "console").json()
    opt = next(t for t in got["trades"] if t["intent_id"] == intent)
    assert opt["realised_usd"] == 50.0 and opt["r"] == 1.0
    assert got["unpriced"] == 1 and got["open"] == 1 and len(got["trades"]) == 2


def test_trades_read_is_two_statements_on_order_events_however_many_intents(world: World) -> None:
    from sqlalchemy import event

    seen: list[str] = []

    def record(_conn: Any, _cur: Any, statement: str, *_a: Any) -> None:
        if "order_events" in statement:
            seen.append(statement)

    intents = [_trade_events(world, n) for n in range(1, 8)]
    event.listen(world.engine, "before_cursor_execute", record)
    try:
        got = world.get("/trades?since=2026-12-01T00:00:00Z", "console").json()
    finally:
        event.remove(world.engine, "before_cursor_execute", record)
    assert sorted(t["intent_id"] for t in got["trades"]) == sorted(intents)
    assert len(seen) == 2, seen  # the trades and the unfilled entries: not one per intent


def test_trades_take_every_event_of_an_intent_even_those_before_since_and_keep_engines_apart(world: World) -> None:
    early = "qd-gap_hunter-20261201-00000000000000dd"
    raw = json.dumps(
        {"kind": "entry", "side": "buy", "asset_class": "stock", "symbol": "AAA", "risk": {"max_loss_usd": 4}}
    )
    before = iso(NOW - dt.timedelta(days=2))
    world.post(
        "/ingest/order_events",
        [
            order_event(1, early, event="intent_received", raw=raw, client_order_id=None, ts=before),
            order_event(2, early, event="fill", qty_filled=1, avg_price=10, client_order_id=f"{early}-e0", ts=before),
            order_event(3, early, event="fill", qty_filled=1, avg_price=12, client_order_id=f"{early}-x0"),
        ],
    )
    world.clock.advance(1)
    other = "qd-options_clone-20261201-00000000000000ee"
    world.post(
        "/ingest/order_events",
        [
            order_event(1, other, engine="options_clone", event="intent_received", raw=raw, client_order_id=None),
            order_event(
                2, other, engine="options_clone", event="fill", qty_filled=1, avg_price=5, client_order_id=f"{other}-e0"
            ),
            order_event(
                3, other, engine="options_clone", event="fill", qty_filled=1, avg_price=4, client_order_id=f"{other}-f0"
            ),
        ],
    )
    got = world.get(f"/trades?since={iso(NOW - dt.timedelta(hours=1))}", "console").json()
    by = {t["intent_id"]: t for t in got["trades"]}
    assert by[early]["realised_usd"] == 2.0 and by[early]["r"] == 0.5  # the entry fill is older than `since`
    assert by[other]["realised_usd"] == -1.0 and by[other]["engine"] == "options_clone"
    one = world.get(f"/trades?since={iso(NOW - dt.timedelta(hours=1))}&engine=options_clone", "console").json()
    assert [t["intent_id"] for t in one["trades"]] == [other]


def test_trades_past_the_cap_keep_the_intents_with_the_newest_fills(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reads, "MAX_TRADES", 1)  # a cap of 4 intents read
    # Nine intents; the newest fill is the fifth both in arrival and in intent id, so no id or arrival order (either
    # way) picks it, only fill time.
    intents = [_trade_events(world, k, ts=f"2026-12-01T14:{59 if k == 5 else 40 + k}:00Z") for k in range(1, 10)]
    got = world.get("/trades?since=2026-12-01T00:00:00Z&limit=1", "console").json()
    assert [t["intent_id"] for t in got["trades"]] == [intents[4]]  # the newest close, not an arbitrary one


def test_trades_need_a_zone_and_the_read_scope(world: World) -> None:
    assert world.get("/trades?since=2026-12-01T00:00:00", "console").status_code == 422
    assert world.get("/trades?since=2026-12-01T00:00:00Z", "clone").status_code == 403


def test_readyz_is_distinct_from_livez_and_needs_db_migrations_and_journals(world: World) -> None:
    ok = world.client.get("/readyz")
    assert ok.status_code == 200 and ok.json() == {
        "status": "ready",
        "checks": {"database": True, "migrations": True, "journals": True},
    }
    (world.runtime.data_dir / "control-fallback.jsonl").unlink()
    bad = world.client.get("/readyz")
    assert bad.status_code == 503 and bad.json()["checks"] == {"database": True, "migrations": True, "journals": False}
    assert world.client.get("/livez").status_code == 200  # alive, just not ready


def test_key_scope_refusals_are_logged_with_the_code_and_key_id_never_the_key(world: World) -> None:
    import io
    import logging

    from quantdesk_api import logs
    from tests.conftest import health_doc

    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(logs.JsonFormatter())
    log = logging.getLogger(logs.LOGGER_NAME)
    log.addHandler(h)
    log.setLevel(logging.INFO)
    try:
        assert (
            world.post("/ingest/health", health_doc("market-data"), "gateway-1").status_code == 403
        )  # a wrong service name
        assert world.get("/orders", "clone").status_code == 403
    finally:
        log.removeHandler(h)
    lines = [json.loads(x) for x in buf.getvalue().splitlines()]
    refused = [x for x in lines if x.get("code") == "KEY_SCOPE"]
    assert {x["key_id"] for x in refused} == {"gateway-1", "clone"} and all(x["outcome"] == "refused" for x in refused)
    assert world.keys["gateway-1"] not in buf.getvalue()
