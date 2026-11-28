"""The FastAPI application: routes and their auth, nothing else.

Auth model, by route:

  machine key (HMAC)   POST /ingest/{doc}, POST /lease/{acquire,renew,release}, GET /lease/{ref}; and, when the key's scope
                       lists the read, every GET below
  owner (Access JWT)   POST /control/{arm,disarm,kill,kill_clear} (a machine key on these is refused); and every GET below
  nobody               GET /livez (the container health check; answers up or down and nothing else)

  reads: /api/focus /api/edition/{date} /control/state /snapshot/{engine} /orders /positions /audit /audit/verify
         /tca /drift /health /sse
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from quantdesk_api import alerts_relay, audit, control, health, ingest, leases, reads, sse
from quantdesk_api.config import ACCOUNT_REF_FIELD
from quantdesk_api.errors import ApiError
from quantdesk_api.logs import log_event
from quantdesk_api.security import Machine, Owner, machine_auth, owner_auth, read_auth, read_body
from quantdesk_api.state import AppState

SMALL_BODY = 16_384
NO_STORE = {"cache-control": "no-store", "x-content-type-options": "nosniff"}


class _Req(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AcquireReq(_Req):
    account_ref: str = Field(pattern=ACCOUNT_REF_FIELD)
    holder: str = Field(pattern=leases.HOLDER_RE)
    ttl_s: int = Field(ge=1, le=3600)


class RenewReq(AcquireReq):
    token: int = Field(ge=1)


class ReleaseReq(_Req):
    account_ref: str = Field(pattern=ACCOUNT_REF_FIELD)
    holder: str = Field(pattern=leases.HOLDER_RE)
    token: int = Field(ge=1)


def parse[M: BaseModel](model: type[M], body: bytes) -> M:
    try:
        return model.model_validate_json(body)
    except ValidationError as e:
        errs = [f"/{'/'.join(str(p) for p in x['loc'])}: {x['type']}" for x in e.errors()]
        raise ApiError(422, "INVALID", errors=errs) from e


def reply(status: int, body: dict[str, Any]) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers=NO_STORE)


class _Edge:
    """A pure ASGI middleware: one JSON log line per request (method, path, status, ms; never the query) and the same
    no-store headers on every response, streaming ones included."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started, status = time.monotonic(), 500

        async def wrapped(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = list(message.get("headers", []))
                present = {k.lower() for k, _ in headers}
                headers += [(k.encode(), v.encode()) for k, v in NO_STORE.items() if k.encode() not in present]
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, wrapped)
        finally:
            log_event(
                "request",
                method=scope["method"],
                path=scope["path"],
                status=status,
                ms=round((time.monotonic() - started) * 1000),
            )


def create_app(state: AppState) -> FastAPI:
    app = FastAPI(title="quantdesk-api", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(_Edge)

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

    async def _leased[M: BaseModel](
        request: Request, model: type[M], act: Callable[[Machine, M], dict[str, Any]]
    ) -> JSONResponse:
        body = await read_body(request, SMALL_BODY)
        key = await run_in_threadpool(machine_auth, state, request, body)
        req = parse(model, body)
        ref = getattr(req, "account_ref")  # noqa: B009 — every lease request model has one
        if ref not in key.scope.lease:
            log_event("lease", outcome="key-scope", key_id=key.key_id)
            raise ApiError(403, "KEY_SCOPE")
        if ref not in state.config.account_refs:
            raise ApiError(422, "UNKNOWN_ACCOUNT_REF")
        rec = await run_in_threadpool(act, key, req)
        return reply(200, rec)

    @app.post("/internal/alerts")
    async def internal_alerts(request: Request) -> JSONResponse:
        body = await read_body(request, SMALL_BODY)
        key = await run_in_threadpool(machine_auth, state, request, body)
        if "alerts" not in key.scope.ingest:
            log_event("alert", outcome="key-scope", key_id=key.key_id)
            raise ApiError(403, "KEY_SCOPE")
        req = parse(alerts_relay.AlertIn, body)
        return reply(200, await run_in_threadpool(alerts_relay.relay, state, req, key.key_id))

    @app.post("/lease/acquire")
    async def lease_acquire(request: Request) -> JSONResponse:
        def act(_: Machine, r: AcquireReq) -> dict[str, Any]:
            with state.session_factory() as s:
                return leases.acquire(state, s, r.account_ref, r.holder, r.ttl_s)

        return await _leased(request, AcquireReq, act)

    @app.post("/lease/renew")
    async def lease_renew(request: Request) -> JSONResponse:
        def act(_: Machine, r: RenewReq) -> dict[str, Any]:
            with state.session_factory() as s:
                return leases.renew(state, s, r.account_ref, r.holder, r.token, r.ttl_s)

        return await _leased(request, RenewReq, act)

    @app.post("/lease/release")
    async def lease_release(request: Request) -> JSONResponse:
        def act(_: Machine, r: ReleaseReq) -> dict[str, Any]:
            with state.session_factory() as s:
                return leases.release(state, s, r.account_ref, r.holder, r.token)

        return await _leased(request, ReleaseReq, act)

    @app.get("/lease/{account_ref}")
    def lease_get(account_ref: str, request: Request) -> JSONResponse:
        key = machine_auth(state, request, b"")
        if account_ref not in key.scope.lease:
            raise ApiError(403, "KEY_SCOPE")
        with state.session_factory() as s:
            rec = leases.current(state, s, account_ref)
        if rec is None:
            raise ApiError(404, "NO_LEASE")
        return reply(200, rec)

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

    @app.post("/control/disarm")
    async def control_disarm(request: Request) -> JSONResponse:
        owner, req = await _owned(request, control.DisarmRequest)

        def act() -> dict[str, Any]:
            with state.session_factory() as s:
                return control.disarm(state, s, owner, req)

        return reply(200, await run_in_threadpool(act))

    @app.post("/control/kill")
    async def control_kill(request: Request) -> JSONResponse:
        owner, req = await _owned(request, control.KillRequest)

        def act() -> dict[str, Any]:
            with state.session_factory() as s:
                return control.kill(state, s, owner, req)

        return reply(200, await run_in_threadpool(act))

    @app.post("/control/kill_clear")
    async def control_kill_clear(request: Request) -> JSONResponse:
        owner, req = await _owned(request, control.KillClearRequest)

        def act() -> dict[str, Any]:
            with state.session_factory() as s:
                return control.kill_clear(state, s, owner, req)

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
        return _read(request, "control", lambda s: control.control_state(state, s))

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
        return _read(
            request, "orders", lambda s: reads.orders(s, engine, intent_id, before_id, limit, intent_id is not None)
        )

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

    @app.get("/tca")
    def get_tca(
        request: Request,
        engine: str | None = Query(default=None, pattern=r"^[a-z][a-z0-9_]{1,23}$"),
        limit: int = Query(default=30, ge=1, le=100),
    ) -> JSONResponse:
        return _read(request, "tca", lambda s: reads.reports(s, "tca", engine, limit))

    @app.get("/drift")
    def get_drift(
        request: Request,
        engine: str | None = Query(default=None, pattern=r"^[a-z][a-z0-9_]{1,23}$"),
        limit: int = Query(default=30, ge=1, le=100),
    ) -> JSONResponse:
        return _read(request, "drift", lambda s: reads.reports(s, "drift", engine, limit))

    @app.get("/health")
    def get_health(request: Request) -> JSONResponse:
        return _read(request, "health", lambda s: health.aggregate(state, s))

    @app.get("/livez")
    def livez() -> JSONResponse:
        try:
            with state.session_factory() as s:
                s.execute(text("SELECT 1"))
        except Exception:  # noqa: BLE001
            return reply(503, {"status": "down"})
        return reply(200, {"status": "ok"})

    @app.get("/sse")
    async def get_sse(request: Request) -> StreamingResponse:
        await run_in_threadpool(read_auth, state, request, "sse")
        start = sse.parse_cursor(request.headers.get("last-event-id"))

        async def stream() -> AsyncIterator[str]:
            async for chunk in sse.event_stream(state, start, request.is_disconnected):
                yield chunk

        return StreamingResponse(
            stream(), media_type="text/event-stream", headers={**NO_STORE, "x-accel-buffering": "no"}
        )

    return app
