"""The console's desk reads: /readiness, /calendar, /deliveries, /decisions, and the snapshot's new optional fields
stored and served (core 0.2.0)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from tests.conftest import World, engine_state, order_event, snapshot

READINESS: dict[str, Any] = {
    "schema": "quantdesk/readiness@1",
    "as_of": "2026-12-05",
    "capital_usd": 500,
    "first_engine": "options_clone",
    "phases": [
        {
            "id": "P2",
            "name": "Market data",
            "status": "not_started",
            "owner": "agents",
            "next": "Call the quote routes from inside the network.",
            "evidence": None,
            "date": None,
        }
    ],
    "checklist": [
        {
            "id": "reconcile_dry_run",
            "item": "End-of-day reconciliation green on a dry run.",
            "status": "open",
            "owner": "owner",
            "next": "Fund the account first.",
            "evidence": None,
            "date": None,
        }
    ],
}


# ---- scopes -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/readiness", "/calendar", "/deliveries", "/decisions?engine=options_clone"])
def test_every_desk_read_needs_its_own_scope(world: World, path: str) -> None:
    r = world.get(path, "clone")  # the clone's key reads focus and edition only
    assert r.status_code == 403 and r.json()["error"] == "KEY_SCOPE"


def test_the_example_scopes_give_the_console_every_desk_read() -> None:
    from pathlib import Path

    from quantdesk_api.scopes import parse_scopes

    raw = (Path(__file__).resolve().parents[2] / "config" / "scopes.example.json").read_text()
    sc = parse_scopes(raw)
    assert sc.ok
    assert {"readiness", "calendar", "deliveries", "decisions"} <= sc.keys["console"].read


# ---- readiness ----------------------------------------------------------------------------------------------------


def test_readiness_absent_is_404_no_readiness(world: World) -> None:
    r = world.get("/readiness")
    assert r.status_code == 404 and r.json()["error"] == "NO_READINESS"


def test_readiness_is_served_as_the_owner_wrote_it(world: World) -> None:
    world.runtime.readiness_path.write_text(json.dumps(READINESS))
    r = world.get("/readiness")
    assert r.status_code == 200 and r.json() == READINESS
    assert world.client.get("/readiness", headers=world.owner()).status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        b"{not json",
        json.dumps({**READINESS, "schema": "quantdesk/readiness@2"}).encode(),
        json.dumps({**READINESS, "phases": [{**READINESS["phases"][0], "status": "blocked"}]}).encode(),
        json.dumps({**READINESS, "extra": 1}).encode(),
        json.dumps({**READINESS, "as_of": "2026-12-05\n"}).encode(),
    ],
)
def test_a_readiness_file_that_does_not_fit_is_503_never_served_in_part(world: World, body: bytes) -> None:
    world.runtime.readiness_path.write_bytes(body)
    r = world.get("/readiness")
    assert r.status_code == 503 and r.json()["error"] == "READINESS_INVALID"
    assert "blocked" not in r.text  # paths and keywords only, never values


# ---- calendar -----------------------------------------------------------------------------------------------------


def _md(world: World, handler: Any) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def h(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        out: httpx.Response = handler(req)
        return out

    object.__setattr__(world.state, "calendar_transport", httpx.MockTransport(h))
    return seen


MD_BODY: dict[str, Any] = {
    "covers": {"start": "2026-11-20", "end": "2028-01-04"},
    "fetched_at": "2026-11-30T10:00:00+00:00",
    "sessions": [
        {
            "date": "2026-12-24",
            "open": "2026-12-24T09:30:00-05:00",
            "close": "2026-12-24T13:00:00-05:00",
            "half_day": True,
        },
        {
            "date": "2026-12-26",
            "open": "2026-12-26T09:30:00-05:00",
            "close": "2026-12-26T16:00:00-05:00",
            "half_day": False,
        },
    ],
}


def test_calendar_relays_market_data_with_every_date_and_closed_days_null(world: World) -> None:
    seen = _md(world, lambda _r: httpx.Response(200, json=MD_BODY))
    r = world.get("/calendar?from=2026-12-24&to=2026-12-26")
    assert r.status_code == 200
    body = r.json()
    assert body["schema"] == "quantdesk/calendar@1" and body["as_of"] == MD_BODY["fetched_at"]
    assert [(d["date"], d["open"] is None, d["half_day"]) for d in body["days"]] == [
        ("2026-12-24", False, True),
        ("2026-12-25", True, False),
        ("2026-12-26", False, False),
    ]
    (req,) = seen
    assert str(req.url) == "http://market-data:8081/calendar?start=2026-12-24&end=2026-12-26"
    assert not {"x-qd-key-id", "x-qd-signature", "authorization"} & set(req.headers.keys())


def test_calendar_defaults_to_today_in_new_york_and_14_days(world: World) -> None:
    seen = _md(world, lambda _r: httpx.Response(200, json=MD_BODY))
    body = world.get("/calendar").json()
    assert body["from"] == "2026-12-01" and body["to"] == "2026-12-15" and len(body["days"]) == 15
    assert seen[0].url.params["start"] == "2026-12-01"


@pytest.mark.parametrize(
    ("upstream", "code"),
    [
        (
            httpx.Response(503, json={"error": {"codes": ["CALENDAR_UNAVAILABLE"], "detail": "CALENDAR_NO_SOURCE"}}),
            "CALENDAR_UNAVAILABLE",
        ),
        (
            httpx.Response(503, json={"error": {"codes": ["CALENDAR_NOT_COVERED"], "detail": ""}}),
            "CALENDAR_NOT_COVERED",
        ),
        (httpx.Response(503, text="<html>"), "CALENDAR_UNAVAILABLE"),
        (httpx.Response(500, json={}), "CALENDAR_UNAVAILABLE"),
        (httpx.Response(200, json={"sessions": []}), "CALENDAR_UNAVAILABLE"),
        (
            httpx.Response(200, json={**MD_BODY, "covers": {"start": "2026-12-25", "end": "2027-01-01"}}),
            "CALENDAR_NOT_COVERED",
        ),
        (
            httpx.Response(200, json={**MD_BODY, "sessions": [{**MD_BODY["sessions"][0], "open": "09:30"}]}),
            "CALENDAR_UNAVAILABLE",
        ),
    ],
)
def test_calendar_failures_are_503_with_market_datas_own_code(
    world: World, upstream: httpx.Response, code: str
) -> None:
    _md(world, lambda _r: upstream)
    r = world.get("/calendar?from=2026-12-24&to=2026-12-26")
    assert r.status_code == 503 and r.json()["error"] == code


def test_calendar_passthrough_keeps_the_detail_code(world: World) -> None:
    _md(
        world,
        lambda _r: httpx.Response(
            503, json={"error": {"codes": ["CALENDAR_UNAVAILABLE"], "detail": "CALENDAR_NO_SOURCE"}}
        ),
    )
    assert world.get("/calendar").json()["codes"] == ["CALENDAR_UNAVAILABLE", "CALENDAR_NO_SOURCE"]


def test_calendar_unreachable_market_data_is_503(world: World) -> None:
    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=req)

    _md(world, boom)
    r = world.get("/calendar")
    assert r.status_code == 503 and r.json()["codes"] == ["CALENDAR_UNAVAILABLE", "MARKET_DATA_UNREACHABLE"]


@pytest.mark.parametrize(
    "q", ["from=2026-12-24&to=2026-12-01", "from=2026-1-01", "from=2026-12-01&to=2028-12-01", "from=2026-02-30"]
)
def test_calendar_bad_ranges_are_422_before_any_call(world: World, q: str) -> None:
    seen = _md(world, lambda _r: httpx.Response(200, json=MD_BODY))
    assert world.get(f"/calendar?{q}").status_code == 422 and seen == []


# ---- the snapshot's new fields and /deliveries --------------------------------------------------------------------

DELIVERY = {
    "id": "dlv-20261130-0001",
    "symbol_ref_only": False,
    "qty": 100,
    "kind": "exercise",
    "date": "2026-11-30",
    "closed": False,
}


def _feed_snapshot() -> dict[str, Any]:
    st = engine_state("options_clone", entries_off_codes=["ENTITLEMENT_LOST"], disarmed_codes=[])
    st["positions"][0].update(mark_price=11.25, mark_at="2026-12-01T14:59:58Z")
    return {**snapshot(engines=[st]), "gross_usd": 10.5, "broker_position_count": 2, "deliveries": [DELIVERY]}


def test_new_snapshot_fields_are_stored_and_served(world: World) -> None:
    assert world.post("/ingest/snapshot", _feed_snapshot()).status_code == 200
    (snap,) = world.get("/snapshot/options_clone").json()["snapshots"]
    assert snap["state"]["entries_off_codes"] == ["ENTITLEMENT_LOST"]
    assert snap["state"]["positions"][0]["mark_price"] == 11.25
    assert snap["account"] == {"gross_usd": 10.5, "broker_position_count": 2}
    (pos,) = world.get("/positions").json()["positions"]
    assert pos["mark_at"] == "2026-12-01T14:59:58Z"
    d = world.get("/deliveries").json()
    assert d["deliveries"] == [{**DELIVERY, "account_ref": "live-main"}]
    assert d["sources"][0]["reported"] is True and d["sources"][0]["stale"] is False


def test_a_v010_snapshot_is_still_accepted_and_says_its_fields_were_not_reported(world: World) -> None:
    assert world.post("/ingest/snapshot", snapshot()).status_code == 200
    (snap,) = world.get("/snapshot/gap_hunter").json()["snapshots"]
    assert snap["account"] == {"gross_usd": None, "broker_position_count": None}
    d = world.get("/deliveries").json()
    assert d["deliveries"] == [] and d["sources"][0]["reported"] is False


def test_deliveries_with_no_snapshot_is_404(world: World) -> None:
    r = world.get("/deliveries")
    assert r.status_code == 404 and r.json()["error"] == "NO_SNAPSHOT"


def test_a_delivery_with_a_symbol_is_refused_at_ingest(world: World) -> None:
    doc = {**_feed_snapshot(), "deliveries": [{**DELIVERY, "symbol": "AAA"}]}
    assert world.post("/ingest/snapshot", doc).status_code == 422


# ---- decisions ----------------------------------------------------------------------------------------------------

DAY = "20261201"


def _intent(n: int, kind: str = "entry") -> str:
    return f"qd-options_clone-{DAY}-{n:016x}"


def _post(world: World, **ev: Any) -> None:
    world.clock.advance(1)
    r = world.post("/ingest/order_events", order_event(engine="options_clone", **ev))
    assert r.status_code == 200, r.text


def test_decisions_count_intents_accepted_filled_and_refusals_by_code(world: World) -> None:
    a, b, c, d = _intent(1), _intent(2), _intent(3), _intent(4)
    for i, kind in ((a, "entry"), (b, "entry"), (c, "entry"), (d, "exit")):
        _post(world, intent=i, seq=1, event="intent_received", client_order_id=None, raw=json.dumps({"kind": kind}))
    _post(world, intent=a, seq=2, event="sent", client_order_id=f"{a}-e0")
    _post(world, intent=a, seq=3, event="fill", client_order_id=f"{a}-e0", qty_filled=1, avg_price=1.2)
    _post(world, intent=b, seq=2, event="rejected", client_order_id=None, reason_code="SIZE_ZERO")
    _post(world, intent=c, seq=2, event="rejected", client_order_id=None, reason_code="SIZE_ZERO")
    _post(world, intent=d, seq=2, event="sent", client_order_id=f"{d}-x0")
    # another day and another engine are not counted
    _post(
        world, intent="qd-options_clone-20261130-00000000000000aa", seq=1, event="intent_received", client_order_id=None
    )
    _post(world, intent=f"qd-gap_hunter-{DAY}-00000000000000bb", seq=1, event="intent_received", client_order_id=None)
    r = world.get("/decisions?engine=options_clone&day=2026-12-01")
    assert r.status_code == 200
    assert r.json() == {
        "engine": "options_clone",
        "day": "2026-12-01",
        "source": "order_events",
        "intents": 4,
        "entries": 3,
        "accepted": 2,
        "filled": 1,
        "refused": 2,
        "refused_by_code": {"SIZE_ZERO": 2},
        "candidates": "not in snapshot",
        "signals": "not in snapshot",
    }


def test_decisions_default_to_today_and_an_empty_day_is_zeros(world: World) -> None:
    body = world.get("/decisions?engine=options_clone").json()
    assert body["day"] == "2026-12-01" and body["intents"] == 0 and body["refused_by_code"] == {}


@pytest.mark.parametrize(
    ("q", "status"), [("engine=nobody", 404), ("engine=options_clone&day=2026-13-01", 422), ("", 422)]
)
def test_decisions_bad_input(world: World, q: str, status: int) -> None:
    assert world.get(f"/decisions?{q}").status_code == status
