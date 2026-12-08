"""Run the Alembic migrations from code (the image has no alembic.ini).

- `upgrade(engine)` and `at_head(engine)` as before.
- `ahead_of_image(engine)`: the database carries a revision this image does not know, so a newer image migrated it.
  The entry point stops with DB_AHEAD_OF_IMAGE instead of an Alembic traceback.
- `downgrade(engine, target)`: steps the schema back to `target` so an older image can start (a rollback). It refuses
  an unknown or not-older target, a database ahead of this image, and any step whose migration does not declare
  `down_keeps_data = True`, so a rollback never drops rows.
"""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import Script, ScriptDirectory
from sqlalchemy.engine import Engine

SCRIPT_LOCATION = Path(__file__).resolve().parent / "migrations"
LOCK_TIMEOUT_S = 10  # a step-down that cannot take its lock in this time fails (exit 1) and changes nothing


class DowngradeError(RuntimeError):
    """`downgrade` will not run. `code` is a fixed word for the log and the exit."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _config() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(SCRIPT_LOCATION))
    return cfg


def _script() -> ScriptDirectory:
    return ScriptDirectory.from_config(_config())


def current(engine: Engine) -> str | None:
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def head() -> str:
    heads = _script().get_heads()
    if len(heads) != 1:  # a branched history is a build error; never pick one
        raise DowngradeError("MULTIPLE_HEADS")
    return heads[0]


def known(revision: str) -> bool:
    return revision in {s.revision for s in _script().walk_revisions()}


def ahead_of_image(engine: Engine) -> bool:
    rev = current(engine)
    return rev is not None and not known(rev)


def upgrade(engine: Engine) -> None:
    cfg = _config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "head")


def at_head(engine: Engine) -> bool:
    return current(engine) == head()


def downgrade(engine: Engine, target: str) -> list[str]:
    """Step back to `target`; returns the revisions undone, newest first (empty when already there)."""
    script = _script()
    head()  # refuses a branched history
    if not known(target):
        raise DowngradeError("UNKNOWN_TARGET")
    rev = current(engine)
    if rev is None:
        raise DowngradeError("DB_EMPTY")
    if not known(rev):
        raise DowngradeError("DB_AHEAD_OF_IMAGE")
    if rev == target:
        return []
    steps: list[Script] = []  # the database's revision back to (not including) the target, newest first
    step: Script | None = script.get_revision(rev)
    while step is not None and step.revision != target:
        steps.append(step)
        down = step.down_revision
        step = script.get_revision(down) if isinstance(down, str) else None  # None: the root, or a merge point
    if step is None:
        raise DowngradeError("TARGET_NOT_BEHIND")
    if any(getattr(s.module, "down_keeps_data", False) is not True for s in steps):
        raise DowngradeError("DOWN_LOSES_DATA")
    undone = [s.revision for s in steps]
    cfg = _config()
    with engine.begin() as conn:
        if conn.dialect.name == "postgresql":  # a DROP INDEX waits for open readers of the table: never for long
            conn.exec_driver_sql(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT_S}s'")
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, target)
    return undone
