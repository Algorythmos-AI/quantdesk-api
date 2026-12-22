"""The ingest route: size cap, HMAC window, replay, scope, denylist, contract, ahead-of-clock (#723), ordering."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

from quantdesk_core import publish
from sqlalchemy import func, select

from quantdesk_api.denylist import find_denied
from quantdesk_api.models import OrderEvent, RoutineDocument
from tests.conftest import (
    NOW,
    World,
    engine_state,
    gate_doc,
    iso,
    journal,
    options_edition,
    order_event,
    radar_edition,
    research_doc,
    snapshot,
)


def rows(w: World, model: Any) -> int:
    with w.state.session_factory() as s:
        return int(s.execute(select(func.count()).select_from(model)).scalar_one())


# ---- #723: future-dated documents and key scope ------------------------------------------------------------------


def test_pr723_future_dated_options_edition_is_refused_and_not_stored(world: World) -> None:
    ahead = iso(NOW + dt.timedelta(minutes=11))
    r = world.post("/ingest/options", options_edition(as_of=ahead), "routine")
    assert r.status_code == 422 and r.json()["error"] == "AHEAD_OF_CLOCK"
    assert rows(world, RoutineDocument) == 0
    # exactly at the allowance is not ahead, so the true edition is not held up
    assert (
        world.post("/ingest/options", options_edition(as_of=iso(NOW + dt.timedelta(minutes=10))), "routine").status_code
        == 200
    )


def test_pr723_future_dated_edition_cannot_block_true_ones(world: World) -> None:
    """The rule exists so a bad clock cannot refuse every later document as 'older' until real time catches up."""
    assert (
        world.post("/ingest/options", options_edition(as_of=iso(NOW + dt.timedelta(hours=3))), "routine").status_code
        == 422
    )
    assert world.post("/ingest/options", options_edition("run-ok", iso(NOW)), "routine").status_code == 200


def test_pr723_zoneless_as_of_is_ahead_only_beyond_the_widest_zone(world: World) -> None:
    # now is 2026-12-01T15:00Z; UTC+14 has reached 2026-12-02T05:00 wall time, so 04:00 could be real, 06:00 could not
    assert world.post("/ingest/options", options_edition(as_of="2026-12-02T04:00:00"), "routine").status_code == 200
    r = world.post("/ingest/options", options_edition("run-2", "2026-12-02T06:00:00"), "routine")
    assert r.status_code == 422 and r.json()["error"] == "AHEAD_OF_CLOCK"


def test_pr723_future_dated_snapshot_and_event_and_health_are_refused(world: World) -> None:
    from tests.conftest import health_doc, snapshot

    late = iso(NOW + dt.timedelta(seconds=61))
    assert world.post("/ingest/snapshot", snapshot(as_of=late)).json()["error"] == "AHEAD_OF_CLOCK"
    assert world.post("/ingest/order_events", order_event(ts=late)).json()["error"] == "AHEAD_OF_CLOCK"
    assert world.post("/ingest/health", health_doc(ts=late)).json()["error"] == "AHEAD_OF_CLOCK"


def test_pr723_key_scope_limits_each_key_to_its_documents(world: World) -> None:
    # the routine key may send editions, not a snapshot; the gateway key may not send an edition
    assert (
        world.post(
            "/ingest/snapshot", __import__("tests.conftest", fromlist=["snapshot"]).snapshot(), "routine"
        ).status_code
        == 403
    )
    assert world.post("/ingest/options", options_edition(), "gateway-1").status_code == 403
    assert world.post("/ingest/options", options_edition(), "routine").status_code == 200


def test_pr723_a_key_with_no_scope_entry_is_refused(world: World) -> None:
    scopes = {"keys": {k: v for k, v in world.scopes["keys"].items() if k != "routine"}}
    world.runtime.scopes_path.write_text(json.dumps(scopes))
    assert world.post("/ingest/options", options_edition(), "routine").status_code == 403


def test_pr723_unreadable_scopes_refuse_every_machine_call_but_not_the_owner(world: World) -> None:
    world.runtime.scopes_path.write_text("{not json")
    r = world.post("/ingest/options", options_edition(), "routine")
    assert r.status_code == 503 and r.json()["error"] == "SCOPES_UNAVAILABLE"
    assert world.client.get("/control/state", headers=world.owner()).status_code == 200


def test_pr723_health_key_may_only_report_its_own_services(world: World) -> None:
    from tests.conftest import health_doc

    assert world.post("/ingest/health", health_doc("market-data"), "gateway-1").status_code == 403
    assert world.post("/ingest/health", health_doc("market-data"), "mdata").status_code == 200


# ---- the HMAC window and the replay guard -------------------------------------------------------------------------


def test_hmac_window_accepts_300s_and_refuses_301s_either_side(world: World) -> None:
    body = json.dumps(options_edition()).encode()
    for off in (-300, 300):
        r = world.client.post(
            "/ingest/options", content=body, headers=world.sign("routine", body, ts=world.clock.ts + off)
        )
        assert r.status_code != 401, off  # inside the window: authenticated (stored, or answered as a duplicate)
    for off in (-301, 301):
        r = world.client.post(
            "/ingest/options", content=body, headers=world.sign("routine", body, ts=world.clock.ts + off)
        )
        assert r.status_code == 401, off


def test_hmac_every_authentication_failure_is_the_same_401(world: World) -> None:
    body = json.dumps(options_edition()).encode()
    wrong_sig = world.client.post("/ingest/options", content=body, headers=world.sign("routine", body, secret="x" * 48))
    unknown = world.client.post("/ingest/options", content=body, headers=world.sign("nobody", body))
    stale = world.client.post(
        "/ingest/options", content=body, headers=world.sign("routine", body, ts=world.clock.ts - 4000)
    )
    bare = world.client.post("/ingest/options", content=body)
    for r in (wrong_sig, unknown, stale, bare):
        assert r.status_code == 401 and r.json() == {"error": "UNAUTHORIZED", "codes": ["UNAUTHORIZED"]}


def test_hmac_covers_the_body(world: World) -> None:
    body = json.dumps(options_edition()).encode()
    headers = world.sign("routine", body)
    assert world.client.post("/ingest/options", content=body + b" ", headers=headers).status_code == 401


def test_header_names_are_cores_not_productions(world: World) -> None:
    body = json.dumps(options_edition()).encode()
    legacy = {k.replace("x-qd-", "x-wt-"): v for k, v in world.sign("routine", body).items()}
    assert world.client.post("/ingest/options", content=body, headers=legacy).status_code == 401
    assert (publish.TS_HEADER, publish.KEY_HEADER, publish.SIG_HEADER) == (
        "x-qd-timestamp",
        "x-qd-key-id",
        "x-qd-signature",
    )


def test_replay_of_a_captured_post_is_refused(world: World) -> None:
    body = json.dumps(options_edition()).encode()
    headers = world.sign("routine", body)
    assert world.client.post("/ingest/options", content=body, headers=headers).status_code == 200
    again = world.client.post("/ingest/options", content=body, headers=headers)
    assert again.status_code == 401  # same key, time and signature: a replay, not a retry (a retry is re-signed)
    world.clock.advance(2)
    assert (
        world.post("/ingest/options", options_edition(), "routine").status_code == 200
    )  # a re-signed retry: duplicate


def test_replay_guard_forgets_signatures_after_the_window(world: World) -> None:
    from quantdesk_api.models import ReplaySeen

    world.post("/ingest/options", options_edition(), "routine")
    assert rows(world, ReplaySeen) == 1
    world.clock.advance(700)
    world.post("/ingest/options", options_edition("run-9", iso(world.clock.t)), "routine")
    assert rows(world, ReplaySeen) == 1  # the old one was pruned, the new one is there


def test_body_size_cap_is_enforced_while_streaming(world: World) -> None:
    big = b"{" + b" " * 3_500_001 + b"}"
    assert world.client.post("/ingest/options", content=big, headers=world.sign("routine", big)).status_code == 413
    chunks = (b" " * 100_000 for _ in range(40))  # no Content-Length: a chunked body of 4 MB
    r = world.client.post("/ingest/options", content=chunks, headers=world.sign("routine", b""))
    assert r.status_code == 413


# ---- the contract, the denylist, the path ------------------------------------------------------------------------


def test_denylist_refuses_headlines_statements_and_setup_names_at_any_depth() -> None:
    doc = {"a": [{"b": {"headlines": ["x"]}}], "c": {"setup": "x"}, "research": {"hypotheses": [{"statement": "x"}]}}
    hits = find_denied(doc)
    assert "/a/0/b/headlines" in hits and "/c/setup" in hits and "/research/hypotheses/0/statement" in hits
    assert find_denied({"fine": {"values": [1, 2, 3]}}) == []


def test_denylist_applies_on_ingest_and_the_error_names_paths_never_values(world: World) -> None:
    doc = options_edition()
    doc["tickers"] = [{"symbol": "AAA", "setup": "a secret setup name"}]
    r = world.post("/ingest/options", doc, "routine")
    assert r.status_code == 422
    text = json.dumps(r.json())
    assert "key is not allowed to be published" in text and "a secret setup name" not in text
    assert rows(world, RoutineDocument) == 0


def test_denylist_looks_inside_the_raw_json_string_of_an_order_event(world: World) -> None:
    ev = order_event(raw=json.dumps({"headlines": ["x"]}))
    r = world.post("/ingest/order_events", ev)
    assert r.status_code == 422 and rows(world, OrderEvent) == 0


def test_the_body_schema_must_match_the_path(world: World) -> None:
    r = world.post("/ingest/options", radar_edition(), "routine")
    assert r.status_code == 422 and "/schema: const" in r.json()["errors"]
    assert world.post("/ingest/nonsense", {}, "routine").status_code == 404


def test_run_id_and_as_of_must_be_set_for_editions(world: World) -> None:
    for over in ({"run_id": None}, {"as_of": None}, {"as_of": "yesterday-ish"}):
        doc = {**options_edition(), **over}
        assert world.post("/ingest/options", doc, "routine").status_code == 422, over


def test_bad_json_and_contract_violations_are_422_with_paths(world: World) -> None:
    assert world.post("/ingest/options", b"\xff\xfe", "routine").status_code == 422
    r = world.post("/ingest/options", options_edition(tickers="nope"), "routine")
    assert r.status_code == 422 and any("tickers" in e for e in r.json()["errors"])


# ---- ordering ------------------------------------------------------------------------------------------------------


def test_ordering_duplicate_older_and_conflict(world: World) -> None:
    t0 = NOW - dt.timedelta(minutes=30)
    assert world.post("/ingest/options", options_edition("r1", iso(t0)), "routine").status_code == 200
    # a retry of the same run: 200, nothing written
    world.clock.advance(1)
    dup = world.post("/ingest/options", options_edition("r1", iso(t0)), "routine")
    assert dup.status_code == 200 and dup.json()["status"] == "duplicate"
    # an older edition: 409
    assert (
        world.post("/ingest/options", options_edition("r0", iso(t0 - dt.timedelta(minutes=5))), "routine").status_code
        == 409
    )
    # the same instant, another run: not later, so refused
    assert world.post("/ingest/options", options_edition("r2", iso(t0)), "routine").status_code == 409
    # the same run id with other content: a conflict, never an overwrite
    r = world.post("/ingest/options", options_edition("r1", iso(t0), session="2026-12-02"), "routine")
    assert r.status_code == 409 and r.json()["status"] == "conflict"
    # a later one replaces it
    assert (
        world.post("/ingest/options", options_edition("r3", iso(t0 + dt.timedelta(minutes=1))), "routine").status_code
        == 200
    )
    assert rows(world, RoutineDocument) == 2


def test_a_stored_document_that_is_itself_ahead_gives_way_to_a_true_one(world: World) -> None:
    ahead = options_edition("ahead", iso(NOW + dt.timedelta(minutes=9)))
    assert world.post("/ingest/options", ahead, "routine").status_code == 200  # within the allowance when it came
    world.clock.advance(-1200)  # the clock steps back: the stored edition is now beyond the allowance
    r = world.post("/ingest/options", options_edition("true", iso(world.clock.t)), "routine")
    assert r.status_code == 200 and r.json()["superseded_ahead"] is True


def test_every_routine_document_kind_is_stored_and_readable_by_session(world: World) -> None:
    assert world.post("/ingest/radar", radar_edition(), "routine").status_code == 200
    assert world.post("/ingest/journal", journal(), "routine").status_code == 200
    assert world.post("/ingest/options", options_edition(), "routine").status_code == 200
    got = world.get("/api/edition/2026-12-01?kind=radar", "clone")
    assert got.status_code == 200 and got.json()["edition"]["run_id"] == "radar-1"


# ---- order events -------------------------------------------------------------------------------------------------


def test_order_events_are_idempotent_on_engine_intent_seq(world: World) -> None:
    ev = order_event(seq=1)
    assert world.post("/ingest/order_events", ev).json() == {
        "status": "stored",
        "stored": 1,
        "duplicates": 0,
        "conflicts": 0,
    }
    world.clock.advance(1)
    again = world.post("/ingest/order_events", ev)
    assert again.status_code == 200 and again.json()["status"] == "duplicate"
    assert rows(world, OrderEvent) == 1
    # the same key with different content is refused, never replaced
    changed = world.post("/ingest/order_events", order_event(seq=1, event="rejected", reason_code="NO"))
    assert changed.status_code == 409 and changed.json()["conflicts"] == 1
    assert rows(world, OrderEvent) == 1


def test_order_event_batches_store_all_or_none(world: World) -> None:
    world.post("/ingest/order_events", order_event(seq=1))
    batch = [order_event(seq=2), order_event(seq=1, event="rejected", reason_code="NO"), order_event(seq=3)]
    assert world.post("/ingest/order_events", batch).status_code == 409
    assert rows(world, OrderEvent) == 1  # seq 2 and 3 were not stored
    ok = world.post("/ingest/order_events", [order_event(seq=1), order_event(seq=2), order_event(seq=3)])
    assert ok.status_code == 200 and ok.json()["stored"] == 2 and ok.json()["duplicates"] == 1
    assert world.post("/ingest/order_events", []).status_code == 422


def test_order_events_for_an_unknown_account_or_engine_are_refused(world: World) -> None:
    assert world.post("/ingest/order_events", order_event(engine="mystery_bot")).json()["error"] == "UNKNOWN_ENGINE"
    assert (
        world.post("/ingest/order_events", order_event(account_ref="other-acct")).json()["error"]
        == "UNKNOWN_ACCOUNT_REF"
    )


# ---- research reports and disarm ----------------------------------------------------------------------------------


def test_research_reports_are_history_and_served_by_kind(world: World) -> None:
    for i, (kind, route) in enumerate(
        (("tca", "/tca"), ("drift", "/drift"), ("attribution", "/attribution"), ("replay_parity", "/replay"))
    ):
        world.clock.advance(1)
        assert world.post("/ingest/research", research_doc(kind), "research").status_code == 200, kind
        world.clock.advance(1)
        again = world.post("/ingest/research", research_doc(kind), "research")
        assert again.json()["status"] == "duplicate", kind
        older = research_doc(kind, as_of=iso(NOW - dt.timedelta(days=1)))
        world.clock.advance(1)
        assert world.post("/ingest/research", older, "research").status_code == 200  # history, not a replacement
        got = world.get(route, "console").json()
        assert got["reports"] and len(got["reports"]) == 2 and all(r["kind"] == kind for r in got["reports"]), i
    world.clock.advance(1)
    assert world.post("/ingest/research", gate_doc(), "research").status_code == 200
    gates = world.get("/gates?engine=gap_hunter", "console").json()
    assert gates["kind"] == "gate" and len(gates["reports"]) == 1
    assert world.get("/gates", "clone").status_code == 403  # read scopes apply to the new routes too


def test_research_report_must_match_one_of_the_two_contracts(world: World) -> None:
    bad = {**research_doc("tca"), "days": [{"note": "free text"}]}
    assert world.post("/ingest/research", bad, "research").status_code == 422
    assert world.post("/ingest/research", {**gate_doc(), "kind": "tca"}, "research").status_code == 422
    assert (
        world.post("/ingest/research", {**research_doc("tca"), "engine": "mystery_bot"}, "research").status_code == 422
    )


def test_research_schema_carries_the_new_fields() -> None:
    from quantdesk_api import contracts

    text = (Path(contracts.__file__).parent / "schemas" / "report.schema.json").read_text()
    assert all(k in text for k in ("excused", "decision_change_counts", "registered_decision_changes"))


def test_replay_guard_is_keyed_on_the_parsed_second(world: World) -> None:
    body = json.dumps(options_edition()).encode()
    headers = world.sign("routine", body)
    assert world.client.post("/ingest/options", content=body, headers=headers).status_code == 200
    # the same second with a leading zero is the same request, not a new one (core refuses it too once tightened)
    padded = {**headers, "x-qd-timestamp": "0" + headers["x-qd-timestamp"]}
    assert world.client.post("/ingest/options", content=body, headers=padded).status_code == 401


def test_cancel_refused_events_are_accepted(world: World) -> None:
    assert (
        world.post("/ingest/order_events", order_event(1, event="cancel_refused", reason_code="TOO_LATE")).status_code
        == 200
    )


def test_arm_records_cannot_arrive_through_ingest_but_a_service_disarm_can(world: World) -> None:
    arm = {
        "schema": "quantdesk/control@1", "type": "arm", "account_ref": "live-main", "env": "live",
        "budgets": [{"engine": "gap_hunter", "usd": 1}], "per_trade_max_loss_usd": 1, "per_day_max_loss_usd": 1,
        "per_week_max_loss_usd": 1, "max_positions": 1, "max_gross_usd": 1, "issued_at": iso(NOW),
        "expires_at": iso(NOW + dt.timedelta(hours=1)), "actor": "gateway",
    }  # fmt: skip
    r = world.post("/ingest/disarm", arm)
    assert r.status_code == 422 and "/type: const" in r.json()["errors"]
    disarm = {
        "schema": "quantdesk/control@1",
        "type": "disarm",
        "account_ref": "live-main",
        "reason_code": "LATCH",
        "actor": "gateway",
        "ts": iso(NOW),
    }
    assert world.post("/ingest/disarm", disarm).status_code == 200
    state = world.get("/control/state", "gateway-1").json()
    assert state["arms"][0]["armed"] is False and state["arms"][0]["record"]["reason_code"] == "LATCH"


def test_a_document_nested_thousands_deep_is_a_422_not_a_crash(world: World) -> None:
    deep = b"[" * 20000 + b"]" * 20000
    r = world.post("/ingest/options", deep, "routine")
    assert r.status_code == 422 and r.json()["error"] == "BAD_JSON"
    nested = b'{"schema":"stocksdelta/options","a":' + b"[" * 900 + b"]" * 900 + b"}"
    assert world.post("/ingest/options", nested, "routine").status_code == 422


def test_the_gateways_own_order_events_are_stored_though_it_is_no_engine_of_the_config(world: World) -> None:
    """The gateway closes a delivered position under the engine name `execution`. Refused, that event would hold every
    later order event at the publisher, which never passes over an unknown-engine refusal."""
    assert "execution" not in world.state.config.engines
    own = order_event(intent="qd-execution-20261201-0123456789abcdef", engine="execution")
    assert world.post("/ingest/order_events", own).json()["stored"] == 1
    assert world.post("/ingest/order_events", order_event(seq=2)).status_code == 200  # the feed goes on behind it
    got = world.get("/orders?engine=execution").json()["events"]
    assert [e["event"]["engine"] for e in got] == ["execution"]
    snap = snapshot(engines=[engine_state("execution")])  # still no engine for a snapshot row
    assert world.post("/ingest/snapshot", snap).json()["error"] == "UNKNOWN_ENGINE"
