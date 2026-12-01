"""FastAPI application factory: logging, error handlers, request-id middleware,
routers, and the worker lifespan."""

import logging
import re
import time
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request

from app.config import get_settings
from app.db import make_engine, make_session_factory
from app.errors import register_exception_handlers
from app.logging import bind_context, configure_logging, reset_context
from app.routers import health, reply, reviews, rules, stats, tickets, webhooks
from app.services.worker import Worker

log = logging.getLogger("app.request")

# A client-supplied X-Request-ID is copied onto every log line of the request and
# echoed back, so only short, plain ids are kept (UUIDs, hex, ULIDs, trace ids).
# Anything longer or with other characters is replaced with a fresh id rather
# than written to the logs.
_REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")


def resolve_request_id(supplied: str | None) -> str:
    """Return the caller's request id when it is safe to log, else a new one."""
    if supplied is not None and _REQUEST_ID.fullmatch(supplied):
        return supplied
    return uuid4().hex


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    worker: Worker | None = None
    if settings.worker_enabled:
        worker = Worker(settings, app.state.session_factory)
        worker.start()
    # Published so the readiness probe can report the shared breaker state.
    app.state.worker = worker
    try:
        yield
    finally:
        if worker is not None:
            worker.stop()


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)

    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine)

    app = FastAPI(title="ticket-triage", lifespan=lifespan)
    app.state.engine = engine
    app.state.session_factory = session_factory

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request_id = resolve_request_id(request.headers.get("X-Request-ID"))
        token = bind_context(request_id=request_id, route=request.url.path)
        started = time.monotonic()
        try:
            response = await call_next(request)
        finally:
            reset_context(token)
        duration_ms = int((time.monotonic() - started) * 1000)
        response.headers["X-Request-ID"] = request_id
        log.info(
            "request completed",
            extra={
                "request_id": request_id,
                "route": request.url.path,
                "method": request.method,
                "status_code": response.status_code,
                "duration_ms": duration_ms,
            },
        )
        return response

    register_exception_handlers(app)
    app.include_router(health.router)
    app.include_router(tickets.router)
    app.include_router(webhooks.router)
    app.include_router(reviews.router)
    app.include_router(reply.router)
    app.include_router(rules.router)
    app.include_router(stats.router)
    return app


app = create_app()
