"""Logs without secrets, migrations that match the models, jobs.yaml, the image's entry point, the doubles check."""

from __future__ import annotations

import io
import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from jsonschema import Draft202012Validator
from sqlalchemy import inspect
from sqlalchemy.engine import Engine

from quantdesk_api import __main__ as entry
from quantdesk_api import logs, migrate
from quantdesk_api.db import Base
from quantdesk_api.models import StepUpState
from tests.conftest import World, options_edition

ROOT = Path(__file__).resolve().parents[2]


def test_logs_are_one_json_object_per_line_and_never_carry_a_secret(world: World) -> None:
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(logs.JsonFormatter())
    log = logging.getLogger(logs.LOGGER_NAME)
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        secret = world.keys["routine"]
        body = json.dumps(options_edition()).encode()
        headers = world.sign("routine", body)
        world.client.post("/ingest/options", content=body, headers=headers)
        world.client.post("/ingest/options", content=body, headers=headers)  # a replay: refused and logged
        world.client.post("/ingest/options", content=body, headers=world.sign("routine", body, secret="x" * 40))
        world.client.post("/control/arm", json=world.arm_body(), headers={**world.owner(), "x-qd-step-up": "123456"})
        log.info(
            "probe", extra={"qd_fields": {"api_secret": secret, "totp_code": "123456", "nested": {"a": 1}, "ok": 1}}
        )
    finally:
        log.removeHandler(handler)
    text = buf.getvalue()
    lines = [json.loads(x) for x in text.splitlines()]
    assert lines and all({"ts", "level", "event"} <= set(x) for x in lines)
    for needle in (secret, headers["x-qd-signature"], world.totp_secret, world.token(), "123456", "owner@example.com"):
        assert needle not in text, needle
    probe = next(x for x in lines if x["event"] == "probe")
    assert probe["api_secret"] == "[redacted]" and probe["totp_code"] == "[redacted]" and probe["nested"] == "<dict>"
    reasons = {x.get("reason") for x in lines if x["event"] == "auth"}
    assert {"replay", "bad_signature"} <= reasons  # the reason is logged, never returned


def _index_names(engine: Engine, table: str) -> set[str]:
    return {str(i["name"]) for i in inspect(engine).get_indexes(table)}


def _alembic(engine: Engine, revision: str, down: bool = False) -> None:
    """Alembic driven the way `migrate.upgrade` drives it, to a named revision; only tests ever go down."""
    from alembic import command

    cfg = migrate._config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        (command.downgrade if down else command.upgrade)(cfg, revision)


def test_migration_0003_adds_the_event_ts_index_and_its_downgrade_removes_only_that(engine: Engine) -> None:
    name = "ix_order_events_event_ts"
    before = _index_names(engine, "order_events")
    assert name in before and migrate.at_head(engine)
    cols = next(i["column_names"] for i in inspect(engine).get_indexes("order_events") if i["name"] == name)
    assert cols == ["event", "ts"]
    _alembic(engine, "0002", down=True)
    assert _index_names(engine, "order_events") == before - {name} and not migrate.at_head(engine)
    with engine.connect() as conn:
        assert MigrationContext.configure(conn).get_current_revision() == "0002"
    _alembic(engine, "0003")
    assert _index_names(engine, "order_events") == before and migrate.at_head(engine)
    migrate.upgrade(engine)  # and again at head is a no-op
    assert _index_names(engine, "order_events") == before


def test_migrations_build_exactly_the_models_and_seed_the_step_up_counter(engine: Engine, world: World) -> None:
    assert migrate.at_head(engine)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == []
    assert set(Base.metadata.tables) <= set(inspect(engine).get_table_names())
    with world.state.session_factory() as s:
        row = s.get(StepUpState, 1)
        assert row is not None and row.last_counter == 0


def test_jobs_yaml_validates_against_the_infra_schema_and_names_real_commands() -> None:
    doc = yaml.safe_load((ROOT / "jobs.yaml").read_text())
    schema = json.loads((ROOT / "tests" / "data" / "jobs.schema.json").read_text())
    assert list(Draft202012Validator(schema).iter_errors(doc)) == []
    by_name = {j["name"]: j for j in doc["jobs"]}
    assert (
        by_name["audit-anchor"]["calendar"] == "Mon..Fri 16:50"
        and by_name["health-digest"]["calendar"] == "Mon..Fri 07:00"
    )
    for job in doc["jobs"]:
        assert job["project"] == "api" and job["service"] == "job" and job["args"][0] in entry.COMMANDS[2:]
        assert "UTC" not in job["calendar"] and "America" not in job["calendar"]  # always read in New York


def test_the_entry_point_refuses_unknown_commands_and_a_missing_policy_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert entry.main(["bogus"]) == 2 and entry.main(["serve", "extra"]) == 2
    monkeypatch.setenv("QD_API_CONFIG", str(tmp_path / "missing.json"))
    for cmd in ("serve", "migrate", "anchor", "digest"):
        assert entry.main([cmd]) == 1  # exits non-zero so the unit shows the failure


def test_no_test_doubles_in_shipped_code() -> None:
    out = subprocess.run(
        [sys.executable, "scripts/check_no_test_doubles.py", "src/quantdesk_api"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
