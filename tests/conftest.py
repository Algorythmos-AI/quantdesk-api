"""Test-wide rules and the one fixture that builds a whole api.

* No network, ever: any socket connect or DNS lookup fails the test that tried it. The exception is a test marked
  `postgres` (it talks to a Postgres container on this machine), which may connect to loopback addresses only.
* Every test that needs the api gets a fresh database built by `alembic upgrade head` (never `create_all`), its own
  folders for secrets, config, scopes, JWKS, control and data, and a clock it moves by hand.
* Secrets, keys and codes are generated per test run. Nothing here is a real credential.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import os
import secrets as pysecrets
import socket
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from pydantic import SecretStr
from quantdesk_core import publish
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine

from quantdesk_api import audit, contracts, control, totp
from quantdesk_api.app import create_app
from quantdesk_api.config import Runtime, load_config
from quantdesk_api.db import make_sessionmaker
from quantdesk_api.migrate import upgrade
from quantdesk_api.state import AppState

NOW = dt.datetime(2026, 12, 1, 15, 0, 0, tzinfo=dt.UTC)  # a Tuesday, 10:00 in New York
OWNER_EMAIL = "owner@example.com"
AUDIENCE = "a" * 32
TEAM = "testteam.cloudflareaccess.com"
LOOPBACK = {"127.0.0.1", "::1", "localhost"}


class NetworkBlockedError(RuntimeError):
    pass


def _blocked(*_a: Any, **_k: Any) -> Any:
    raise NetworkBlockedError("network access is blocked in tests")


def _local(address: Any) -> bool:
    """A loopback host, or a Unix socket path (the Docker client's way to the daemon)."""
    if isinstance(address, str | bytes):
        return True
    return bool(address) and address[0] in LOOPBACK


@pytest.fixture(autouse=True)
def _no_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every other test: any connect or DNS lookup fails. A `postgres` test may reach this machine only."""
    allow_local = request.node.get_closest_marker("postgres") is not None
    real_connect, real_connect_ex, real_getaddrinfo = (
        socket.socket.connect,
        socket.socket.connect_ex,
        socket.getaddrinfo,
    )

    def connect(self: socket.socket, address: Any) -> Any:
        return real_connect(self, address) if allow_local and _local(address) else _blocked()

    def connect_ex(self: socket.socket, address: Any) -> Any:
        return real_connect_ex(self, address) if allow_local and _local(address) else _blocked()

    def getaddrinfo(host: Any, *a: Any, **k: Any) -> Any:
        return real_getaddrinfo(host, *a, **k) if allow_local and host in LOOPBACK else _blocked()

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    if not allow_local:
        monkeypatch.setattr(socket, "create_connection", _blocked)
    yield


class Clock:
    def __init__(self, start: dt.datetime = NOW) -> None:
        self.t = start

    def __call__(self) -> dt.datetime:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += dt.timedelta(seconds=seconds)

    @property
    def ts(self) -> int:
        return int(self.t.timestamp())


def sqlite_engine(path: Path) -> Engine:
    """A SQLite file for the unit layer (Docker is not needed). SQLAlchemy's documented recipe makes pysqlite honour
    transactions and savepoints; the production code never builds this engine."""
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _connect(dbapi: Any, _rec: Any) -> None:
        dbapi.isolation_level = None

    @event.listens_for(engine, "begin")
    def _begin(conn: Any) -> None:
        conn.exec_driver_sql("BEGIN")

    return engine


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    if os.environ.get("QD_TEST_POSTGRES") != "1":
        pytest.skip("set QD_TEST_POSTGRES=1 (needs Docker) to run the Postgres layer")
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        yield pg.get_connection_url()


BACKENDS = ["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)]


@pytest.fixture(params=BACKENDS)
def engine(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Engine]:
    if request.param == "sqlite":
        eng = sqlite_engine(tmp_path / "qd.db")
    else:
        eng = create_engine(request.getfixturevalue("postgres_url"))
        with eng.begin() as c:
            c.execute(text("DROP SCHEMA public CASCADE"))
            c.execute(text("CREATE SCHEMA public"))
    upgrade(eng)
    yield eng
    eng.dispose()


@dataclass
class World:
    state: AppState
    client: TestClient
    clock: Clock
    runtime: Runtime
    engine: Engine
    keys: dict[str, str]
    totp_secret: str
    private_pem: bytes
    scopes: dict[str, Any] = field(default_factory=dict)

    # -- machine calls
    def sign(self, key_id: str, body: bytes, ts: int | None = None, secret: str | None = None) -> dict[str, str]:
        t = self.clock.ts if ts is None else ts
        return {
            publish.TS_HEADER: str(t),
            publish.KEY_HEADER: key_id,
            publish.SIG_HEADER: publish.sign(body, SecretStr(secret or self.keys.get(key_id, "x")), t),
        }

    def post(self, path: str, doc: object, key_id: str = "gateway-1", **kw: Any) -> Any:
        body = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
        return self.client.post(
            path, content=body, headers={**self.sign(key_id, body, **kw), "content-type": "application/json"}
        )

    def get(self, path: str, key_id: str = "console", **kw: Any) -> Any:
        query = path.partition("?")[2]
        line = f"GET {path.partition('?')[0]}{'?' + query if query else ''}".encode()
        return self.client.get(path, headers=self.sign(key_id, line, **kw))

    # -- owner calls
    def token(self, **over: Any) -> str:
        claims: dict[str, Any] = {
            "aud": [AUDIENCE],
            "iss": f"https://{TEAM}",
            "email": OWNER_EMAIL,
            "iat": self.clock.ts - 10,
            "exp": self.clock.ts + 3600,
            "sub": "u-1",
        }
        claims.update(over)
        return jwt.encode(
            {k: v for k, v in claims.items() if v is not None},
            self.private_pem,
            algorithm="RS256",
            headers={"kid": "k1"},
        )

    def owner(self, **over: Any) -> dict[str, str]:
        return {"cf-access-jwt-assertion": self.token(**over)}

    def code(self, offset: int = 0) -> str:
        return totp.code_at(totp.secret_bytes(self.totp_secret), totp.counter_for(self.clock.t) + offset)

    def arm_body(self, **over: Any) -> dict[str, Any]:
        body: dict[str, Any] = {
            "account_ref": "live-main",
            "env": "live",
            "budgets": [{"engine": "gap_hunter", "usd": 50}, {"engine": "options_clone", "usd": 50}],
            "per_trade_max_loss_usd": 10,
            "per_day_max_loss_usd": 25,
            "per_week_max_loss_usd": 60,
            "max_positions": 2,
            "max_gross_usd": 150,
            "expires_at": (self.clock.t + dt.timedelta(hours=6)).isoformat(),
        }
        body.update(over)
        return body

    def arm(self, code: str | None = None, **over: Any) -> Any:
        headers = self.owner()
        headers["x-qd-step-up"] = self.code() if code is None else code
        return self.client.post("/control/arm", json=self.arm_body(**over), headers=headers)

    def seen(self, scope: str = "root", engine: str | None = None) -> dict[str, Any]:
        """What a page read now shows for that one kill file, as `kill_clear` wants it back."""
        files = control.kill_looks(self.state)
        there = files["root"] if scope == "root" else files["engines"].get(engine)
        named = there is not None and there["id"] is not None
        return {"state": there["state"], "id": there["id"]} if named else {"state": None, "id": "none"}

    def control(self, action: str, body: dict[str, Any], code: str | None = "") -> Any:
        """An owner call. `kill_clear` carries the current step-up code unless `code` says otherwise (None: no header), and
        names the kill that is there now, as a page just read does, unless `body` names one."""
        headers = self.owner()
        if action == "kill_clear" and "seen" not in body:
            body = {**body, "seen": self.seen(**{k: body[k] for k in ("scope", "engine") if k in body})}
        if code or (code == "" and action == "kill_clear"):
            headers["x-qd-step-up"] = code or self.code()
        return self.client.post(f"/control/{action}", json=body, headers=headers)


def api_config(jwks_path: Path) -> dict[str, Any]:
    return {
        "access": {
            "team_domain": TEAM,
            "audience": AUDIENCE,
            "owner_email": OWNER_EMAIL,
            "owner_actor": "owner",
            "jwks_path": str(jwks_path),
        },
        "ceilings": {
            "per_engine_budget_usd": 100,
            "total_budget_usd": 150,
            "per_trade_max_loss_usd": 20,
            "per_day_max_loss_usd": 50,
            "per_week_max_loss_usd": 100,
            "max_positions": 3,
            "max_gross_usd": 300,
            "max_arm_hours": 8,
        },
        "env": "live",
        "account_refs": ["live-main"],
        "engines": ["gap_hunter", "options_clone"],
        "expected_services": {"execution": {"stale_after_s": 60}, "market-data": {"stale_after_s": 60}},
        "snapshot_stale_s": 30,
    }


DEFAULT_SCOPES: dict[str, Any] = {
    "keys": {
        "gateway-1": {
            "ingest": ["snapshot", "order_events", "health", "disarm"],
            "read": ["control"],
            "services": ["execution"],
        },
        "routine": {"ingest": ["radar", "options", "journal"]},
        "clone": {"read": ["focus", "edition"]},
        "console": {
            "read": [
                "snapshot",
                "orders",
                "positions",
                "audit",
                "tca",
                "drift",
                "attribution",
                "replay",
                "gates",
                "trades",
                "health",
                "sse",
                "control",
                "focus",
                "edition",
                "readiness",
                "calendar",
                "deliveries",
                "decisions",
                "metrics",
            ]
        },
        "research": {"ingest": ["research"]},
        "engine-alerts": {"ingest": ["alerts"]},
        "mdata": {"ingest": ["health"], "services": ["market-data"]},
    }
}


@pytest.fixture
def world(engine: Engine, tmp_path: Path) -> Iterator[World]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": "k1", "alg": "RS256", "use": "sig"})
    root = tmp_path / "w"
    (secrets_dir := root / "secrets").mkdir(parents=True)
    (cfg_dir := root / "config").mkdir()
    (control := root / "control").mkdir()
    (data := root / "data").mkdir()
    jwks = cfg_dir / "jwks.json"
    jwks.write_text(json.dumps({"keys": [jwk]}))
    keys = {k: pysecrets.token_hex(24) for k in DEFAULT_SCOPES["keys"]}
    totp_secret = base64.b32encode(pysecrets.token_bytes(20)).decode()
    (secrets_dir / "qd_ingest_keys").write_text(json.dumps(keys))
    (secrets_dir / "qd_totp_secret").write_text(totp_secret)
    (cfg_dir / "api.json").write_text(json.dumps(api_config(jwks)))
    (cfg_dir / "scopes.json").write_text(json.dumps(DEFAULT_SCOPES))
    runtime = Runtime(
        cfg_dir / "api.json",
        cfg_dir / "scopes.json",
        control,
        data,
        secrets_dir,
        readiness_path=cfg_dir / "readiness.json",
        calendar_url="http://market-data:8081/calendar",
    )
    for name in ("control-fallback.jsonl", "audit-anchors.jsonl"):  # what `serve --init` does on a new host
        audit.init_journal(data / name, {"init": name})
    clock = Clock()
    state = AppState(
        runtime, load_config(runtime.config_path), make_sessionmaker(engine), clock, contracts.assert_bundle()
    )
    client = TestClient(create_app(state), raise_server_exceptions=False)
    yield World(state, client, clock, runtime, engine, keys, totp_secret, pem, DEFAULT_SCOPES)
    client.close()


@pytest.fixture
def make_world(world: World) -> Callable[[], World]:
    return lambda: world


# ---- document builders ---------------------------------------------------------------------------------------------


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")


def options_edition(
    run_id: str = "run-1", as_of: str | None = None, session: str = "2026-12-01", **over: Any
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema": "stocksdelta/options",
        "run_id": run_id,
        "as_of": as_of or iso(NOW),
        "session": session,
        "tickers": [],
        "focus": {
            "items": [
                {"symbol": "MMM", "rank": 2, "bias": "support", "why": "kept out of focus output"},
                {"symbol": "AAA", "rank": 1, "bias": "breakout"},
            ]
        },
    }
    doc.update(over)
    return doc


def radar_edition(
    run_id: str = "radar-1", as_of: str | None = None, edition_date: str = "2026-12-01"
) -> dict[str, Any]:
    return {"schema": "stocksdelta/radar", "run_id": run_id, "as_of": as_of or iso(NOW), "edition_date": edition_date}


def journal(run_id: str = "j-1", as_of: str | None = None) -> dict[str, Any]:
    return {
        "schema": "stocksdelta/journal",
        "run_id": run_id,
        "as_of": as_of or iso(NOW),
        "source": "webull-au",
        "currency": "USD",
        "trades": [],
    }


ACCOUNT = "live-main"


def engine_state(engine: str = "gap_hunter", **over: Any) -> dict[str, Any]:
    st: dict[str, Any] = {
        "engine": engine,
        "armed": True,
        "kill_state": 0,
        "budget_usd": 50,
        "used_usd": 10,
        "left_usd": 40,
        "latches": [],
        "positions": [
            {
                "asset_class": "stock",
                "symbol": "AAA",
                "occ": None,
                "qty": 1,
                "avg_price": 10.5,
                "protected_at_broker": True,
                "stop_order_ids": ["b-1"],
            }
        ],
        "working_orders": [],
        "health": {"status": "ok", "codes": []},
        "slo": {"order_ack_p95_ms": 120, "journal_lag_ms": 3, "quote_age_ms": 200, "heartbeat_age_s": 1},
    }
    st.update(over)
    return st


def snapshot(
    as_of: str | None = None, engines: list[dict[str, Any]] | None = None, armed: bool = True
) -> dict[str, Any]:
    return {
        "schema": "quantdesk/snapshot@1",
        "as_of": as_of or iso(NOW),
        "account_ref": ACCOUNT,
        "armed": armed,
        "arm_expires_at": iso(NOW + dt.timedelta(hours=6)) if armed else None,
        "kill_state": 0,
        "engines": engines if engines is not None else [engine_state()],
    }


def order_event(
    seq: int = 1, intent: str = "qd-gap_hunter-20261201-0123456789abcdef", ts: str | None = None, **over: Any
) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "schema": "quantdesk/order_event@1",
        "event": "sent",
        "seq": seq,
        "intent_id": intent,
        "engine": "gap_hunter",
        "account_ref": ACCOUNT,
        "client_order_id": f"{intent}-e0",
        "broker_order_id": None,
        "broker_status": None,
        "qty_filled": None,
        "avg_price": None,
        "reason_code": None,
        "raw": None,
        "ts": ts or iso(NOW),
    }
    ev.update(over)
    return ev


def health_doc(
    service: str = "execution", ts: str | None = None, status: str = "ok", digest: str | None = None
) -> dict[str, Any]:
    return {
        "schema": "quantdesk/health@1",
        "service": service,
        "version": "0.1.0",
        "contracts_sha256": digest,
        "status": status,
        "checks": [
            {
                "name": "broker",
                "status": status,
                "code": None if status == "ok" else "BROKER_DOWN",
                "observed_at": ts or iso(NOW),
            }
        ],
        "ts": ts or iso(NOW),
    }


def research_doc(kind: str = "tca", run_id: str = "tca-1", as_of: str | None = None) -> dict[str, Any]:
    """quantdesk-research's own report (tca, attribution, drift, replay_parity); `run_id` is unused (the api derives it)."""
    extra: dict[str, Any] = {}
    if kind == "replay_parity":
        extra["replay"] = {
            "verdict": "insufficient", "required_sessions": 5, "sessions_total": 0, "sessions_identical": 0,
            "sessions_passed": 0, "registered_codes": [], "registered_decision_changes": [],
        }  # fmt: skip
    return {
        **extra,
        "schema": "quantdesk/research-report",
        "schema_version": 1,
        "kind": kind,
        "engine": "gap_hunter",
        "generated_at": (as_of or iso(NOW)).replace("+00:00", "Z"),
        "producer": {"name": "quantdesk-research", "version": "0.1.0"},
        "days": [],
    }


def gate_doc(run_id: str = "gate-1", as_of: str | None = None) -> dict[str, Any]:
    """The api-local gate report."""
    return {
        "schema": "quantdesk/research_report@1",
        "kind": "gate",
        "run_id": run_id,
        "as_of": as_of or iso(NOW),
        "session": "2026-12-01",
        "engine": "gap_hunter",
        "metrics": {"sessions_passed": 4, "required_sessions": 5},
        "rows": [{"key": "d-1", "values": {"passed": 1.0, "note": "ok"}}],
    }
