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
from quantdesk_api.models import SnapshotEngine, StepUpState
from quantdesk_api.state import AppState
from tests.conftest import ACCOUNT, World, api_config, iso, snapshot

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


def test_d032_env_isolation() -> None:
    """No api code outside the config and the arm handler names `Environment` or compares with an env word."""
    allowed = {"config.py", "control.py"}
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name | ast.Attribute):
                name = node.id if isinstance(node, ast.Name) else node.attr
                if name == "Environment" or name in {"LIVE", "PAPER"}:
                    assert path.name in allowed, f"{path.name}:{node.lineno} names {name}"
            if isinstance(node, ast.Compare):
                for side in (node.left, *node.comparators):
                    if isinstance(side, ast.Constant) and side.value in {"live", "paper"}:
                        pytest.fail(f"{path.name}:{node.lineno} compares with {side.value!r}")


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
