"""Engine pages through the api, the Access JWKS refresh, and the 09:25 focus freeze with the pre-market keep."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from pathlib import Path
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from pydantic import SecretStr
from quantdesk_core.alerts import Alerts
from quantdesk_core.telegram import TelegramTarget

from quantdesk_api import jobs
from quantdesk_api.app import create_app
from quantdesk_api.config import load_config
from quantdesk_api.focus import focus_frozen, same_apart_from_premarket
from tests.conftest import AUDIENCE, NOW, OWNER_EMAIL, TEAM, World, iso, options_edition

# ---- POST /internal/alerts ----------------------------------------------------------------------------------------

TARGET = TelegramTarget.of(SecretStr("4242:fake-token-for-tests-only_x"), "-1007")  # test values


def with_pager(w: World, tmp_path: Path, fail: bool = False) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if fail:
            raise httpx.ConnectError("down")
        return httpx.Response(200, json={"ok": True})

    alerts = Alerts(tmp_path / "alerts", TARGET, transport=httpx.MockTransport(handler), owner="api")
    object.__setattr__(w.state, "alerts_factory", lambda: alerts)
    return seen


def page(w: World, machine: str = "engine-alerts", **over: Any) -> Any:
    over = {("message" if k == "body" else k): v for k, v in over.items()}
    body = {
        "key": "protect-failed",
        "priority": 5,
        "title": "Engine",
        "message": "protect failed",
        "at": iso(NOW),
        **over,
    }
    return w.post("/internal/alerts", body, machine)


def test_alerts_sanitiser_is_applied_again_server_side(world: World, tmp_path: Path) -> None:
    seen = with_pager(world, tmp_path)
    r = page(world, body="Bought AAPL at $123.45 in acct ABC12345 see https://x.example/y")
    assert r.status_code == 200 and r.json() == {
        "status": "sent",
        "channels": {"pushover": "not_configured", "telegram": "sent"},
    }
    text = seen[0].content.decode()
    for leak in ("AAPL", "123.45", "ABC12345", "https://", "x.example"):
        assert leak not in text, leak


def test_alerts_are_forwarded_to_telegram_with_the_priority_and_a_fixed_title(world: World, tmp_path: Path) -> None:
    seen = with_pager(world, tmp_path)
    assert page(world, priority=4).json()["status"] == "sent"
    sent = json.loads(seen[0].content)  # core's Telegram page: sendMessage with a JSON body
    assert len(seen) == 1 and seen[0].url.host == "api.telegram.org" and seen[0].url.path.endswith("/sendMessage")
    assert sent["chat_id"] == -1007 and sent["text"].startswith("QuantDesk ALERT: Engine\n")


def test_alerts_once_per_key_per_day(world: World, tmp_path: Path) -> None:
    seen = with_pager(world, tmp_path)
    page(world)
    world.clock.advance(1)
    assert page(world).json()["status"] == "suppressed"
    r2 = page(world, key="other-key")
    assert r2.status_code == 200, r2.text
    assert r2.json()["status"] == "sent"
    assert len(seen) == 2


def test_alerts_are_spooled_when_telegram_fails(world: World, tmp_path: Path) -> None:
    with_pager(world, tmp_path, fail=True)
    r = page(world, priority=4)  # a priority-5 page sent on no channel is a 503 (test_alerts_relay.py)
    assert r.status_code == 200
    assert r.json() == {"status": "spooled", "channels": {"pushover": "not_configured", "telegram": "spooled"}}
    # core 0.3.0 spools in a folder per channel
    assert len(list((tmp_path / "alerts" / "spool" / "telegram").glob("*.json"))) == 1


def test_alerts_are_refused_without_the_alerts_scope_and_with_a_bad_body(world: World, tmp_path: Path) -> None:
    seen = with_pager(world, tmp_path)
    for key in ("console", "gateway-1", "routine"):
        assert page(world, machine=key).status_code == 403
        world.clock.advance(1)
    assert world.client.post("/internal/alerts", json={"key": "k1", "priority": 1, "body": "x"}).status_code == 401
    assert page(world, priority=9).status_code == 422 and page(world, extra=1).status_code == 422
    assert seen == []


# ---- JWKS refresh ----------------------------------------------------------------------------------------------------


def keypair(kid: str) -> tuple[bytes, dict[str, Any]]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": kid, "alg": "RS256", "use": "sig"})
    return pem, jwk


def token(w: World, pem: bytes, kid: str) -> str:
    claims = {
        "aud": [AUDIENCE],
        "iss": f"https://{TEAM}",
        "email": OWNER_EMAIL,
        "iat": w.clock.ts - 5,
        "exp": w.clock.ts + 600,
    }
    return jwt.encode(claims, pem, algorithm="RS256", headers={"kid": kid})


def with_url(w: World, fetch: Any) -> TestClient:
    cfg = json.loads(w.runtime.config_path.read_text())
    cfg["access"]["jwks_url"] = f"https://{TEAM}/cdn-cgi/access/certs"
    w.runtime.config_path.write_text(json.dumps(cfg))
    state = dataclasses.replace(w.state, config=load_config(w.runtime.config_path), jwks_fetch=fetch)
    return TestClient(create_app(state), raise_server_exceptions=False)


def test_jwks_owner_routes_survive_an_access_key_rotation(world: World) -> None:
    pem2, jwk2 = keypair("k2")
    old = json.loads(world.state.config.access.jwks_path.read_text())
    served = {"keys": [jwk2]}  # Access has rotated: only the new key is published now
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        return json.dumps(served).encode()

    client = with_url(world, fetch)
    body = {"state": 1, "scope": "root"}
    r = client.post("/control/kill", json=body, headers={"cf-access-jwt-assertion": token(world, pem2, "k2")})
    assert r.status_code == 200 and calls  # a kid miss fetched the new keys, and the kill went through
    assert json.loads(world.state.config.access.jwks_path.read_text()) == served  # the file on disk was replaced
    assert old != served
    # a forged token with an unknown kid still fails, and does not hammer the endpoint
    n = len(calls)
    bad = client.post(
        "/control/kill", json=body, headers={"cf-access-jwt-assertion": token(world, keypair("k3")[0], "k3")}
    )
    assert bad.status_code == 401 and len(calls) <= n + 1


def test_jwks_the_last_good_file_stays_when_a_fetch_fails_or_returns_junk(world: World) -> None:
    path = world.state.config.access.jwks_path
    before = path.read_text()
    for fetch in (
        lambda _u: (_ for _ in ()).throw(httpx.ConnectError("down")),
        lambda _u: b"not json",
        lambda _u: b'{"keys": []}',
    ):
        client = with_url(world, fetch)
        world.clock.advance(31)
        r = client.post("/control/kill", json={"state": 1, "scope": "root"}, headers=world.owner())
        assert r.status_code == 200, r.text  # the old key still verifies
        assert path.read_text() == before
        world.clock.advance(1)
        world.control("kill_clear", {"scope": "root", "reason_code": "TEST_RESET"})


def test_jwks_is_refetched_on_a_timer_and_by_the_job(world: World) -> None:
    _pem2, jwk2 = keypair("k2")
    fetched: list[int] = []

    def fetch(_u: str) -> bytes:
        fetched.append(1)
        return json.dumps({"keys": [jwk2]}).encode()

    with_url(world, fetch)
    state = dataclasses.replace(world.state, config=load_config(world.runtime.config_path), jwks_fetch=fetch)
    assert jobs.run_jwks(state) == 0 and fetched == [1]
    assert json.loads(state.config.access.jwks_path.read_text())["keys"][0]["kid"] == "k2"
    failing = dataclasses.replace(state, jwks_fetch=lambda _u: b"x")
    assert (
        jobs.run_jwks(failing) == 1 and json.loads(state.config.access.jwks_path.read_text())["keys"][0]["kid"] == "k2"
    )


# ---- the 09:25 focus freeze and the pre-market keep -------------------------------------------------------------------


def edition(
    run: str, as_of: dt.datetime, names: tuple[str, ...] = ("AAA", "MMM"), premarket: dt.datetime | None = None
) -> dict[str, Any]:
    doc = options_edition(run, iso(as_of))
    doc["focus"] = {"items": [{"symbol": n, "rank": i + 1, "bias": "breakout"} for i, n in enumerate(names)]}
    if premarket:
        doc["focus"]["premarket"] = {"as_of": iso(premarket), "items": [{"symbol": names[0], "where": "between"}]}
    return doc


def test_focus_freeze_boundary_is_0925_new_york() -> None:
    day = "2026-12-01"
    assert not focus_frozen(day, dt.datetime(2026, 12, 1, 14, 24, 59, tzinfo=dt.UTC))  # 09:24:59 EST
    assert focus_frozen(day, dt.datetime(2026, 12, 1, 14, 25, tzinfo=dt.UTC))
    assert focus_frozen(day, dt.datetime(2026, 12, 2, 5, 0, tzinfo=dt.UTC))  # every day after
    assert not focus_frozen(day, dt.datetime(2026, 11, 30, 20, 0, tzinfo=dt.UTC))  # the evening before
    # in July the same wall clock is four hours from UTC, not five (DST)
    assert focus_frozen("2027-07-01", dt.datetime(2027, 7, 1, 13, 25, tzinfo=dt.UTC))
    assert not focus_frozen("2027-07-01", dt.datetime(2027, 7, 1, 13, 24, tzinfo=dt.UTC))


def test_focus_a_later_edition_does_not_replace_a_frozen_sessions_names(world: World) -> None:
    world.clock.t = dt.datetime(2026, 12, 1, 13, 0, tzinfo=dt.UTC)  # 08:00 NY, before the freeze
    assert (
        world.post("/ingest/options", edition("a", world.clock.t - dt.timedelta(hours=1)), "routine").status_code == 200
    )
    world.clock.advance(60)
    assert (
        world.post("/ingest/options", edition("b", world.clock.t, names=("AAA", "ZZZ")), "routine").status_code == 200
    )  # still open
    world.clock.t = dt.datetime(2026, 12, 1, 14, 26, tzinfo=dt.UTC)  # 09:26 NY: frozen
    r = world.post("/ingest/options", edition("c", world.clock.t, names=("AAA", "QQQ")), "routine")
    assert r.status_code == 409 and r.json()["status"] == "frozen"
    assert [i["symbol"] for i in world.get("/api/focus", "clone").json()["items"]] == ["AAA", "ZZZ"]
    world.clock.advance(60)
    same = edition("d", world.clock.t, names=("AAA", "ZZZ"))  # only run, time and (here) nothing else differs
    assert world.post("/ingest/options", same, "routine").status_code == 200
    world.clock.advance(60)
    assert (
        world.post("/ingest/options", edition("e", world.clock.t, names=("AAA", "QQQ")), "routine").status_code == 409
    )


def test_focus_a_new_session_is_not_frozen_by_the_old_one(world: World) -> None:
    world.clock.t = dt.datetime(2026, 12, 1, 15, 0, tzinfo=dt.UTC)
    assert (
        world.post("/ingest/options", edition("a", world.clock.t - dt.timedelta(minutes=1)), "routine").status_code
        == 200
    )
    world.clock.advance(60)
    nxt = edition("n", world.clock.t)
    nxt["session"] = "2026-12-02"
    assert world.post("/ingest/options", nxt, "routine").status_code == 200


def test_premarket_check_is_kept_and_put_back_on_the_served_edition(world: World) -> None:
    t0 = dt.datetime(2026, 12, 1, 14, 20, tzinfo=dt.UTC)  # 09:20 NY
    world.clock.t = t0
    pm_late = t0 - dt.timedelta(minutes=1)
    assert (
        world.post(
            "/ingest/options", edition("a", t0 - dt.timedelta(minutes=2), premarket=pm_late), "routine"
        ).status_code
        == 200
    )
    world.clock.t = dt.datetime(2026, 12, 1, 14, 30, tzinfo=dt.UTC)  # frozen; a re-run of the evening pick has no check
    world.clock.advance(1)
    again = world.post("/ingest/options", edition("b", world.clock.t), "routine")
    assert again.status_code == 200  # same apart from run, time and pre-market check
    got = world.get("/api/edition/2026-12-01", "clone").json()["edition"]
    assert got["run_id"] == "b" and got["focus"]["premarket"]["as_of"] == iso(pm_late)  # the kept check is back
    # an older check never replaces a newer kept one
    world.clock.advance(1)
    world.post("/ingest/options", edition("c", world.clock.t, premarket=pm_late - dt.timedelta(minutes=5)), "routine")
    assert world.get("/api/edition/2026-12-01", "clone").json()["edition"]["focus"]["premarket"]["as_of"] == iso(
        pm_late
    )


def test_same_apart_from_premarket_ignores_run_time_and_the_check_only() -> None:
    a = edition("a", NOW, premarket=NOW)
    b = {**edition("b", NOW + dt.timedelta(minutes=1)), "run_id": "b"}
    assert same_apart_from_premarket(a, b)
    assert not same_apart_from_premarket(a, edition("a", NOW, names=("AAA", "ZZZ")))


def test_alerts_a_lost_priority_5_page_is_a_503_so_the_engine_fails_closed(world: World, tmp_path: Path) -> None:
    from quantdesk_core.alerts import PageLostError

    class Lost(Alerts):
        def _fire(self, *a: Any, **k: Any) -> bool:  # what the relay calls (core's once_per_day and fire do too)
            raise PageLostError

    alerts = Lost(tmp_path / "alerts", TARGET)
    object.__setattr__(world.state, "alerts_factory", lambda: alerts)
    r = page(world)
    # core's relay client reads `error` on a 503 to tell a loss from a spool (W4)
    assert r.status_code == 503 and r.json()["error"] == "PAGE_LOST"
    assert r.json()["codes"] == ["PAGE_LOST", "PAGE_NOT_SPOOLED"]
