"""RFC 9457 problem details and the exception hierarchy used across the domain layer."""

from __future__ import annotations

import math
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from factorypulse.core.logging import request_id_var

PROBLEM_BASE = "https://docs.factorypulse.dev/problems/"


class ProblemError(Exception):
    status: int = 500
    slug: str = "internal-error"
    title: str = "Internal server error"

    def __init__(self, detail: str | None = None, *, errors: list[dict[str, Any]] | None = None) -> None:
        super().__init__(detail or self.title)
        self.detail = detail
        self.errors = errors


class NotFoundError(ProblemError):
    """Also used for resources outside the caller's tenant or scope, so their existence is not leaked."""

    status, slug, title = 404, "not-found", "Resource not found"


class ForbiddenError(ProblemError):
    status, slug, title = 403, "forbidden", "Not permitted"


class UnauthorizedError(ProblemError):
    status, slug, title = 401, "unauthorized", "Authentication required"


class ConflictError(ProblemError):
    status, slug, title = 409, "conflict", "Conflict"


class SeparationOfDutiesError(ConflictError):
    slug, title = "separation-of-duties", "Separation of duties violation"


class PreconditionFailedError(ProblemError):
    status, slug, title = 412, "precondition-failed", "Resource version mismatch"


class PreconditionRequiredError(ProblemError):
    status, slug, title = 428, "precondition-required", "If-Match header required"


class ValidationProblem(ProblemError):
    status, slug, title = 422, "validation-error", "Request validation failed"


class RateLimitedError(ProblemError):
    status, slug, title = 429, "rate-limited", "Too many requests"

    def __init__(self, detail: str | None = None, *, retry_after: float = 1.0) -> None:
        super().__init__(detail)
        self.retry_after = retry_after


def _problem(
    request: Request,
    status: int,
    slug: str,
    title: str,
    detail: str | None,
    *,
    retry_after: float | None = None,
    **extra: Any,
) -> JSONResponse:
    body: dict[str, Any] = {
        "type": PROBLEM_BASE + slug,
        "title": title,
        "status": status,
        "instance": request.url.path,
        "request_id": request_id_var.get(),
    }
    if detail:
        body["detail"] = detail
    body.update({k: v for k, v in extra.items() if v is not None})
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else {}
    if retry_after is not None:
        headers["Retry-After"] = str(max(1, math.ceil(retry_after)))
    return JSONResponse(body, status_code=status, media_type="application/problem+json", headers=headers or None)


def problem_response(request: Request, exc: ProblemError) -> JSONResponse:
    retry = exc.retry_after if isinstance(exc, RateLimitedError) else None
    return _problem(request, exc.status, exc.slug, exc.title, exc.detail, errors=exc.errors, retry_after=retry)


def install_problem_handlers(app: FastAPI) -> None:
    @app.exception_handler(ProblemError)
    async def _handle_problem(request: Request, exc: ProblemError) -> JSONResponse:
        return problem_response(request, exc)

    @app.exception_handler(RequestValidationError)
    async def _handle_validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [{"loc": list(e.get("loc", ())), "msg": e.get("msg"), "type": e.get("type")} for e in exc.errors()]
        return _problem(request, 422, "validation-error", "Request validation failed", None, errors=errors)
