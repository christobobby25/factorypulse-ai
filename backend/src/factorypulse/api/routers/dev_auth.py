"""Local development login. Mounted only when FP_DEV_AUTH_ENABLED is true, which settings forbid in
staging/production. It issues tokens for any registered object id, which is acceptable only locally."""

import uuid
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, EmailStr

from factorypulse.auth.dev_issuer import DevIssuer

router = APIRouter(prefix="/dev-auth", tags=["dev-auth"])


class TokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    oid: uuid.UUID
    email: EmailStr
    name: str = ""


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "Bearer"  # noqa: S105 - OAuth token type, not a secret
    expires_in: int


def _issuer(request: Request) -> DevIssuer:
    issuer: DevIssuer = request.app.state.dev_issuer
    return issuer


@router.get("/users")
async def demo_users(request: Request) -> list[dict[str, Any]]:
    """Demo identities written by `fp-seed` (one per role per organization)."""
    return _issuer(request).demo_users()


@router.post("/token", response_model=TokenResponse)
async def token(request: Request, body: TokenRequest) -> Any:
    issuer = _issuer(request)
    return {
        "access_token": issuer.issue(oid=body.oid, email=str(body.email), name=body.name),
        "expires_in": issuer.ttl_seconds,
    }


@router.get("/.well-known/jwks.json")
async def jwks(request: Request) -> dict[str, Any]:
    return _issuer(request).jwks()
