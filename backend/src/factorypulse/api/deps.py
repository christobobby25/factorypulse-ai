"""FastAPI dependencies: authentication → principal → tenant-scoped transaction (one per request)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Header, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from factorypulse.auth.tokens import TokenValidator
from factorypulse.core.db import Database
from factorypulse.core.errors import PreconditionRequiredError, UnauthorizedError, ValidationProblem
from factorypulse.core.logging import org_id_var, request_id_var, user_id_var
from factorypulse.core.ratelimit import Limiters
from factorypulse.core.telemetry import current_trace_id
from factorypulse.domain import break_glass
from factorypulse.domain.context import Ctx, load_principal

bearer = HTTPBearer(auto_error=False, description="Entra ID (or local dev issuer) access token")


def get_db(request: Request) -> Database:
    db: Database = request.app.state.db
    return db


async def get_ctx(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    db: Annotated[Database, Depends(get_db)],
) -> AsyncIterator[Ctx]:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise UnauthorizedError("Bearer token required")
    validator: TokenValidator = request.app.state.token_validator
    claims = validator.validate(credentials.credentials)
    limiters: Limiters = request.app.state.limiters
    limiters.check_user(str(claims.oid), request.method)  # before any database work
    async with db.sessionmaker() as session, session.begin():
        principal = await load_principal(session, claims.oid)
        limiters.check_org(str(principal.org_id))
        org_id_var.set(str(principal.org_id))
        user_id_var.set(str(principal.user_id))
        # Context vars set here do not flow back to the HTTP middleware (separate task); request.state does.
        request.state.org_id = str(principal.org_id)
        request.state.user_id = str(principal.user_id)
        ctx = Ctx(
            db=db,
            session=session,
            principal=principal,
            request_id=request_id_var.get(),
            trace_id=current_trace_id(),
        )
        glass = request.headers.get(break_glass.HEADER)
        if glass:  # a platform admin acting read-only inside another organization (M9)
            ctx = await break_glass.resolve(ctx, glass, request.method, request.url.path)
            request.state.org_id = str(ctx.org_id)
        yield ctx


# scope="function": the transaction commits when the endpoint returns, before the response is sent. With the
# default ("request") scope FastAPI sends the response first, so a client could read its own write before the
# commit and not find it (found by the M9 break-glass e2e test).
CtxDep = Annotated[Ctx, Depends(get_ctx, scope="function")]


def if_match_version(if_match: Annotated[str | None, Header(alias="If-Match")] = None) -> int:
    """Parse ``If-Match: "<version>"`` (weak or strong ETag). Required on mutating endpoints."""
    if if_match is None:
        raise PreconditionRequiredError()
    value = if_match.strip().removeprefix("W/").strip('"')
    try:
        return int(value)
    except ValueError as exc:
        raise ValidationProblem('If-Match must be the resource ETag, e.g. "3"') from exc


IfMatch = Annotated[int, Depends(if_match_version)]
