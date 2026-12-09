"""The request id on every response and log line, `GET /metrics`, and the clock fields of `/health`."""

from __future__ import annotations

import datetime as dt
import io
import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from quantdesk_api import logs
from quantdesk_api.metrics import BUCKETS_MS, Metrics
from tests.conftest import NOW, World, engine_state, health_doc, iso, options_edition, snapshot

RID = "x-qd-request-id"
MINTED = re.compile(r"[0-9a-f]{32}")


@contextmanager
def captured() -> Iterator[io.StringIO]:
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(logs.JsonFormatter())
    log = logging.getLogger(logs.LOGGER_NAME)
    log.addHandler(h)
    log.setLevel(logging.INFO)
    try:
        yield buf
    finally:
        log.removeHandler(h)


def lines(buf: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(x) for x in buf.getvalue().splitlines()]


# ---- request id ----------------------------------------------------------------------------------------------------


def test_every_response_carries_a_request_id_minted_when_the_caller_sent_none(world: World) -> None:
    seen = set()
    for r in (
        world.client.get("/livez"),
        world.client.get("/health"),  # 401
        world.client.get("/no/such/route"),  # 404
        world.get("/orders?limit=0", "console"),  # 422
        world.get("/api/focus", "clone"),  # 404 from the handler
        world.client.post("/control/kill", content=b"{", headers=world.owner()),  # 422 on an owner route
    ):
        assert MINTED.fullmatch(r.headers[RID]), r.status_code
        seen.add(r.headers[RID])
    assert len(seen) == 6  # a new one each time


def test_a_callers_request_id_is_echoed_only_when_it_is_a_plain_token(world: World) -> None:
    for good in ("abcd1234", "clone-20261201.run_7", "A" * 64):
        assert world.client.get("/livez", headers={RID: good}).headers[RID] == good
    for bad in ("short", "A" * 65, "has space in it", "semi;colon;here", "new%0Aline", '"quoted-token"', ""):
        got = world.client.get("/livez", headers={RID: bad}).headers[RID]
        assert got != bad and MINTED.fullmatch(got), bad


def test_the_request_id_is_on_every_log_line_of_its_request_and_on_none_outside_one(world: World) -> None:
    with captured() as buf:
        r = world.get("/orders", "clone")  # refused in the worker thread: two lines, one id
        assert r.status_code == 403
        other = world.client.get("/livez", headers={RID: "caller-chose-this"})
        logs.log_event("job", outcome="outside_any_request")
    out = lines(buf)
    first = [x for x in out if x.get("request_id") == r.headers[RID]]
    assert {x["event"] for x in first} == {"auth", "request"} and len(first) == 2
    second = [x for x in out if x.get("request_id") == "caller-chose-this"]
    assert [x["event"] for x in second] == ["request"] and other.status_code == 200
    assert "request_id" not in next(x for x in out if x["event"] == "job")


# ---- /metrics ------------------------------------------------------------------------------------------------------


def test_metrics_is_for_machine_keys_with_the_scope_and_never_the_owner(world: World) -> None:
    assert world.client.get("/metrics").status_code == 401
    assert world.client.get("/metrics", headers=world.owner()).status_code == 401  # the owner's token is no entry
    assert world.get("/metrics", "clone").status_code == 403  # a key without the read
    assert world.get("/metrics", "clone").json()["error"] == "KEY_SCOPE"
    assert world.client.get("/metrics", headers=world.sign("console", b"GET /health")).status_code == 401
    ok = world.get("/metrics", "console")
    assert ok.status_code == 200 and ok.json()["schema"] == "quantdesk-api/metrics@1"
    assert ok.headers["cache-control"] == "no-store"


def test_metrics_count_requests_by_route_template_and_time_them_in_buckets(world: World) -> None:
    world.post("/ingest/options", options_edition(), "routine")
    world.post("/ingest/snapshot", snapshot(engines=[engine_state("gap_hunter"), engine_state("options_clone")]))
    for engine in ("gap_hunter", "options_clone", "gap_hunter"):
        assert world.get(f"/snapshot/{engine}", "console").status_code == 200
    assert world.get("/snapshot/nothing_here", "console").status_code == 404
    world.client.get("/made/up/path-with-a-secret-looking-thing")
    world.client.get("/another/unknown?x=1")
    world.client.request("BREW", "/livez")
    m = world.get("/metrics", "console").json()
    counts = {(r["method"], r["route"], r["status"]): r["count"] for r in m["requests"]}
    assert counts[("GET", "/snapshot/{engine}", 200)] == 3 and counts[("GET", "/snapshot/{engine}", 404)] == 1
    assert counts[("POST", "/ingest/{doc}", 200)] == 2
    assert counts[("GET", "unmatched", 404)] == 2  # whatever was asked for, one label
    assert counts[("OTHER", "/livez", 405)] == 1 or counts[("OTHER", "unmatched", 405)] == 1
    text = json.dumps(m)
    assert "nothing_here" not in text and "made/up" not in text and "x=1" not in text  # no path, no query
    assert m["latency_ms"]["buckets"] == list(BUCKETS_MS)
    timed = {(r["method"], r["route"]): r for r in m["latency_ms"]["routes"]}
    snap = timed[("GET", "/snapshot/{engine}")]
    assert snap["count"] == 4 and sum(snap["counts"]) == 4 and len(snap["counts"]) == len(BUCKETS_MS) + 1
    assert snap["sum_ms"] >= 0
    again = world.get("/metrics", "console").json()  # the read of the metrics is itself counted, after it finished
    assert {(r["method"], r["route"], r["status"]): r["count"] for r in again["requests"]}[
        ("GET", "/metrics", 200)
    ] == 1


def test_metrics_report_heartbeat_and_snapshot_ages_the_pool_and_the_stream(world: World) -> None:
    sent = iso(NOW - dt.timedelta(seconds=2))  # stamped two seconds before the api received it
    assert world.post("/ingest/health", health_doc("execution", sent)).status_code == 200
    assert world.post("/ingest/health", health_doc("market-data"), "mdata").status_code == 200
    world.post("/ingest/snapshot", snapshot(engines=[engine_state("gap_hunter")]))
    world.clock.advance(12.5)
    m = world.get("/metrics", "console").json()
    assert m["now"] == iso_utc_text(world) and m["uptime_s"] == 12.5 and m["started_at"] < m["now"]
    beats = {b["service"]: b for b in m["heartbeats"]}
    assert beats["execution"]["age_s"] == 12.5 and beats["execution"]["clock_skew_s"] == 2.0
    assert beats["market-data"]["age_s"] == 12.5 and beats["market-data"]["clock_skew_s"] == 0.0
    assert m["snapshots"] == [
        {
            "engine": "gap_hunter",
            "account_ref": "live-main",
            "age_s": 12.5,
            "received_at": m["snapshots"][0]["received_at"],
        }
    ]
    assert m["sse"] == {"subscribers": 0, "polling": False, "polls": 0}
    assert set(m["db_pool"]) == {"size", "checked_out", "checked_in", "overflow"}
    assert all(v is None or isinstance(v, int) for v in m["db_pool"].values())
    assert m["db_pool"]["checked_out"] in (None, 1)  # this very read holds one connection


def iso_utc_text(w: World) -> str:
    from quantdesk_api.timeutil import iso_utc

    return iso_utc(w.clock.t)


def test_metrics_histogram_edges_and_the_stream_is_counted_but_not_timed() -> None:
    m = Metrics()
    for ms in (0.0, 5.0, 5.01, 5000.0, 5000.1, 60_000.0):
        m.observe("GET", "/orders", 200, ms)
    m.observe("GET", "/sse", 200, 3_600_000.0)
    m.observe("get", None, 404, 1.0)
    (row,) = [r for r in m.latency() if r["route"] == "/orders"]
    assert row["counts"] == [2, 1, 0, 0, 0, 0, 0, 0, 0, 1, 2] and row["count"] == 6
    assert [r["route"] for r in m.latency()] == ["/orders", "unmatched"]  # no timing row for the stream
    counts = {(r["method"], r["route"]): r["count"] for r in m.requests()}
    assert counts == {("GET", "/orders"): 6, ("GET", "/sse"): 1, ("OTHER", "unmatched"): 1}


# ---- /health: the api's own clock ----------------------------------------------------------------------------------


def test_health_reports_the_apis_clock_and_each_services_skew(world: World) -> None:
    world.post("/ingest/health", health_doc("execution", iso(NOW - dt.timedelta(seconds=3))))
    world.post("/ingest/health", health_doc("market-data", iso(NOW + dt.timedelta(seconds=1))), "mdata")
    world.clock.advance(0.25)
    body = world.get("/health", "console").json()
    assert body["now"] == iso_utc_text(world) == body["as_of"] and body["now"].endswith(".250000+00:00")
    by = {s["service"]: s for s in body["services"]}
    assert by["execution"]["clock_skew_s"] == 3.0  # received three seconds after the sender's stamp
    assert by["market-data"]["clock_skew_s"] == -1.0  # the sender's clock is ahead
    fresh = world.get("/health", "console").json()
    assert {k for s in fresh["services"] for k in s} >= {
        "service",
        "status",
        "code",
        "age_s",
        "version",
    }  # nothing removed


def test_health_skew_keeps_the_millisecond_and_reads_a_nine_digit_stamp(world: World) -> None:
    stamp = (NOW - dt.timedelta(milliseconds=137)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "000Z"  # nine digits, allowed
    assert world.post("/ingest/health", health_doc("execution", stamp)).status_code == 200
    late = (NOW - dt.timedelta(microseconds=1_500)).astimezone(dt.UTC).isoformat()
    assert world.post("/ingest/health", health_doc("market-data", late), "mdata").status_code == 200
    by = {s["service"]: s for s in world.get("/health", "console").json()["services"]}
    assert by["execution"]["clock_skew_s"] == 0.137
    assert by["market-data"]["clock_skew_s"] == 0.002  # 1.5 ms, to the millisecond


def skews(w: World) -> dict[str, Any]:
    return {s["service"]: s for s in w.get("/health", "console").json()["services"]}


def test_health_answers_both_warning_bounds(world: World) -> None:
    body = world.get("/health", "console").json()
    assert body["clock_skew_warn_s"] == 0.5  # the sender's clock ahead: delay cannot cause it
    assert body["clock_skew_warn_behind_s"] == 10.0  # the sender's clock behind: delay can, up to the retry waits


def test_health_flags_a_sender_ahead_by_over_half_a_second_without_changing_a_status(world: World) -> None:
    world.post("/ingest/health", health_doc("execution", iso(NOW + dt.timedelta(milliseconds=501))))
    world.post("/ingest/health", health_doc("market-data", iso(NOW + dt.timedelta(milliseconds=500))), "mdata")
    by = skews(world)
    assert by["execution"]["clock_skew_s"] == -0.501 and by["execution"]["clock_skew_warn"] is True
    assert by["market-data"]["clock_skew_s"] == -0.5 and by["market-data"]["clock_skew_warn"] is False  # on the line
    assert by["execution"]["status"] == by["market-data"]["status"] == "ok"  # a flag, never a status


def test_health_does_not_flag_a_late_beat_that_delay_or_retries_explain(world: World) -> None:
    world.post("/ingest/health", health_doc("execution", iso(NOW - dt.timedelta(milliseconds=600))))
    world.post("/ingest/health", health_doc("market-data", iso(NOW - dt.timedelta(seconds=6))), "mdata")  # 2 s + 4 s
    by = skews(world)
    assert by["execution"]["clock_skew_s"] == 0.6 and by["execution"]["clock_skew_warn"] is False
    assert by["market-data"]["clock_skew_s"] == 6.0 and by["market-data"]["clock_skew_warn"] is False


def test_health_flags_a_sender_behind_by_more_than_any_retry_explains(world: World) -> None:
    world.post("/ingest/health", health_doc("execution", iso(NOW - dt.timedelta(milliseconds=10_001))))
    world.post("/ingest/health", health_doc("market-data", iso(NOW - dt.timedelta(seconds=10))), "mdata")
    by = skews(world)
    assert by["execution"]["clock_skew_s"] == 10.001 and by["execution"]["clock_skew_warn"] is True
    assert by["market-data"]["clock_skew_s"] == 10.0 and by["market-data"]["clock_skew_warn"] is False  # on the line
    assert by["execution"]["status"] == "ok"


def test_health_a_down_service_never_carries_the_warning_but_keeps_its_skew(world: World) -> None:
    world.post("/ingest/health", health_doc("execution", iso(NOW + dt.timedelta(seconds=1))))
    world.post(
        "/ingest/health", health_doc("market-data", iso(NOW + dt.timedelta(seconds=1)), digest="0" * 64), "mdata"
    )
    by = skews(world)
    assert by["execution"]["clock_skew_warn"] is True  # fresh: the flag stands
    assert by["market-data"]["code"] == "CONTRACT_MISMATCH" and by["market-data"]["clock_skew_warn"] is False
    assert by["market-data"]["clock_skew_s"] == -1.0
    world.clock.advance(61)  # past stale_after_s=60
    by = skews(world)
    assert by["execution"]["code"] == "STALE" and by["execution"]["status"] == "down"
    assert by["execution"]["clock_skew_s"] == -1.0 and by["execution"]["clock_skew_warn"] is False


def test_health_a_service_that_says_it_is_down_carries_no_warning(world: World) -> None:
    world.post("/ingest/health", health_doc("execution", iso(NOW - dt.timedelta(seconds=11)), status="down"))
    by = skews(world)
    assert by["execution"]["status"] == "down" and by["execution"]["code"] == "BROKER_DOWN"
    assert by["execution"]["clock_skew_s"] == 11.0 and by["execution"]["clock_skew_warn"] is False


def test_health_a_service_that_never_reported_has_no_skew_keys(world: World) -> None:
    by = skews(world)
    assert by["execution"]["code"] == "NEVER_REPORTED"
    assert "clock_skew_s" not in by["execution"] and "clock_skew_warn" not in by["execution"]
