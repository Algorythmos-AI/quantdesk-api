"""Core 0.4.0 order events as execution #47 sends them (QD-EXP-0004 scorer, D-032).

* A `rejected` row may carry `reason_codes`: every code of the refusal, `reason_code` its first. Stored and served as sent.
* `fill`, `partial_fill`, `cancel_confirmed` and the broker's `rejected` carry the broker's order in `raw` (a JSON
  string with ids, symbol and the broker's times). Taken and stored; never in a list read, the stream or a log line.
* A broker-made OTO stop leg has no client order id of ours: its `fill` / `partial_fill` rows come with
  `client_order_id` null and the leg's `broker_order_id`. They are the trade's stop fill and close the trade only when
  that broker id is the trade's own stop, as its `protected` (or `rerested`) row names it; any other is an orphan, never
  booked.
* A trade whose closing fills exceed what its entry filled is unpriced: no dollars and no R (never a figure).
* No read returns `raw`: not a list, not an intent query, not the stream, not any other read.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.conftest import World, order_event

INTENT = "qd-gap_hunter-20261201-00000000000000e1"
BROKER_ORDER = {
    "id": "b7f0c1d2-0000-4000-8000-00000000abcd",
    "client_order_id": f"{INTENT}-e0",
    "symbol": "ZZQX",
    "side": "buy",
    "qty": "2",
    "filled_qty": "2",
    "filled_avg_price": "10.0",
    "status": "filled",
    "filled_at": "2026-12-01T14:31:07.123456Z",
}
RAW = json.dumps(BROKER_ORDER, sort_keys=True, separators=(",", ":"))


def test_d032_a_refusal_with_every_code_is_stored_and_served(world: World) -> None:
    ev = order_event(
        1, INTENT, event="rejected", client_order_id=None, reason_code="DISARMED_LATCH",
        reason_codes=["DISARMED_LATCH", "LATCH_UNREADABLE"],
    )  # fmt: skip
    assert world.post("/ingest/order_events", [ev]).status_code == 200
    (got,) = world.get(f"/orders?intent_id={INTENT}", "console").json()["events"]
    assert got["event"]["reason_codes"] == ["DISARMED_LATCH", "LATCH_UNREADABLE"]
    assert got["event"]["reason_code"] == "DISARMED_LATCH"


@pytest.mark.parametrize(
    "bad",
    [
        {"reason_codes": []},  # at least one
        {"reason_codes": ["DISARMED_LATCH", "DISARMED_LATCH"]},  # no repeats
        {"reason_codes": ["not a code"]},
    ],
)
def test_d032_reason_codes_are_held_to_their_shape(world: World, bad: dict[str, Any]) -> None:
    ev = order_event(1, INTENT, event="rejected", client_order_id=None, reason_code="DISARMED_LATCH", **bad)
    assert world.post("/ingest/order_events", [ev]).status_code == 422


@pytest.mark.parametrize("event", ["fill", "partial_fill", "cancel_confirmed", "rejected"])
def test_d032_a_broker_answer_row_with_raw_is_taken_and_never_listed_streamed_or_logged(
    world: World, event: str, capsys: pytest.CaptureFixture[str]
) -> None:
    over: dict[str, Any] = {"raw": RAW, "broker_order_id": BROKER_ORDER["id"], "broker_status": "filled"}
    if event in ("fill", "partial_fill"):
        over |= {"qty_filled": 2, "avg_price": 10.0}
    if event == "rejected":
        over |= {"reason_code": "BROKER_REJECTED", "reason_codes": ["BROKER_REJECTED"]}
    capsys.readouterr()
    assert world.post("/ingest/order_events", [order_event(1, INTENT, event=event, **over)]).status_code == 200
    (listed,) = world.get("/orders?engine=gap_hunter", "console").json()["events"]
    assert listed["event"]["event"] == event and listed["event"]["raw"] is None
    out = capsys.readouterr()
    for secret in ("ZZQX", BROKER_ORDER["filled_at"], BROKER_ORDER["id"]):
        assert secret not in out.out and secret not in out.err


def _intent(seq: int) -> dict[str, Any]:
    raw = json.dumps({"kind": "entry", "side": "buy", "asset_class": "stock", "risk": {"max_loss_usd": 5.0}})
    return order_event(seq, INTENT, event="intent_received", raw=raw, client_order_id=None)


STOP = "b7f0c1d2-0000-4000-8000-00000000s70p"
OTHER = "b7f0c1d2-0000-4000-8000-0000000other"


def _protected(seq: int, broker_id: str = STOP, event: str = "protected") -> dict[str, Any]:
    """Execution's H4 row: a stop rests for the trade, named by the stop order's broker id (an OTO leg has no cid)."""
    return order_event(seq, INTENT, event=event, client_order_id=None, broker_order_id=broker_id, broker_status="new")


def _stop_fill(seq: int, event: str, qty: float, price: float, broker_id: str = STOP) -> dict[str, Any]:
    """A broker-made OTO stop leg's fill: no client order id of ours, the leg named by its broker id."""
    return order_event(
        seq, INTENT, event=event, client_order_id=None, broker_order_id=broker_id,
        broker_status=event, qty_filled=qty, avg_price=price, raw=RAW,
    )  # fmt: skip


def _entry(seq: int, qty: float = 2, price: float = 10.0) -> dict[str, Any]:
    return order_event(seq, INTENT, event="fill", qty_filled=qty, avg_price=price, client_order_id=f"{INTENT}-e0")


def _trades(world: World) -> dict[str, Any]:
    got: dict[str, Any] = world.get("/trades?since=2026-12-01T00:00:00Z", "console").json()
    return got


def test_d032_a_null_cid_stop_fill_is_stored_and_closes_the_trade(world: World) -> None:
    entry = order_event(2, INTENT, event="fill", qty_filled=2, avg_price=10.0, client_order_id=f"{INTENT}-e0")
    evs = [_intent(1), entry, _protected(5), _stop_fill(3, "partial_fill", 1, 9.0), _stop_fill(4, "fill", 2, 9.0)]
    assert world.post("/ingest/order_events", evs).status_code == 200
    got = world.get("/trades?since=2026-12-01T00:00:00Z", "console").json()
    (t,) = got["trades"]
    assert t["intent_id"] == INTENT and t["exit_avg"] == 9.0 and t["realised_usd"] == -2.0 and t["r"] == -0.4
    assert got["open"] == 0 and got["unpriced"] == 0


def test_d032_a_null_cid_stop_partial_fill_leaves_the_trade_open(world: World) -> None:
    entry = order_event(2, INTENT, event="fill", qty_filled=2, avg_price=10.0, client_order_id=f"{INTENT}-e0")
    assert (
        world.post(
            "/ingest/order_events", [_intent(1), entry, _protected(4), _stop_fill(3, "partial_fill", 1, 9.0)]
        ).status_code
        == 200
    )
    got = world.get("/trades?since=2026-12-01T00:00:00Z", "console").json()
    assert got["trades"] == [] and got["open"] == 1


def test_d032_a_null_cid_fill_without_a_broker_id_is_not_a_leg(world: World) -> None:
    """No client id and no broker id: nothing names the order, so it closes nothing (never guessed)."""
    entry = order_event(2, INTENT, event="fill", qty_filled=2, avg_price=10.0, client_order_id=f"{INTENT}-e0")
    orphan = order_event(3, INTENT, event="fill", qty_filled=2, avg_price=9.0, client_order_id=None)
    assert world.post("/ingest/order_events", [_intent(1), entry, orphan]).status_code == 200
    got = world.get("/trades?since=2026-12-01T00:00:00Z", "console").json()
    assert got["trades"] == [] and got["open"] == 1


def test_d032_a_null_cid_fill_of_another_broker_order_is_an_orphan_and_never_booked(world: World) -> None:
    """Its broker id is not the stop the trade's `protected` row names: it closes nothing, so the trade stays open."""
    evs = [_intent(1), _entry(2), _protected(3), _stop_fill(4, "fill", 2, 9.0, broker_id=OTHER)]
    assert world.post("/ingest/order_events", evs).status_code == 200
    got = _trades(world)
    assert got["trades"] == [] and got["open"] == 1


def test_d032_a_null_cid_fill_with_no_protected_row_is_an_orphan(world: World) -> None:
    evs = [_intent(1), _entry(2), _stop_fill(3, "fill", 2, 9.0)]
    assert world.post("/ingest/order_events", evs).status_code == 200
    got = _trades(world)
    assert got["trades"] == [] and got["open"] == 1


def test_d032_a_rerested_stop_is_the_trades_stop_too(world: World) -> None:
    evs = [_intent(1), _entry(2), _protected(3, OTHER), _protected(4, STOP, "rerested"), _stop_fill(5, "fill", 2, 9.0)]
    assert world.post("/ingest/order_events", evs).status_code == 200
    (t,) = _trades(world)["trades"]
    assert t["realised_usd"] == -2.0


def test_d032_an_over_closed_trade_is_unpriced_never_a_figure(world: World) -> None:
    """The audit's probe: entry 2@10, the broker stop 2@9 and our exit 2@11. Four closed of two held: no P&L, no R."""
    exit_ = order_event(6, INTENT, event="fill", qty_filled=2, avg_price=11.0, client_order_id=f"{INTENT}-x0")
    evs = [_intent(1), _entry(2), _protected(3), _stop_fill(4, "fill", 2, 9.0), exit_]
    assert world.post("/ingest/order_events", evs).status_code == 200
    got = _trades(world)
    assert got["trades"] == [] and got["unpriced"] == 1 and got["open"] == 0


def test_d032_no_read_returns_raw(world: World) -> None:
    """Every GET the console can make, after rows that carry `raw`: the broker's order is in no answer."""
    evs = [_intent(1), _entry(2) | {"raw": RAW}, _protected(3), _stop_fill(4, "fill", 2, 9.0)]
    assert world.post("/ingest/order_events", evs).status_code == 200
    for path in (
        "/orders",
        "/orders?engine=gap_hunter",
        f"/orders?intent_id={INTENT}",
        "/trades?since=2026-12-01T00:00:00Z",
        "/positions",
        "/snapshot/gap_hunter",
        "/audit",
        "/deliveries",
        "/decisions",
        "/health",
        "/control/state",
    ):
        r = world.get(path, "console")
        for secret in ("ZZQX", BROKER_ORDER["filled_at"], '"raw": "', '"raw":"'):
            assert secret not in r.text, (path, secret)
        if path.startswith("/orders"):
            assert all(e["event"]["raw"] is None for e in r.json()["events"]), path
