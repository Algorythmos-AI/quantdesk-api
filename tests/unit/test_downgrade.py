"""A1: the api can be rolled back after a migration.

The previous image cannot start on a schema a newer image migrated, so the newer image steps the schema down first,
and only through migrations whose down step keeps every row.
"""

from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.util.exc import CommandError
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

import quantdesk_api.__main__ as entry
from quantdesk_api import migrate

INDEX = "ix_order_events_event_ts"
VERSIONS = migrate.SCRIPT_LOCATION / "versions"


def _indexes(engine: Engine) -> set[str]:
    return {str(i["name"]) for i in inspect(engine).get_indexes("order_events")}


def _stamp(engine: Engine, revision: str) -> None:
    with engine.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = :r"), {"r": revision})


def _old_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The released image's migrations: everything up to 0002, as the image before 0003 shipped them."""
    old = tmp_path / "old-migrations"
    if not old.exists():
        shutil.copytree(migrate.SCRIPT_LOCATION, old, ignore=shutil.ignore_patterns("0003_*", "__pycache__"))
    monkeypatch.setattr(migrate, "SCRIPT_LOCATION", old)


def test_every_migration_declares_whether_its_down_step_keeps_data() -> None:
    files = sorted(p for p in VERSIONS.glob("[0-9]*.py"))
    assert files
    for path in files:
        spec = importlib.util.spec_from_file_location(path.stem, path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        flag = getattr(mod, "down_keeps_data", None)
        assert isinstance(flag, bool), f"{path.name} must set down_keeps_data = True or False"
        if flag:
            assert callable(getattr(mod, "downgrade", None)), f"{path.name} keeps data going down but has no downgrade"


def test_the_released_image_cannot_start_on_0003_until_it_is_stepped_down(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert migrate.at_head(engine) and migrate.current(engine) == "0003"
    real = migrate.SCRIPT_LOCATION
    _old_image(tmp_path, monkeypatch)
    assert migrate.ahead_of_image(engine)
    with pytest.raises(CommandError):
        migrate.upgrade(engine)  # what the released image's `serve` does today: it never starts
    monkeypatch.setattr(migrate, "SCRIPT_LOCATION", real)
    assert migrate.downgrade(engine, "0002") == ["0003"]  # the newer image steps it down
    assert INDEX not in _indexes(engine) and migrate.current(engine) == "0002"
    _old_image(tmp_path, monkeypatch)
    assert not migrate.ahead_of_image(engine)
    migrate.upgrade(engine)  # now the released image starts: a no-op at its own head
    assert migrate.at_head(engine) and migrate.current(engine) == "0002"
    monkeypatch.setattr(migrate, "SCRIPT_LOCATION", real)
    migrate.upgrade(engine)  # and rolling forward again restores the index
    assert INDEX in _indexes(engine) and migrate.at_head(engine)


def test_downgrade_is_a_no_op_at_its_target(engine: Engine) -> None:
    assert migrate.downgrade(engine, "0003") == []
    assert migrate.downgrade(engine, "0002") == ["0003"]
    assert migrate.downgrade(engine, "0002") == []
    assert migrate.current(engine) == "0002"


@pytest.mark.parametrize(
    ("setup", "target", "code"),
    [
        (None, "9999", "UNKNOWN_TARGET"),
        (None, "0001", "DOWN_LOSES_DATA"),  # 0002's down step would drop the pre-market keep
        ("0002", "0003", "TARGET_NOT_BEHIND"),
        ("0099", "0002", "DB_AHEAD_OF_IMAGE"),
    ],
)
def test_downgrade_refuses_and_changes_nothing(engine: Engine, setup: str | None, target: str, code: str) -> None:
    if setup is not None:
        _stamp(engine, setup)
    before = (migrate.current(engine), _indexes(engine))
    with pytest.raises(migrate.DowngradeError) as e:
        migrate.downgrade(engine, target)
    assert e.value.code == code
    assert (migrate.current(engine), _indexes(engine)) == before


def test_downgrade_refuses_a_database_with_no_schema(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM alembic_version"))
    with pytest.raises(migrate.DowngradeError) as e:
        migrate.downgrade(engine, "0002")
    assert e.value.code == "DB_EMPTY"


def test_downgrade_refuses_a_down_step_that_does_not_declare_it_keeps_data(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = tmp_path / "unflagged"
    shutil.copytree(migrate.SCRIPT_LOCATION, copy, ignore=shutil.ignore_patterns("__pycache__"))
    f = next((copy / "versions").glob("0003_*.py"))
    f.write_text(f.read_text().replace("down_keeps_data = True", ""))
    monkeypatch.setattr(migrate, "SCRIPT_LOCATION", copy)
    with pytest.raises(migrate.DowngradeError) as e:
        migrate.downgrade(engine, "0002")
    assert e.value.code == "DOWN_LOSES_DATA" and migrate.current(engine) == "0003"


def _fake_state(engine: Engine) -> SimpleNamespace:
    return SimpleNamespace(session_factory=SimpleNamespace(kw={"bind": engine}))


def test_the_entry_point_steps_down_and_refuses_bad_arguments(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(entry, "downgrade_engine", lambda environ, runtime: engine)
    monkeypatch.setattr(
        entry, "build_state", lambda environ, runtime: pytest.fail("downgrade must not load the config")
    )
    bad = (["downgrade"], ["downgrade", "0002", "x"], ["downgrade", "../0002"], ["migrate", "0002"])
    for args in (*bad, ["downgrade", "-1"], ["downgrade", "0002@-1"], ["downgrade", "@head"], ["downgrade", " 0002"]):
        assert entry.main(args) == 2
    for symbolic in ("head", "base", "heads", "current", "000", "0"):  # pass the pattern; Alembic never sees them
        capsys.readouterr()
        assert entry.main(["downgrade", symbolic]) == 2 and "UNKNOWN_TARGET" in capsys.readouterr().err
    assert migrate.current(engine) == "0003"
    assert entry.main(["downgrade", "0001"]) == 2 and "DOWN_LOSES_DATA" in capsys.readouterr().err
    assert entry.main(["downgrade", "0002"]) == 0 and migrate.current(engine) == "0002"
    assert entry.main(["downgrade", "0002"]) == 0  # again: a no-op


@pytest.mark.parametrize("cmd", ["serve", "migrate", "anchor", "digest", "jwks"])
def test_an_image_older_than_the_database_stops_with_a_named_code(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], cmd: str
) -> None:
    monkeypatch.setattr(entry, "build_state", lambda environ, runtime: _fake_state(engine))
    _stamp(engine, "0099")
    assert entry.main([cmd]) == 1
    assert "DB_AHEAD_OF_IMAGE" in capsys.readouterr().err
    assert migrate.current(engine) == "0099"  # nothing was migrated


def test_the_step_down_needs_only_the_database_and_a_database_error_is_exit_1(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("QD_API_CONFIG", str(tmp_path / "missing.json"))  # serve would stop on this; downgrade does not
    monkeypatch.setattr(entry, "downgrade_engine", lambda environ, runtime: engine)
    assert entry.main(["downgrade", "0002"]) == 0 and migrate.current(engine) == "0002"

    def unreachable(environ: object, runtime: object) -> Engine:
        from sqlalchemy import create_engine

        return create_engine(f"sqlite:///{tmp_path}/no/such/dir/db.sqlite")

    monkeypatch.setattr(entry, "downgrade_engine", unreachable)
    capsys.readouterr()
    assert entry.main(["downgrade", "0002"]) == 1 and "DB_ERROR" in capsys.readouterr().err


def test_without_database_settings_the_step_down_stops_with_a_named_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for k in ("QD_DB_HOST", "QD_DB_NAME", "QD_DB_USER"):
        monkeypatch.delenv(k, raising=False)
    assert entry.main(["downgrade", "0002"]) == 1 and "DB_NOT_CONFIGURED" in capsys.readouterr().err


def test_on_postgres_a_step_down_that_cannot_get_its_lock_gives_up_and_changes_nothing(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    if engine.dialect.name != "postgresql":
        pytest.skip("the lock timeout is set on Postgres only")
    from sqlalchemy.exc import OperationalError

    monkeypatch.setattr(migrate, "LOCK_TIMEOUT_S", 1)
    holder = engine.connect()
    tx = holder.begin()
    holder.execute(text("LOCK TABLE order_events IN ACCESS SHARE MODE"))  # a reader DROP INDEX must wait for
    try:
        with pytest.raises(OperationalError):
            migrate.downgrade(engine, "0002")
    finally:
        tx.rollback()
        holder.close()
    assert migrate.current(engine) == "0003" and INDEX in _indexes(engine)
