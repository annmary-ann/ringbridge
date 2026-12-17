"""FastAPI application factory."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import text

from ringbridge_server import __version__, outbox, postcall, reconcile, recordings
from ringbridge_server.api import (
    agents,
    callbacks,
    calls,
    internal_auth,
    livekit_webhooks,
    project,
    telephony,
)
from ringbridge_server.api import (
    outbox as outbox_api,
)
from ringbridge_server.api import (
    webhooks as webhook_api,
)
from ringbridge_server.db import make_engine, make_sessionmaker
from ringbridge_server.migrate import head_revision
from ringbridge_server.settings import Settings, get_settings
from ringbridge_server.telephony import LiveKitSip, SipControl

log = logging.getLogger("ringbridge.server")

READY_TIMEOUT_S = 2.0


def create_app(
    settings: Settings | None = None,
    *,
    sip: SipControl | None = None,
    egress: recordings.Egress | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    engine = make_engine(settings)
    sip = sip or LiveKitSip(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        log.info("server starting", extra={"version": __version__})
        loop_task = None
        dispatch_task = None
        if settings.sip_reconcile_interval_s > 0:
            loop_task = asyncio.create_task(
                reconcile.run_forever(maker, sip, settings.sip_reconcile_interval_s)
            )
        if settings.outbox_dispatch_interval_s > 0:
            dispatch_task = asyncio.create_task(
                outbox.run_forever(
                    maker,
                    settings.outbox_dispatch_interval_s,
                    max_attempts=settings.outbox_max_attempts,
                    timeout_s=settings.outbox_timeout_s,
                    backoff_base_s=settings.outbox_backoff_base_s,
                    allow_private=settings.webhook_allow_private,
                )
            )
        postcall_task = None
        if settings.postcall_interval_s > 0:
            postcall_task = asyncio.create_task(
                postcall.run_forever(
                    maker,
                    settings.postcall_interval_s,
                    timeout_s=settings.postcall_timeout_s,
                    max_attempts=settings.postcall_max_attempts,
                )
            )
        sweep_task = None
        if settings.recording_sweep_interval_s > 0:
            sweep_task = asyncio.create_task(
                recordings.run_forever(maker, settings, settings.recording_sweep_interval_s)
            )
        yield
        tasks = [t for t in (loop_task, dispatch_task, postcall_task, sweep_task) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await sip.aclose()
        await engine.dispose()

    app = FastAPI(
        title="Ringbridge control plane",
        version=__version__,
        summary="Agents, phone numbers, calls and their history.",
        license_info={"name": "Apache-2.0", "identifier": "Apache-2.0"},
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.engine = engine
    maker = make_sessionmaker(engine)
    app.state.sessionmaker = maker
    app.state.sip = sip
    app.state.egress = egress or recordings.LiveKitEgress(settings)
    app.state.schema_head = head_revision()

    app.middleware("http")(_request_context)
    app.add_exception_handler(agents.SpecRejectedError, agents.spec_rejected_handler)
    app.include_router(agents.router)
    app.include_router(calls.public)
    app.include_router(calls.internal)
    app.include_router(telephony.trunks)
    app.include_router(telephony.numbers)
    app.include_router(internal_auth.router)
    app.include_router(livekit_webhooks.router)
    app.include_router(webhook_api.router)
    app.include_router(outbox_api.router)
    app.include_router(project.router)
    app.include_router(callbacks.router)

    @app.get("/healthz", tags=["ops"], summary="Liveness: the process is up")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get(
        "/readyz",
        tags=["ops"],
        summary="Readiness: the database answers and its schema is up to date",
        responses={503: {"description": "Not ready"}},
    )
    async def readyz() -> JSONResponse:
        expected: str = app.state.schema_head
        try:
            async with asyncio.timeout(READY_TIMEOUT_S), engine.connect() as conn:
                current = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        except Exception as e:  # any failure means "not ready"; the reason is in the body
            log.warning("readiness check failed", extra={"error": type(e).__name__})
            return _not_ready(f"database unavailable ({type(e).__name__})")
        if current != expected:
            return _not_ready(f"schema at {current}, expected {expected}: run migrations")
        return JSONResponse({"status": "ready", "schema": current})

    return app


def _not_ready(reason: str) -> JSONResponse:
    return JSONResponse(
        {"status": "not_ready", "reason": reason},
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
    )


async def _request_context(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Give every request an id (kept if the caller sent one) and log one line per request."""
    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
    start = time.perf_counter()
    response = await call_next(request)
    response.headers["x-request-id"] = request_id
    if request.url.path not in ("/healthz", "/readyz"):
        log.info(
            "request",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "duration_ms": round((time.perf_counter() - start) * 1000, 1),
            },
        )
    return response
