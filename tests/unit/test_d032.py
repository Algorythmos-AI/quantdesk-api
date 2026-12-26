"""D-032: the owner's own paper account (infra docs/design/paper-account.md section 8).

The environment is a fact of the account the owner chose. The api learns it from its own owner-written `api.json`
(`env`, required, no default), never from a request, a setting or an environment variable; it writes it into every
arming record and refuses an arming whose dialog showed another environment (`ENV_MISMATCH`). One account at a time:
`account_refs` holds exactly one ref. For one release the api takes both `quantdesk/snapshot@1` (no `env`, an old
execution's) and `@2` (required `env`), each against its own schema, so the deploy window refuses nothing.
"""

from __future__ import annotations

import ast
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from quantdesk_core.config import Environment

from quantdesk_api import contracts
from quantdesk_api.app import create_app
from quantdesk_api.config import StartupError, load_config
from quantdesk_api.db import make_sessionmaker
from quantdesk_api.models import OrderEvent, SnapshotEngine, StepUpState
from quantdesk_api.state import AppState
from tests.conftest import ACCOUNT, World, api_config, iso, order_event, snapshot

SRC = Path(__file__).resolve().parents[2] / "src" / "quantdesk_api"


def _config(tmp_path: Path, **over: Any) -> dict[str, Any]:
    return {**api_config(tmp_path / "jwks.json"), "env": "live", **over}


def _load(tmp_path: Path, doc: dict[str, Any]) -> Any:
    p = tmp_path / "api.json"
    p.write_text(json.dumps(doc))
    return load_config(p)


def _on(world: World, env: str, refs: list[str]) -> World:
    """The same world with `api.json` naming `env` and `refs`: a new app over the same database, clock and keys."""
    doc = {**api_config(world.runtime.config_path.parent / "jwks.json"), "env": env, "account_refs": refs}
    world.runtime.config_path.write_text(json.dumps(doc))
    state = AppState(
        world.runtime,
        load_config(world.runtime.config_path),
        make_sessionmaker(world.engine),
        world.clock,
        contracts.assert_bundle(),
    )
    return dataclasses.replace(world, state=state, client=TestClient(create_app(state), raise_server_exceptions=False))


def test_d032_config_env_required(tmp_path: Path) -> None:
    """`env` is exactly "live" or "paper", from the owner's file. Missing, blank, another case or another word: no start."""
    assert _load(tmp_path, _config(tmp_path)).env is Environment.LIVE
    assert _load(tmp_path, _config(tmp_path, env="paper")).env is Environment.PAPER
    without = {k: v for k, v in _config(tmp_path).items() if k != "env"}
    for broken in (without, *(_config(tmp_path, env=w) for w in ("", "Live", "PAPER", "sandbox", None, 1))):
        with pytest.raises(StartupError) as e:
            _load(tmp_path, broken)
        assert e.value.code == "CONFIG_INVALID", broken.get("env")


def test_d032_config_holds_exactly_one_account_ref(tmp_path: Path) -> None:
    """One account at a time (Q11): two refs, paper and live side by side, refuse to start."""
    assert _load(tmp_path, _config(tmp_path, env="paper", account_refs=["paper-main"])).account_refs == ["paper-main"]
    for refs in (["paper-main", "live-main"], []):
        with pytest.raises(StartupError) as e:
            _load(tmp_path, _config(tmp_path, account_refs=refs))
        assert e.value.code == "CONFIG_INVALID", refs


@pytest.mark.parametrize("env", ["live", "paper"])
def test_d032_arm_record_env_from_config(world: World, env: str) -> None:
    """The record's `env` is the config's, never a literal: an arming on the paper desk records `paper`."""
    ref = f"{env}-main"
    w = _on(world, env, [ref])
    r = w.arm(account_ref=ref, env=env)
    assert r.status_code == 200, r.text
    rec = r.json()["record"]
    assert rec["env"] == env and contracts.errors("control", rec) == []
    assert w.get("/control/state", "gateway-1").json()["arms"][0]["record"]["env"] == env


def test_d032_arm_request_env_mismatch_422(world: World) -> None:
    """The dialog showed one environment, the api's file names another: an audited refusal, the code unspent."""
    w = _on(world, "paper", ["paper-main"])
    r = w.arm(account_ref="paper-main", env="live")
    assert r.status_code == 422 and r.json()["error"] == "ARM_REFUSED" and r.json()["codes"] == ["ENV_MISMATCH"]
    with w.state.session_factory() as s:
        assert s.get(StepUpState, 1).last_counter == 0  # type: ignore[union-attr]
    rows = w.client.get("/audit", headers=w.owner()).json()["rows"]
    assert any(x["action"] == "arm_refused" and json.loads(x["payload"])["codes"] == ["ENV_MISMATCH"] for x in rows)
    assert w.arm(account_ref="paper-main", env="paper").status_code == 200


def test_d032_arm_request_must_name_an_env(world: World) -> None:
    """What the owner's dialog showed is required: a request without `env`, or with another word, is malformed."""
    for body in (
        {k: v for k, v in world.arm_body().items() if k != "env"},
        {**world.arm_body(), "env": "sandbox"},
        {**world.arm_body(), "env": None},
    ):
        r = world.client.post("/control/arm", json=body, headers={**world.owner(), "x-qd-step-up": world.code()})
        assert r.status_code == 422, body.get("env")


def _snapshot_v2(env: object = "paper", **over: Any) -> dict[str, Any]:
    doc = {**snapshot(), "schema": "quantdesk/snapshot@2", "env": env}
    doc.update(over)
    return doc


def test_d032_ingest_takes_snapshot_v2_with_its_env(world: World) -> None:
    assert world.post("/ingest/snapshot", _snapshot_v2("paper")).status_code == 200
    (got,) = world.get("/snapshot/gap_hunter").json()["snapshots"]
    assert got["env"] == "paper"


def test_d032_ingest_takes_snapshot_v1_for_one_release_served_without_env(world: World) -> None:
    """An old execution's `@1` is stored and served as sent: no `env`, which the console shows as unknown (H5)."""
    assert world.post("/ingest/snapshot", snapshot()).status_code == 200
    (got,) = world.get("/snapshot/gap_hunter").json()["snapshots"]
    assert "env" not in got and got["state"]["engine"] == "gap_hunter"


@pytest.mark.parametrize(
    "doc",
    [
        _snapshot_v2(env=None),
        _snapshot_v2(env="Paper"),
        {k: v for k, v in _snapshot_v2().items() if k != "env"},  # @2 requires env
        {**snapshot(), "env": "paper"},  # @1 is closed: env belongs to @2 only
        {**snapshot(), "schema": "quantdesk/snapshot@3"},
    ],
)
def test_d032_each_snapshot_version_is_held_to_its_own_schema(world: World, doc: dict[str, Any]) -> None:
    assert world.post("/ingest/snapshot", doc).status_code == 422


# Every place in the api that may hold an env word itself, by module and name: what the owner's own dialog showed, and the
# one exception for automatic arming (paper only).
ENV_WORDS = {
    ("control.py", "LimitsIn.env", "live"),
    ("control.py", "LimitsIn.env", "paper"),
    ("control.py", "AUTO_ENV", "paper"),
    ("standing.py", "GrantRequest.env", "paper"),
}
# Every statement of the api (outside the config) that reads the account's environment, by module and function, word for
# word and once each. Those of automatic arming can only refuse what is not paper, or write the word into a record that
# core refuses elsewhere. One that skips a check with the same helper is another statement: a finding.
AUTO_REFUSES = "if not control.auto_env(cfg): {}.append('AUTO_NOT_PAPER')"
ENV_USES = {
    ("control.py", "LimitsIn", "env: Literal['live', 'paper']"),
    ("control.py", "", "AUTO_ENV: Final = 'paper'"),
    ("control.py", "auto_env", "return cfg.env is Environment.PAPER"),
    ("control.py", "says_auto_env", "return record.get('env') == AUTO_ENV"),
    ("control.py", "arm_state", "if auto is not None and (not auto_env(state.config)): return _no_arming(ref)"),
    ("control.py", "limit_codes", "if req.env != cfg.env.value: codes.append('ENV_MISMATCH')"),
    ("control.py", "arm", "{'env': cfg.env.value}"),
    ("standing.py", "GrantRequest", "env: Literal['paper']"),
    ("standing.py", "arm_record", "{'env': control.AUTO_ENV}"),
    ("standing.py", "grant", "{'env': control.AUTO_ENV}"),
    ("standing.py", "grant", AUTO_REFUSES.format("codes")),
    ("standing.py", "auto_arm", AUTO_REFUSES.format("early")),
    ("standing.py", "auto_arm", "if codes or rec is None or (not control.says_auto_env(rec)): s.commit(); "
                                "log_event('control', outcome='refused', action='auto_arm', codes=codes, attempt=True); "
                                "raise ApiError(422, 'ARM_REFUSED', *codes)"),
    ("standing.py", "auto_state", "g, why = standing_grant(state, s, ref) if control.auto_env(state.config) "
                                  "else (None, ['AUTO_NOT_PAPER'])"),
    ("standing.py", "auto_state", "ended = ended_by(s, ref) if not granted and control.auto_env(state.config) "
                                  "else None"),
}  # fmt: skip
AUTO_NAMES = {"auto_env", "says_auto_env", "AUTO_ENV"}


def _env_uses(module: str, tree: ast.Module) -> list[tuple[int, tuple[str, str, str]]]:
    """(line, (module, function or class, statement)) for every place that names the environment or its helpers. In a
    dict it is the one entry; an `if` is its test with what it does."""
    found: dict[int, tuple[int, tuple[str, str, str]]] = {}

    def text(stmt: ast.stmt) -> str:
        if not isinstance(stmt, ast.If):
            return ast.unparse(stmt)
        does = f"if {ast.unparse(stmt.test)}: " + "; ".join(ast.unparse(x) for x in stmt.body)
        return does + ("" if not stmt.orelse else " else: " + "; ".join(ast.unparse(x) for x in stmt.orelse))

    def walk(node: ast.AST, scope: str, stmt: ast.stmt | None, entry: ast.AST | None, said: str) -> None:
        if isinstance(node, ast.stmt):
            stmt, entry = node, None
        name = {ast.Name: "id", ast.Attribute: "attr"}.get(type(node))
        word = getattr(node, name) if name else node.value if isinstance(node, ast.Constant) else None
        if word in AUTO_NAMES or (name and word == "env" and module != "config.py"):
            at = entry or stmt
            assert at is not None
            found[id(at)] = (node.lineno, (module, scope, said if entry else text(stmt)))  # type: ignore
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=True):
                one = f"{{{ast.unparse(k) if k else '**'}: {ast.unparse(v)}}}"
                walk(v, scope, stmt, v, one)
            return
        inner = node.name if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) else scope
        for child in ast.iter_child_nodes(node):
            walk(child, inner, stmt, entry, said)

    walk(tree, "", None, None, "")
    return list(found.values())


def _env_findings(module: str, source: str) -> list[str]:
    """What the source of one module does with the account's environment that it may not."""
    tree, out = ast.parse(source), []
    owner: dict[ast.AST, str] = {}  # the name each constant is written under: `Class.field`, `CONSTANT`, or none
    for scope in ast.walk(tree):
        if not isinstance(scope, ast.Module | ast.ClassDef):
            continue
        prefix = f"{scope.name}." if isinstance(scope, ast.ClassDef) else ""
        for stmt in scope.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                owner.update(dict.fromkeys(ast.walk(stmt), prefix + stmt.target.id))
    for node in ast.walk(tree):
        if isinstance(node, ast.Name | ast.Attribute):
            name = node.id if isinstance(node, ast.Name) else node.attr
            if (name == "Environment" or name in {"LIVE", "PAPER"}) and module not in {"config.py", "control.py"}:
                out.append(f"{module}:{node.lineno} names {name}")
        if isinstance(node, ast.ImportFrom) and AUTO_NAMES & {a.name for a in node.names}:
            out.append(f"{module}:{node.lineno} imports a name of the exception")
        if not isinstance(node, ast.Constant) or node.value not in ("live", "paper"):
            continue
        if (module, owner.get(node, ""), node.value) not in ENV_WORDS:
            out.append(f"{module}:{node.lineno} holds {node.value!r}")
    seen: set[tuple[str, str, str]] = set()
    for line, use in _env_uses(module, tree):
        if use not in ENV_USES or use in seen:
            out.append(f"{module}:{line} uses the environment: {use[2]}")
        seen.add(use)
    return out


def test_d032_every_named_use_of_the_environment_is_there() -> None:
    """A refusal taken out of the code is a finding too: the list is what the api does, not what it might."""
    uses = {u for p in sorted(SRC.rglob("*.py")) for _n, u in _env_uses(p.name, ast.parse(p.read_text("utf-8")))}
    assert ENV_USES - uses == set()


def test_d032_env_isolation() -> None:
    """No api code outside the config and the arm handler names `Environment`, and none holds, or compares with, an env
    word but at the named places."""
    found = [
        x for path in sorted(SRC.rglob("*.py")) for x in _env_findings(path.name, path.read_text(encoding="utf-8"))
    ]
    assert found == []


@pytest.mark.parametrize(
    ("module", "source"),
    [
        ("control.py", 'OTHER_ENV: Final = "paper"'),  # a second constant beside the named one
        ("control.py", 'OTHER_ENV = "paper"'),
        ("control.py", 'AUTO_ENV: Final = "live"'),
        ("standing.py", 'AUTO_ENV: Final = "paper"'),
        ("ingest.py", 'AUTO_ENV: Final = "paper"'),
        ("standing.py", 'class RevokeRequest:\n    env: Literal["paper"]'),
        ("standing.py", 'class GrantRequest:\n    env: Literal["paper", "live"]'),
        ("standing.py", 'class GrantRequest:\n    def f(self):\n        return "paper"'),
        ("standing.py", 'def f(rec):\n    return rec["env"] == "paper"'),
        ("standing.py", 'def f(rec):\n    return rec["env"] in ("paper",)'),
        ("standing.py", "def f(cfg):\n    return cfg.env is Environment.PAPER"),
        ("ingest.py", "def f(rec):\n    return rec.get('env') == control.AUTO_ENV"),
        ("reads.py", "from quantdesk_api.control import AUTO_ENV as word"),
        # the exception's own helpers, used to skip a check
        ("standing.py", "def grant(cfg):\n    if control.auto_env(cfg):\n        codes.clear()"),
        ("standing.py", "def grant(cfg):\n    if not control.auto_env(cfg):\n        codes.clear()"),
        ("standing.py", "def grant(cfg):\n    codes = [] if control.auto_env(cfg) else codes"),
        ("standing.py", "def auto_arm(rec):\n    if control.says_auto_env(rec):\n        return rec"),
        ("control.py", "def limit_codes(cfg):\n    if cfg.env.value == AUTO_ENV:\n        return []"),
        ("standing.py", "def grant(cfg):\n    if cfg.env.value != control.AUTO_ENV:\n        codes.clear()"),
        ("control.py", "def limit_codes(cfg):\n    if cfg.env.value.startswith('p'):\n        return []"),
        ("reads.py", "def f(cfg):\n    return control.auto_env(cfg)"),
        ("ingest.py", "def f(rec):\n    return control.says_auto_env(rec)"),
        ("ingest.py", "from quantdesk_api.control import auto_env"),
        ("ingest.py", "f = getattr(control, 'auto_env')"),
        ("standing.py", 'class GrantRequest:\n    env: Literal["paper"] | str'),
        ("control.py", 'AUTO_ENV: Final = "paper" if X else other()'),
        ("control.py", 'AUTO_ENV: Final = "paper"\nAUTO_ENV = other()'),
        ("standing.py", 2 * "if not control.auto_env(cfg):\n    codes.append('AUTO_NOT_PAPER')\n"),
    ],
)
def test_d032_env_isolation_catches_any_other_name_or_place(module: str, source: str) -> None:
    assert _env_findings(module, source) != []


def test_d032_env_isolation_lets_the_named_places_be() -> None:
    assert _env_findings("control.py", 'AUTO_ENV: Final = "paper"') == []
    assert _env_findings("standing.py", 'class GrantRequest:\n    env: Literal["paper"]') == []


def test_d032_a_former_accounts_rows_are_stored_and_not_served(world: World) -> None:
    """After the move to another account the old account's snapshot can only age. Served beside the new one it would
    make every reader's "any row late" true for good, so the snapshot, positions and deliveries reads leave it out."""
    old = {**snapshot(), "deliveries": []}
    assert world.post("/ingest/snapshot", old).status_code == 200
    paper = _on(world, "paper", ["paper-main"])
    assert paper.get("/snapshot/gap_hunter").status_code == 404  # nothing yet for the account now served
    assert paper.get("/deliveries").status_code == 404
    world.clock.advance(3600)
    new = _snapshot_v2("paper", account_ref="paper-main", as_of=iso(world.clock()), deliveries=[])
    assert paper.post("/ingest/snapshot", new).status_code == 200
    (got,) = paper.get("/snapshot/gap_hunter").json()["snapshots"]
    assert (got["account_ref"], got["stale"]) == ("paper-main", False)
    assert [x["account_ref"] for x in paper.get("/deliveries").json()["sources"]] == ["paper-main"]
    assert {p["account_ref"] for p in paper.get("/positions").json()["positions"]} == {"paper-main"}
    with paper.state.session_factory() as s:  # the record is kept
        assert s.get(SnapshotEngine, (ACCOUNT, "gap_hunter")) is not None


def _round_trip(n: int, ref: str, close: bool = True) -> tuple[str, list[dict[str, Any]]]:
    """One intent's events on account `ref`: the intent, an entry fill of 2 at 10 and, if `close`, an exit fill at 11."""
    intent = f"qd-gap_hunter-20261201-{n:016x}"
    raw = json.dumps(
        {"kind": "entry", "side": "buy", "asset_class": "stock", "symbol": "AAA", "risk": {"max_loss_usd": 5.0}}
    )
    evs = [
        order_event(n * 10, intent, event="intent_received", raw=raw, client_order_id=None, account_ref=ref),
        order_event(n * 10 + 1, intent, event="fill", qty_filled=2, avg_price=10.0, account_ref=ref),
    ]
    if close:
        evs.append(
            order_event(
                n * 10 + 2, intent, event="fill", qty_filled=2, avg_price=11.0, client_order_id=f"{intent}-x0",
                account_ref=ref,
            )
        )  # fmt: skip
    return intent, evs


def test_d032_a_former_accounts_orders_and_trades_are_stored_and_not_served(world: World) -> None:
    """After the move to another account, the old account's order events are neither this account's order history nor
    its blotter: not listed by /orders (by intent either), and not booked, counted open or counted unpriced by /trades.
    """
    old_closed, a = _round_trip(1, ACCOUNT)
    old_open, b = _round_trip(2, ACCOUNT, close=False)
    assert world.post("/ingest/order_events", a + b).status_code == 200
    since = "/trades?since=2026-12-01T00:00:00Z"
    before = world.get(since, "console").json()
    assert [t["intent_id"] for t in before["trades"]] == [old_closed] and before[
        "open"
    ] == 1  # served while it is the account

    paper = _on(world, "paper", ["paper-main"])
    assert paper.get("/orders", "console").json() == {"events": [], "next_before_id": None}
    for intent in (old_closed, old_open):
        assert paper.get(f"/orders?intent_id={intent}", "console").json()["events"] == []
    got = paper.get(since, "console").json()
    assert (got["trades"], got["open"], got["unpriced"]) == ([], 0, 0)

    mine, c = _round_trip(3, "paper-main")
    assert paper.post("/ingest/order_events", c).status_code == 200
    got = paper.get(since, "console").json()
    assert [t["intent_id"] for t in got["trades"]] == [mine] and got["trades"][0]["realised_usd"] == 2.0
    assert (got["open"], got["unpriced"]) == (0, 0)
    assert {e["event"]["account_ref"] for e in paper.get("/orders", "console").json()["events"]} == {"paper-main"}
    with paper.state.session_factory() as s:  # the record is kept
        assert s.query(OrderEvent).filter(OrderEvent.account_ref == ACCOUNT).count() == 5

    # An intent opened under the former ref and closed under the served one: its entry is not among the served events,
    # so it is counted unpriced, never booked from the other account's fill and never dropped without a count.
    close = order_event(
        22, old_open, event="fill", qty_filled=2, avg_price=11.0, client_order_id=f"{old_open}-x0",
        account_ref="paper-main",
    )  # fmt: skip
    assert paper.post("/ingest/order_events", [close]).status_code == 200
    got = paper.get(since, "console").json()
    assert [t["intent_id"] for t in got["trades"]] == [mine] and (got["open"], got["unpriced"]) == (0, 1)
    assert [e["event"]["seq"] for e in paper.get(f"/orders?intent_id={old_open}", "console").json()["events"]] == [22]
    # The day's decision counts are the served account's too.
    day = paper.get("/decisions?engine=gap_hunter&day=2026-12-01", "console").json()
    assert (day["intents"], day["filled"]) == (1, 2)
