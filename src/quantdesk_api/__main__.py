"""`python -m quantdesk_api [serve|migrate|anchor|digest|jwks|clear-page-lost|downgrade <rev>]`: the image's one entry
point (default `serve`).

`downgrade <rev>` steps the schema back so an older image can start (qd-rollback runs it with the newer image).
`clear-page-lost [--through <last_at>]` is the owner's: it removes the record of a lost priority-5 page that holds
`qd-api-page-lost` failed (`page_lost.py`), once the owner has found out what the lost page meant to say, and only when
`<last_at>` is the record's own. Without it, it prints the record and clears nothing. It needs no database or policy
file."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping, Sequence

import uvicorn
from alembic.util.exc import CommandError
from quantdesk_core.alerts import Alerts
from quantdesk_core.config import ConfigError, read_secret
from quantdesk_core.hc import HealthChecks
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from quantdesk_api import alerts_relay, audit, contracts, jobs, logs, migrate, page_lost, quiet
from quantdesk_api.alerts_flush import AlertsFlush
from quantdesk_api.app import create_app
from quantdesk_api.config import SECRET_HC, Runtime, StartupError, database_url, load_config
from quantdesk_api.control import FALLBACK_FILE
from quantdesk_api.db import make_engine, make_sessionmaker
from quantdesk_api.desk_watch import DeskWatch
from quantdesk_api.jobs import ANCHORS_FILE
from quantdesk_api.state import AppState
from quantdesk_api.timeutil import utcnow

COMMANDS = ("serve", "migrate", "anchor", "digest", "jwks", "clear-page-lost", "downgrade")


def build_state(environ: Mapping[str, str], runtime: Runtime) -> AppState:
    config = load_config(runtime.config_path)
    try:
        digest = contracts.assert_bundle()
    except Exception as e:
        raise StartupError("CONTRACT_MISMATCH") from e
    engine = make_engine(database_url(environ, runtime.secrets_dir))
    return AppState(runtime, config, make_sessionmaker(engine), utcnow, digest)


def _pagers(runtime: Runtime) -> tuple[Alerts | None, HealthChecks | None]:
    """The anchor and digest jobs' pager, under their own role (`jobs.ROLE`, core 0.3.1 `owner`), and dead-man."""
    alerts = hc = None
    try:
        alerts = quiet.on(
            Alerts.from_secrets(
                runtime.data_dir / "alerts", runtime.secrets_dir, proxy=runtime.proxy_url, owner=jobs.ROLE
            ),
            runtime.quiet_hours,
            utcnow,
        )
    except ConfigError:
        logs.log_event("job", outcome="no_pager")
    try:
        hc = HealthChecks(read_secret(SECRET_HC, runtime.secrets_dir), "api", proxy=runtime.proxy_url)
    except ConfigError:
        logs.log_event("job", outcome="no_deadman")
    return alerts, hc


def build_watch(state: AppState) -> DeskWatch | None:
    """The desk watch for `serve`, pinging with the api's existing ping key (`qd_hc_ping_key`). Without the key the api
    still serves (kill and disarm must keep working); the checks then get no pings and healthchecks.io pages."""
    runtime = state.runtime
    try:
        hc = HealthChecks(read_secret(SECRET_HC, runtime.secrets_dir), "api", proxy=runtime.proxy_url)
    except ConfigError:
        logs.log_event("desk_watch", outcome="no_deadman")
        return None
    return DeskWatch(state, hc, pager=lambda: alerts_relay.alerts_for(state))


def build_flush(state: AppState) -> AlertsFlush:
    """The periodic flush of the pager spools for `serve`, on the api's one `Alerts` (role `api`), shared with the relay
    (`alerts_relay.alerts_for`). A pager that cannot be built is logged and tried again each round, not a reason to
    stop serving (kill and disarm must work)."""
    return AlertsFlush(state, lambda: alerts_relay.alerts_for(state))


def downgrade_engine(environ: Mapping[str, str], runtime: Runtime) -> Engine:
    """The database alone: a step-down must not depend on the policy file or the contracts, which a rollback may be
    replacing at the same time."""
    return make_engine(database_url(environ, runtime.secrets_dir))


def _downgrade(runtime: Runtime, target: str) -> int:
    """Exit 0: done or already there. 2: refused, nothing changed. 1: the database could not be reached or the step
    failed (rolled back with its transaction). Any non-zero exit means: do not swap the image."""
    try:
        engine = downgrade_engine(os.environ, runtime)
        undone = migrate.downgrade(engine, target)
    except migrate.DowngradeError as e:
        logs.log_event("downgrade", outcome="refused", code=e.code, target=target)
        print(e.code, file=sys.stderr)
        return 2
    except StartupError as e:
        return jobs.main_error(e.code)
    except (SQLAlchemyError, CommandError) as e:
        logs.log_event("downgrade", outcome="failed", code="DB_ERROR", target=target, error=type(e).__name__)
        print("DB_ERROR", file=sys.stderr)
        return 1
    logs.log_event("downgrade", outcome="done", target=target, undone=undone)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "serve"
    logs.configure()
    init = args == ["serve", "--init"]
    down = cmd == "downgrade" and len(args) == 2 and re.fullmatch(r"[0-9A-Za-z_]{1,32}", args[1]) is not None
    through = cmd == "clear-page-lost" and len(args) == 3 and args[1] == "--through" and len(args[2]) <= 64
    if (
        cmd not in COMMANDS
        or (len(args) > 1 and not init and not down and not through)
        or (cmd == "downgrade" and not down)
    ):
        print(f"usage: python -m quantdesk_api [{'|'.join(COMMANDS)}] (downgrade takes one revision)", file=sys.stderr)
        return 2
    runtime = Runtime.from_environ(os.environ)
    if cmd == "downgrade":
        return _downgrade(runtime, args[1])
    if cmd == "clear-page-lost":
        return page_lost.clear(runtime.data_dir, args[2] if through else None)
    try:
        state = build_state(os.environ, runtime)
        engine = state.session_factory.kw["bind"]
        if migrate.ahead_of_image(engine):  # a newer image migrated it: step it down with that image first
            raise StartupError("DB_AHEAD_OF_IMAGE")
        if cmd in ("serve", "migrate"):
            migrate.upgrade(engine)
        elif not migrate.at_head(engine):
            raise StartupError("DB_NOT_AT_HEAD")
        if cmd == "migrate":
            return 0
        if init:  # the one place the journals are created: only when absent, only when asked
            for name, what in ((FALLBACK_FILE, "fallback"), (ANCHORS_FILE, "anchors")):
                made = audit.init_journal(runtime.data_dir / name, {"init": what, "at": state.now().isoformat()})
                logs.log_event("init", journal=what, created=made)
        if cmd == "serve":
            host = "0.0.0.0"  # noqa: S104 — the container's own network; the compose file publishes nothing
            # One process: uvicorn is given the app object and no `workers`, so it cannot fork more (it needs an import
            # string for that), and the desk watch in the lifespan runs once; its file lock covers any second process.
            uvicorn.run(
                create_app(state, build_watch(state), build_flush(state)),
                host=host,
                port=8000,
                log_config=None,
                access_log=False,
                server_header=False,
                timeout_graceful_shutdown=5,  # open /sse streams do not hold a stop; the app's shutdown then runs
            )
            return 0
        if cmd == "jwks":
            return jobs.run_jwks(state)
        alerts, hc = _pagers(runtime)
        return jobs.run_anchor(state, alerts, hc) if cmd == "anchor" else jobs.run_digest(state, alerts, hc)
    except StartupError as e:
        return jobs.main_error(e.code)


if __name__ == "__main__":
    raise SystemExit(main())
