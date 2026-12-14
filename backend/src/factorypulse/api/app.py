"""FastAPI application factory."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from factorypulse.api.routers import (
    agents,
    approvals,
    assets,
    break_glass,
    dashboards,
    dev_auth,
    identity,
    integrations,
    maintenance,
    notifications,
    operations,
    production,
    quality,
    simulator,
    stream,
    supply,
    system,
    twin,
)
from factorypulse.auth.dev_issuer import DevIssuer
from factorypulse.auth.tokens import TokenValidator
from factorypulse.core.config import Settings, get_settings
from factorypulse.core.db import Database
from factorypulse.core.errors import ProblemError, install_problem_handlers, problem_response
from factorypulse.core.ids import uuid7
from factorypulse.core.logging import configure_logging, org_id_var, request_id_var, user_id_var
from factorypulse.core.ratelimit import Limit, Limiters, Policy
from factorypulse.core.telemetry import configure_from_settings, instrument_app

log = logging.getLogger("factorypulse.api")
API_PREFIX = "/api/v1"


def _client_ip(request: Request, trust_forwarded: bool) -> str:
    if trust_forwarded:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.service_name, settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.db = Database(settings)
        log.info("api started", extra={"environment": settings.environment})
        yield
        await app.state.db.dispose()

    app = FastAPI(
        title="FactoryPulse AI API",
        version="0.1.0",
        description="Multi-tenant manufacturing intelligence platform. See docs/architecture/05-api-spec.md.",
        lifespan=lifespan,
        openapi_url=f"{API_PREFIX}/openapi.json",
        docs_url=f"{API_PREFIX}/docs",
        redoc_url=None,
    )
    app.state.settings = settings
    dev_issuer = (
        DevIssuer(
            settings.auth_issuer,
            settings.auth_audience,
            settings.dev_token_ttl_seconds,
            settings.dev_state_dir,
        )
        if settings.dev_auth_enabled
        else None
    )
    app.state.dev_issuer = dev_issuer
    app.state.token_validator = TokenValidator(settings, dev_issuer)

    install_problem_handlers(app)
    burst = settings.rate_limit_burst_factor
    limiters = Limiters(
        Policy(
            enabled=settings.rate_limit_enabled,
            ip=Limit.per_second(settings.rate_limit_ip_rps, burst),
            user_read=Limit.per_second(settings.rate_limit_user_read_rps, burst),
            user_write=Limit.per_second(settings.rate_limit_user_write_rps, burst),
            org=Limit.per_second(settings.rate_limit_org_rps, burst),
        )
    )
    app.state.limiters = limiters
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "If-Match", "Idempotency-Key", "X-FP-Break-Glass"],
        expose_headers=["ETag", "Location"],
    )

    @app.middleware("http")
    async def request_context(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        incoming = request.headers.get("x-request-id", "")
        rid = incoming if 0 < len(incoming) <= 64 and incoming.isprintable() else str(uuid7())
        token = request_id_var.set(rid)
        started = time.perf_counter()
        try:
            if request.url.path not in ("/healthz", "/readyz"):
                try:
                    limiters.check_ip(_client_ip(request, settings.rate_limit_trust_forwarded))
                except ProblemError as exc:  # middleware runs outside the exception handlers
                    refused = problem_response(request, exc)
                    refused.headers["X-Request-ID"] = rid
                    return refused
            response = await call_next(request)
            response.headers["X-Request-ID"] = rid
            if request.url.path not in ("/healthz", "/readyz"):
                org_id_var.set(getattr(request.state, "org_id", None))
                user_id_var.set(getattr(request.state, "user_id", None))
                log.info(
                    "request",
                    extra={
                        "method": request.method,
                        "path": request.url.path,
                        "status": response.status_code,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                    },
                )
            return response
        finally:
            request_id_var.reset(token)
            org_id_var.set(None)
            user_id_var.set(None)

    app.include_router(system.router)
    app.include_router(identity.router, prefix=API_PREFIX)
    app.include_router(assets.router, prefix=API_PREFIX)
    app.include_router(operations.router, prefix=API_PREFIX)
    app.include_router(agents.router, prefix=API_PREFIX)
    app.include_router(approvals.router, prefix=API_PREFIX)
    app.include_router(maintenance.router, prefix=API_PREFIX)
    app.include_router(production.router, prefix=API_PREFIX)
    app.include_router(quality.router, prefix=API_PREFIX)
    app.include_router(supply.router, prefix=API_PREFIX)
    app.include_router(twin.router, prefix=API_PREFIX)
    app.include_router(dashboards.router, prefix=API_PREFIX)
    app.include_router(simulator.router, prefix=API_PREFIX)
    app.include_router(system.api_router, prefix=API_PREFIX)
    app.include_router(notifications.router, prefix=API_PREFIX)
    app.include_router(break_glass.router, prefix=API_PREFIX)
    app.include_router(integrations.router, prefix=API_PREFIX)
    app.include_router(stream.router, prefix=API_PREFIX)
    if dev_issuer is not None:
        app.include_router(dev_auth.router, prefix=API_PREFIX)

    configure_from_settings(settings)
    instrument_app(app)
    return app


def app_factory() -> FastAPI:
    """Entry point for `uvicorn --factory factorypulse.api.app:app_factory`."""
    return create_app()
