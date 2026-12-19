"""Core 0.4.0 order events as execution #47 sends them (QD-EXP-0004 scorer, D-032).

* A `rejected` row may carry `reason_codes`: every code of the refusal, `reason_code` its first. Stored and served as sent.
* `fill`, `partial_fill`, `cancel_confirmed` and the broker's `rejected` carry the broker's order in `raw` (a JSON
  string with ids, symbol and the broker's times). Taken and stored; never in a list read, the stream or a log line.
* A broker-made OTO stop leg has no client order id of ours: its `fill` / `partial_fill` rows come with
  `client_order_id` null and the leg's `broker_order_id`. They are the trade's stop fill and close the trade.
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


def _stop_fill(seq: int, event: str, qty: float, price: float) -> dict[str, Any]:
    """A broker-made OTO stop leg's fill: no client order id of ours, the leg named by its broker id."""
    return order_event(
        seq, INTENT, event=event, client_order_id=None, broker_order_id="b7f0c1d2-0000-4000-8000-00000000s70p",
        broker_status=event, qty_filled=qty, avg_price=price, raw=RAW,
    )  # fmt: skip


def test_d032_a_null_cid_stop_fill_is_stored_and_closes_the_trade(world: World) -> None:
    entry = order_event(2, INTENT, event="fill", qty_filled=2, avg_price=10.0, client_order_id=f"{INTENT}-e0")
    evs = [_intent(1), entry, _stop_fill(3, "partial_fill", 1, 9.0), _stop_fill(4, "fill", 2, 9.0)]
    assert world.post("/ingest/order_events", evs).status_code == 200
    got = world.get("/trades?since=2026-12-01T00:00:00Z", "console").json()
    (t,) = got["trades"]
    assert t["intent_id"] == INTENT and t["exit_avg"] == 9.0 and t["realised_usd"] == -2.0 and t["r"] == -0.4
    assert got["open"] == 0 and got["unpriced"] == 0


def test_d032_a_null_cid_stop_partial_fill_leaves_the_trade_open(world: World) -> None:
    entry = order_event(2, INTENT, event="fill", qty_filled=2, avg_price=10.0, client_order_id=f"{INTENT}-e0")
    assert (
        world.post("/ingest/order_events", [_intent(1), entry, _stop_fill(3, "partial_fill", 1, 9.0)]).status_code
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
