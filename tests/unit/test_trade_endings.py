"""`/trades`: how each trade ended, the price its entry saw, and the entries that bought nothing.

All of it is read from order events. A sell's `sent` row names the intent that asked for it (`requested_by`), so an ending
is linked exactly or is null: never matched by symbol or time, and never guessed.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.conftest import World, order_event

ENTRY = "qd-gap_hunter-20261201-00000000000000a1"
ASK = "qd-gap_hunter-20261201-00000000000000b1"
ASK2 = "qd-gap_hunter-20261201-00000000000000b2"
STOP = "b7f0c1d2-0000-4000-8000-00000000s70p"


def _bought(entry: str = ENTRY, seen: float | None = 9.9) -> list[dict[str, Any]]:
    risk: dict[str, Any] = {"max_loss_usd": 5.0}
    if seen is not None:
        risk["decision_price"] = seen
    doc = {"kind": "entry", "side": "buy", "asset_class": "stock", "symbol": "AAA", "risk": risk}
    cid = f"{entry}-e0"
    return [
        order_event(1, entry, event="intent_received", raw=json.dumps(doc), client_order_id=None),
        order_event(
            2, entry, event="fill", qty_filled=2, avg_price=10.0, client_order_id=cid, ts="2026-12-01T14:40:00Z"
        ),
    ]


def _asked(intent: str, code: str, kind: str = "exit", seen: float = 11.0, seq: int = 3) -> dict[str, Any]:
    doc = {"kind": kind, "side": "sell", "reason_code": code, "risk": {"max_loss_usd": 0, "decision_price": seen}}
    return order_event(seq, intent, event="intent_received", raw=json.dumps(doc), client_order_id=None)


def _sold(
    leg: str = "x0", by: str | None = ASK, qty: float = 2, price: float = 10.8, seq: int = 10, entry: str = ENTRY
) -> list[dict[str, Any]]:
    cid = f"{entry}-{leg}"
    raw = json.dumps({"kind": "exit", "requested_by": by, "client_order_id": cid})
    return [
        order_event(seq, entry, event="sent", raw=raw, client_order_id=cid),
        order_event(seq + 1, entry, event="fill", qty_filled=qty, avg_price=price, client_order_id=cid),
    ]


def _read(world: World, events: list[dict[str, Any]]) -> dict[str, Any]:
    assert world.post("/ingest/order_events", events).status_code == 200
    got: dict[str, Any] = world.get("/trades?since=2026-12-01T00:00:00Z", "console").json()
    return got


def _trade(world: World, events: list[dict[str, Any]]) -> dict[str, Any]:
    (t,) = _read(world, events)["trades"]
    return dict(t)


def _ending(t: dict[str, Any]) -> tuple[Any, Any]:
    assert "exit_seen" not in t  # a bot with no quote writes its own buying price: not served as a price seen
    return t["ended_by"], t["exit_reason"]


def test_a_bot_exit_carries_its_own_reason_and_the_entrys_price_seen(world: World) -> None:
    t = _trade(world, [*_bought(), _asked(ASK, "EXIT_INVENTED"), *_sold()])
    assert _ending(t) == ("bot", "EXIT_INVENTED")
    assert t["entry_seen"] == 9.9 and t["entry_avg"] == 10.0 and t["exit_avg"] == 10.8
    assert t["opened_at"].startswith("2026-12-01T14:40:00")


@pytest.mark.parametrize(
    ("code", "kind", "leg", "told"),
    [
        ("EXIT_INVENTED_R2", "exit", "x0", "EXIT_INVENTED"),  # an attempt is not another reason
        ("FLATTEN_R13", "flatten", "f0", "FLATTEN"),
        ("DNE_EXPIRY", "flatten", "f0", "DNE_EXPIRY"),
        ("EXIT_R2D", "exit", "x0", "EXIT_R2D"),  # not an attempt: left as it is
    ],
)
def test_a_resend_has_the_reason_of_the_first(world: World, code: str, kind: str, leg: str, told: str) -> None:
    assert _ending(_trade(world, [*_bought(), _asked(ASK, code, kind), *_sold(leg)])) == ("bot", told)


@pytest.mark.parametrize("code", ["a sentence, not a code", "<b>X</b>", "A" * 33, "_R2", 7, 42])
def test_an_exit_reason_that_is_not_a_code_is_null_and_the_bot_still_ended_it(world: World, code: Any) -> None:
    assert _ending(_trade(world, [*_bought(), _asked(ASK, code), *_sold()])) == ("bot", None)


def test_our_own_stop_order_ended_it_by_the_stop(world: World) -> None:
    assert _ending(_trade(world, [*_bought(), *_sold("p0", None, price=9.0)])) == ("stop", None)


def test_a_broker_made_stop_leg_ended_it_by_the_stop(world: World) -> None:
    rests = order_event(5, ENTRY, event="protected", client_order_id=None, broker_order_id=STOP)
    hit = order_event(
        6, ENTRY, event="fill", client_order_id=None, broker_order_id=STOP, qty_filled=2, avg_price=9.0
    )  # fmt: skip
    assert _ending(_trade(world, [*_bought(), rests, hit])) == ("stop", None)


def test_a_stop_a_bot_asked_for_is_still_the_stop(world: World) -> None:
    asked = _asked(ASK, "PROTECT", "protect", seen=10.0)
    assert _ending(_trade(world, [*_bought(), asked, *_sold("p1", ASK, price=9.0)])) == ("stop", None)


def test_a_sell_nobody_asked_for_is_the_order_services_own(world: World) -> None:
    assert _ending(_trade(world, [*_bought(), *_sold("f0", None)])) == ("order_service", None)


def test_an_exit_with_no_asker_is_not_known(world: World) -> None:
    """The service writes an order it found again with no asker: for an exit that cannot be told from its own."""
    assert _ending(_trade(world, [*_bought(), *_sold("x0", None)])) == (None, None)


@pytest.mark.parametrize("leg", ["x0", "f0"])
def test_an_order_id_written_down_twice_with_two_askers_is_not_known(world: World, leg: str) -> None:
    again = _sold(leg, None, seq=30)[0]
    evs = [*_bought(), _asked(ASK, "EXIT_INVENTED"), *_sold(leg), again]
    assert _ending(_trade(world, evs)) == (None, None)


@pytest.mark.parametrize("raw", [None, "not json", "[]", "{}", '{"requested_by": 7}'])
def test_a_sell_whose_sent_row_does_not_say_is_not_known(world: World, raw: str | None) -> None:
    sent, fill = _sold()
    assert _ending(_trade(world, [*_bought(), {**sent, "raw": raw}, fill])) == (None, None)


def test_a_sell_with_no_sent_row_is_not_known(world: World) -> None:
    assert _ending(_trade(world, [*_bought(), _sold()[1]])) == (None, None)


def test_a_sell_whose_asking_intent_is_not_on_file_is_not_known(world: World) -> None:
    assert _ending(_trade(world, [*_bought(), *_sold()])) == (None, None)


def test_two_sells_for_two_reasons_are_mixed(world: World) -> None:
    evs = [*_bought(), _asked(ASK, "EXIT_INVENTED"), _asked(ASK2, "EXIT_OTHER", seq=4)]
    evs += [*_sold("x0", ASK, 1), *_sold("x1", ASK2, 1, seq=12)]
    assert _ending(_trade(world, evs)) == ("mixed", None)


def test_two_sells_for_one_reason_keep_it(world: World) -> None:
    evs = [*_bought(), _asked(ASK, "EXIT_INVENTED"), _asked(ASK2, "EXIT_INVENTED_R1", seen=10.5, seq=4)]
    evs += [*_sold("x0", ASK, 1), *_sold("x1", ASK2, 1, seq=12)]
    assert _ending(_trade(world, evs)) == ("bot", "EXIT_INVENTED")


def test_a_sell_that_filled_nothing_does_not_count_as_an_ending(world: World) -> None:
    dead = _sold("x0", ASK)[0]
    evs = [*_bought(), _asked(ASK, "EXIT_INVENTED"), dead, *_sold("p1", None, price=9.0, seq=12)]
    assert _ending(_trade(world, evs)) == ("stop", None)


@pytest.mark.parametrize("seen", [None, 0.0, -1.0])
def test_an_entry_with_no_price_seen_says_null_and_is_still_listed(world: World, seen: float | None) -> None:
    t = _trade(world, [*_bought(seen=seen), *_sold("p0", None)])
    assert t["entry_seen"] is None and t["realised_usd"] == 1.6


def _bought_for(code: Any) -> list[dict[str, Any]]:
    evs = _bought()
    evs[0]["raw"] = json.dumps(json.loads(evs[0]["raw"]) | {"reason_code": code})
    return evs


def test_the_entrys_own_reason_code_is_served_for_a_trade(world: World) -> None:
    """The owner's decision of 27 December 2026: a trade says which setup it was bought for, as the bot coded it."""
    assert _trade(world, [*_bought_for("ENTRY_INVENTED"), *_sold("p0", None)])["entry_reason"] == "ENTRY_INVENTED"


@pytest.mark.parametrize("code", [None, "", 7, ["ENTRY_INVENTED"], "entry words", "ENTRY_" + "X" * 40])
def test_an_entry_reason_that_is_not_a_code_is_null_and_the_trade_is_still_listed(world: World, code: Any) -> None:
    t = _trade(world, [*_bought_for(code), *_sold("p0", None)])
    assert t["entry_reason"] is None and t["realised_usd"] == 1.6


def _withdrawn(n: int, qty: float | None = 0, leg: str = "e0", **over: Any) -> dict[str, Any]:
    intent = f"qd-gap_hunter-20261201-{n:016x}"
    return order_event(
        n, intent, event="cancel_confirmed", qty_filled=qty, client_order_id=f"{intent}-{leg}", **over
    )  # fmt: skip


def test_an_entry_withdrawn_with_nothing_bought_is_counted_once(world: World) -> None:
    again = _withdrawn(0x31, leg="e1") | {"seq": 99}
    assert _read(world, [_withdrawn(0x30), _withdrawn(0x31, None), again])["unfilled"] == 2


def test_an_entry_that_ran_out_with_nothing_bought_is_counted(world: World) -> None:
    ran_out = _withdrawn(0x32) | {"event": "rejected", "reason_code": "BROKER_EXPIRED"}
    assert _read(world, [ran_out])["unfilled"] == 1


def test_what_is_not_an_unfilled_entry_is_not_counted(world: World) -> None:
    refused = order_event(
        0x43, "qd-gap_hunter-20261201-0000000000000043", event="rejected", reason_code="BROKER_REJECTED"
    )  # fmt: skip
    evs = [
        _withdrawn(0x40, 1),  # part of it was bought
        _withdrawn(0x41, leg="p0"),  # a stop, not an entry
        _withdrawn(0x42, ts="2026-11-30T15:00:00Z"),  # before the period
        refused,
        *_bought(),
        order_event(9, ENTRY, event="cancel_confirmed", client_order_id=f"{ENTRY}-e1"),  # another order of it filled
    ]
    assert _read(world, evs)["unfilled"] == 0


def test_unfilled_entries_keep_to_the_engine_asked_for(world: World) -> None:
    assert _read(world, [_withdrawn(0x50)])["unfilled"] == 1
    other = world.get("/trades?since=2026-12-01T00:00:00Z&engine=options_clone", "console").json()
    assert other["unfilled"] == 0


def test_the_reads_on_order_events_do_not_grow_with_the_trades(world: World) -> None:
    from sqlalchemy import event

    seen: list[str] = []

    def record(_conn: Any, _cur: Any, statement: str, *_a: Any) -> None:
        if "order_events" in statement:
            seen.append(statement)

    counts = []
    for n in range(1, 5):
        entry, ask = (f"qd-gap_hunter-20261201-{k + n:016x}" for k in (0x100, 0x200))
        evs = [*_bought(entry), _asked(ask, "EXIT_INVENTED"), *_sold(by=ask, entry=entry)]
        assert world.post("/ingest/order_events", [e | {"seq": e["seq"] + n * 100} for e in evs]).status_code == 200
        world.clock.advance(1)
        event.listen(world.engine, "before_cursor_execute", record)
        try:
            got = world.get("/trades?since=2026-12-01T00:00:00Z", "console").json()
        finally:
            event.remove(world.engine, "before_cursor_execute", record)
        assert [t["exit_reason"] for t in got["trades"]] == ["EXIT_INVENTED"] * n
        counts.append(len(seen))
        seen.clear()
    assert counts == [3, 3, 3, 3]  # the trades, the intents that asked for their sells, the unfilled entries
