"""The FastAPI application: routes and their auth, nothing else.

Auth model, by route:

  machine key (HMAC)   POST /ingest/{doc}, POST /internal/alerts; and, when the key's scope
                       lists the read, every GET below
  machine key only     POST /control/auto_arm (the key's `control` scope lists `auto_arm`; the owner's token is not
                       accepted): the one request a night for the automatic paper arming, which carries no limit
  owner (Access JWT)   POST /control/{arm,disarm,kill,kill_clear,standing_grant,standing_revoke} (a machine key on
                       these is refused; arm, kill_clear and standing_grant also need the step-up code in
                       `x-qd-step-up`; standing_revoke, like disarm, needs none); and every GET below
  nobody               GET /livez (the container health check; answers up or down and nothing else)
  machine key only     GET /metrics (scope `metrics`; the owner's token is not accepted)

Every response carries `x-qd-request-id`: the caller's, when it sent a plain token, else one minted here.

  reads: /api/focus /api/edition/{date} /control/state /snapshot/{engine} /orders /positions /audit /audit/verify
         /tca /drift /health /sse /readiness /calendar /deliveries /decisions
"""

from __future__ import annotations

import contextlib
import datetime as dt
import logging
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from quantdesk_api import alerts_relay, audit, control, desk, health, ingest, metrics, migrate, reads, sse, standing
from quantdesk_api.alerts_flush import AlertsFlush
from quantdesk_api.desk_watch import DeskWatch
from quantdesk_api.errors import ApiError, unauthorized
from quantdesk_api.logs import REQUEST_ID_HEADER, log_event, request_id, request_id_from
from quantdesk_api.metrics import Metrics
from quantdesk_api.security import (
    Owner,
    has_machine_headers,
    machine_auth,
    owner_auth,
    read_auth,
    read_body,
    still_authorized,
)
from quantdesk_api.state import AppState

SMALL_BODY = 16_384
NO_STORE = {"cache-control": "no-store", "x-content-type-options": "nosniff"}
_RID_HEADER = REQUEST_ID_HEADER.encode()


class _Req(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def parse[M: BaseModel](model: type[M], body: bytes) -> M:
    try:
        return model.model_validate_json(body)
    except ValidationError as e:
        errs = [f"/{'/'.join(str(p) for p in x['loc'])}: {x['type']}" for x in e.errors()]
        raise ApiError(422, "INVALID", errors=errs) from e


def reply(status: int, body: dict[str, Any]) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers=NO_STORE)


class _Edge:
    """A pure ASGI middleware around every request:

    * the request id: the caller's `x-qd-request-id` when it is a plain token, else a new one; echoed on the response
      (errors and streams included) and present on every log line written while the request is served;
    * one JSON log line per request (method, path, status, ms; never the query);
    * the same no-store headers on every response, streaming ones included;
    * the request counted and timed for `/metrics`, under its route's template.
    """

    def __init__(self, app: ASGIApp, metrics: Metrics) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started, status = time.monotonic(), 500
        asked = next((v.decode("latin-1") for k, v in scope.get("headers", []) if k == _RID_HEADER), None)
        rid = request_id_from(asked)
        token = request_id.set(rid)

        async def wrapped(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != _RID_HEADER]
                present = {k.lower() for k, _ in headers}
                headers += [(k.encode(), v.encode()) for k, v in NO_STORE.items() if k.encode() not in present]
                headers.append((_RID_HEADER, rid.encode()))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, wrapped)
        finally:
            ms = (time.monotonic() - started) * 1000
            route = getattr(scope.get("route"), "path", None)
            self.metrics.observe(scope["method"], route if isinstance(route, str) else None, status, ms)
            log_event("request", method=scope["method"], path=scope["path"], status=status, ms=round(ms))
            request_id.reset(token)


def create_app(state: AppState, watch: DeskWatch | None = None, flush: AlertsFlush | None = None) -> FastAPI:
    """`watch` is the desk watch and `flush` the pager spools' periodic flush that `serve` builds; each runs in its
    own thread from startup to shutdown. Tests leave them out, so neither runs unless a test passes one."""
    hub = sse.Hub(state)  # the one poller behind every /sse client of this process

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if watch is not None:
            watch.start()
        if flush is not None:
            flush.start()
        try:
            yield
        finally:
            await hub.close()  # shutdown: stop the poller, end the open streams
            if watch is not None:
                await run_in_threadpool(watch.stop)  # a bounded join, off the event loop
            if flush is not None:
                await run_in_threadpool(flush.stop)

    app = FastAPI(title="quantdesk-api", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.sse_hub = hub
    app.state.desk_watch = watch
    app.state.alerts_flush = flush
    counters = Metrics()
    started = state.now()
    app.add_middleware(_Edge, metrics=counters)

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, e: ApiError) -> JSONResponse:
        return reply(e.status, e.body())

    @app.exception_handler(RequestValidationError)
    async def _bad_request(_: Request, e: RequestValidationError) -> JSONResponse:
        errs = [f"/{'/'.join(str(p) for p in x['loc'])}: {x['type']}" for x in e.errors()]
        return reply(422, ApiError(422, "INVALID", errors=errs).body())

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, e: Exception) -> JSONResponse:
        log_event("error", level=logging.ERROR, error=type(e).__name__)
        return reply(500, {"error": "INTERNAL", "codes": ["INTERNAL"]})

    # ---- machine writes --------------------------------------------------------------------------------------------

    @app.post("/ingest/{doc}")
    async def post_ingest(doc: str, request: Request) -> JSONResponse:
        body = await read_body(request, ingest.MAX_BODY)
        key = await run_in_threadpool(machine_auth, state, request, body)
        out = await run_in_threadpool(ingest.ingest, state, doc, body, key)
        return reply(out.http, out.body)

    @app.post("/internal/alerts")
    async def internal_alerts(request: Request) -> JSONResponse:
        body = await read_body(request, SMALL_BODY)
        key = await run_in_threadpool(machine_auth, state, request, body)
        if "alerts" not in key.scope.ingest:
            log_event("alert", outcome="refused", code="KEY_SCOPE", key_id=key.key_id)
            raise ApiError(403, "KEY_SCOPE")
        req = parse(alerts_relay.AlertIn, body)
        return reply(200, await run_in_threadpool(alerts_relay.relay, state, req, key.key_id))

    # ---- owner writes ----------------------------------------------------------------------------------------------

    async def _owned[M: BaseModel](request: Request, model: type[M]) -> tuple[Owner, M]:
        owner = await run_in_threadpool(owner_auth, state, request)  # refuses a machine key before anything else
        return owner, parse(model, await read_body(request, SMALL_BODY))

    @app.post("/control/arm")
    async def control_arm(request: Request) -> JSONResponse:
        owner, req = await _owned(request, control.ArmRequest)
        code = request.headers.get("x-qd-step-up")

        def act() -> dict[str, Any]:
            with state.session_factory() as s:
                return control.arm(state, s, owner, req, code)

        return reply(200, await run_in_threadpool(act))

    @app.post("/control/standing_grant")
    async def control_standing_grant(request: Request) -> JSONResponse:
        owner, req = await _owned(request, standing.GrantRequest)
        code = request.headers.get("x-qd-step-up")

        def act() -> dict[str, Any]:
            with state.session_factory() as s:
                return standing.grant(state, s, owner, req, code)

        return reply(200, await run_in_threadpool(act))

    @app.post("/control/standing_revoke")
    async def control_standing_revoke(request: Request) -> JSONResponse:
        owner, req = await _owned(request, standing.RevokeRequest)

        def act() -> dict[str, Any]:
            with state.session_factory() as s:
                return standing.revoke(state, s, owner, req)  # no code: off is easier than on

        return reply(200, await run_in_threadpool(act))

    @app.post("/control/auto_arm")
    async def control_auto_arm(request: Request) -> JSONResponse:
        """The nightly request for the automatic paper arming: a machine key with `auto_arm` in its `control` scope
        and nothing else. The owner's token is not an entry here, and the body carries no limit."""
        body = await read_body(request, SMALL_BODY)
        if not has_machine_headers(request):
            raise unauthorized()
        key = await run_in_threadpool(machine_auth, state, request, body)
        if "auto_arm" not in key.scope.control:
            log_event("auth", outcome="refused", code="KEY_SCOPE", reason="auto_arm_not_in_scope", key_id=key.key_id)
            raise ApiError(403, "KEY_SCOPE")
        req = parse(standing.AutoArmRequest, body)

        def act() -> dict[str, Any]:
            with state.session_factory() as s:
                return standing.auto_arm(state, s, key.key_id, req)

        return reply(200, await run_in_threadpool(act))

    @app.post("/control/disarm")
    async def control_disarm(request: Request) -> JSONResponse:
        owner, req = await _owned(request, control.DisarmRequest)

        def act() -> dict[str, Any]:
            with state.session_factory() as s:
                return control.disarm(state, s, owner, req)

        return reply(200, await run_in_threadpool(act))

    @app.post("/control/close_delivery")
    async def control_close_delivery(request: Request) -> JSONResponse:
        owner, req = await _owned(request, control.CloseDeliveryRequest)

        def act() -> dict[str, Any]:
            with state.session_factory() as s:
                return control.close_delivery(state, s, owner, req)

        return reply(200, await run_in_threadpool(act))

    @app.post("/control/kill")
    async def control_kill(request: Request) -> JSONResponse:
        owner, req = await _owned(request, control.KillRequest)

        def act() -> dict[str, Any]:
            with state.session_factory() as s:
                return standing.kill(state, s, owner, req)  # ends the yes when no kill file can be written

        return reply(200, await run_in_threadpool(act))

    @app.post("/control/kill_clear")
    async def control_kill_clear(request: Request) -> JSONResponse:
        owner, req = await _owned(request, control.KillClearRequest)
        code = request.headers.get("x-qd-step-up")

        def act() -> dict[str, Any]:
            with state.session_factory() as s:
                return control.kill_clear(state, s, owner, req, code)

        return reply(200, await run_in_threadpool(act))

    # ---- reads ----------------------------------------------------------------------------------------------------

    def _read(request: Request, name: str, fn: Callable[[Any], dict[str, Any]]) -> JSONResponse:
        read_auth(state, request, name)
        with state.session_factory() as s:
            return reply(200, fn(s))

    @app.get("/api/focus")
    def api_focus(request: Request) -> JSONResponse:
        return _read(request, "focus", reads.focus)

    @app.get("/api/edition/{day}")
    def api_edition(day: str, request: Request, kind: str = "options") -> JSONResponse:
        return _read(request, "edition", lambda s: reads.edition(s, day, kind))

    @app.get("/control/state")
    def get_control_state(request: Request) -> JSONResponse:
        return _read(request, "control", lambda s: standing.state_of(state, s))

    @app.get("/snapshot/{engine}")
    def get_snapshot(engine: str, request: Request) -> JSONResponse:
        return _read(request, "snapshot", lambda s: reads.snapshot_of(state, s, engine))

    @app.get("/orders")
    def get_orders(
        request: Request,
        engine: str | None = Query(default=None, pattern=r"^[a-z][a-z0-9_]{1,23}$"),
        intent_id: str | None = Query(default=None, pattern=r"^qd-[a-z][a-z0-9_]{1,23}-\d{8}-[0-9a-f]{16}$"),
        before_id: int | None = Query(default=None, ge=1),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> JSONResponse:
        return _read(request, "orders", lambda s: reads.orders(state, s, engine, intent_id, before_id, limit))

    @app.get("/positions")
    def get_positions(request: Request) -> JSONResponse:
        return _read(request, "positions", lambda s: reads.positions(state, s))

    @app.get("/audit")
    def get_audit(
        request: Request,
        before_seq: int | None = Query(default=None, ge=1),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> JSONResponse:
        return _read(request, "audit", lambda s: reads.audit_rows(s, before_seq, limit))

    @app.get("/audit/verify")
    def get_audit_verify(request: Request) -> JSONResponse:
        def full(s: Any) -> dict[str, Any]:
            seq, head = audit.head(s)
            breaks = audit.verify(s)
            return {"ok": not breaks, "rows": seq, "head": head, "breaks": breaks}

        return _read(request, "audit", full)

    def _report_route(path: str, name: str, kind: str) -> None:
        def handler(
            request: Request,
            engine: str | None = Query(default=None, pattern=r"^[a-z][a-z0-9_]{1,23}$"),
            limit: int = Query(default=30, ge=1, le=100),
        ) -> JSONResponse:
            return _read(request, name, lambda s: reads.reports(s, kind, engine, limit))

        app.get(path)(handler)

    for _path, _name, _kind in (
        ("/tca", "tca", "tca"),
        ("/drift", "drift", "drift"),
        ("/attribution", "attribution", "attribution"),
        ("/replay", "replay", "replay_parity"),
        ("/gates", "gates", "gate"),
    ):
        _report_route(_path, _name, _kind)

    @app.get("/trades")
    def get_trades(
        request: Request,
        since: dt.datetime,
        engine: str | None = Query(default=None, pattern=r"^[a-z][a-z0-9_]{1,23}$"),
        limit: int = Query(default=200, ge=1, le=500),
    ) -> JSONResponse:
        if since.tzinfo is None:
            raise ApiError(422, "INVALID", errors=["/since: needs a time zone"])
        return _read(request, "trades", lambda s: reads.trades(state, s, engine, since, limit))

    @app.get("/readiness")
    def get_readiness(request: Request) -> JSONResponse:
        read_auth(state, request, "readiness")
        return reply(200, desk.readiness(state))

    @app.get("/calendar")
    def get_calendar(
        request: Request,
        start: str | None = Query(default=None, alias="from", max_length=10),
        end: str | None = Query(default=None, alias="to", max_length=10),
    ) -> JSONResponse:
        read_auth(state, request, "calendar")
        return reply(200, desk.calendar(state, start, end))

    @app.get("/deliveries")
    def get_deliveries(request: Request) -> JSONResponse:
        return _read(request, "deliveries", lambda s: desk.deliveries(state, s))

    @app.get("/decisions")
    def get_decisions(
        request: Request,
        engine: str = Query(pattern=r"^[a-z][a-z0-9_]{1,23}$"),
        day: str | None = Query(default=None, max_length=10),
    ) -> JSONResponse:
        return _read(request, "decisions", lambda s: desk.decisions(state, s, engine, day))

    @app.get("/health")
    def get_health(request: Request) -> JSONResponse:
        return _read(request, "health", lambda s: health.aggregate(state, s))

    @app.get("/metrics")
    def get_metrics(request: Request) -> JSONResponse:
        """Machine keys only, with `metrics` in the key's read scope; the owner's token is not an entry here."""
        if not has_machine_headers(request):
            raise unauthorized()
        key = machine_auth(state, request, b"")
        if "metrics" not in key.scope.read:
            log_event("auth", outcome="refused", code="KEY_SCOPE", reason="read_not_in_scope", key_id=key.key_id)
            raise ApiError(403, "KEY_SCOPE")
        live = {"subscribers": hub.subscribers, "polling": hub.polling, "polls": hub.polls}
        with state.session_factory() as s:
            return reply(200, metrics.document(state, s, counters, started, live))

    @app.get("/livez")
    def livez() -> JSONResponse:
        try:
            with state.session_factory() as s:
                s.execute(text("SELECT 1"))
        except Exception:  # noqa: BLE001
            return reply(503, {"status": "down"})
        return reply(200, {"status": "ok"})

    @app.get("/readyz")
    def readyz() -> JSONResponse:
        """Ready to serve: the database answers, the migrations are at head, and both journals exist. Distinct from
        /livez (the process is up): a deploy waits for this, the container health check does not."""
        checks = {"database": False, "migrations": False, "journals": False}
        try:
            with state.session_factory() as s:
                s.execute(text("SELECT 1"))
            checks["database"] = True
            checks["migrations"] = migrate.at_head(s.get_bind())  # type: ignore[arg-type]
        except Exception:  # noqa: BLE001
            log_event("readyz", outcome="not_ready", level=logging.WARNING)
        names = ("control-fallback.jsonl", "audit-anchors.jsonl")
        paths = [state.runtime.data_dir / n for n in names]
        checks["journals"] = all(p.is_file() and p.stat().st_size > 0 for p in paths)
        ready = all(checks.values())
        return reply(200 if ready else 503, {"status": "ready" if ready else "not_ready", "checks": checks})

    @app.get("/sse")
    async def get_sse(request: Request) -> StreamingResponse:
        who = await run_in_threadpool(read_auth, state, request, "sse")
        start = sse.parse_cursor(request.headers.get("last-event-id"))
        still = still_authorized(state, request, who, "sse")  # asked again while the stream is open

        async def stream() -> AsyncIterator[str]:
            async for chunk in hub.stream(start, request.is_disconnected, still):
                yield chunk

        return StreamingResponse(
            stream(), media_type="text/event-stream", headers={**NO_STORE, "x-accel-buffering": "no"}
        )

    return app
