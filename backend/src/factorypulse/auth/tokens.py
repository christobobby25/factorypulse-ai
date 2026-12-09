"""Bearer token validation. Production: Entra ID (JWKS). Local/test: the dev issuer's RSA key, same claims.

Only RS256 is accepted; ``alg=none`` and HMAC tokens are rejected regardless of their contents.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import jwt
from jwt import PyJWKClient

from factorypulse.auth.dev_issuer import DevIssuer
from factorypulse.core.config import Settings
from factorypulse.core.errors import UnauthorizedError

ALGORITHMS = ["RS256"]


@dataclass(frozen=True)
class TokenClaims:
    oid: uuid.UUID
    subject: str
    email: str | None
    raw: dict[str, Any]


class TokenValidator:
    def __init__(self, settings: Settings, dev_issuer: DevIssuer | None) -> None:
        self.settings = settings
        self.dev_issuer = dev_issuer
        self._jwks = PyJWKClient(settings.auth_jwks_url, cache_keys=True) if settings.auth_jwks_url else None

    def _signing_key(self, token: str) -> Any:
        if self._jwks is not None:
            return self._jwks.get_signing_key_from_jwt(token).key
        if self.dev_issuer is not None:
            return self.dev_issuer.public_key
        raise UnauthorizedError("No token signing keys configured")

    def validate(self, token: str) -> TokenClaims:
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") not in ALGORITHMS:
                raise UnauthorizedError("Unsupported token algorithm")
            claims = jwt.decode(
                token,
                key=self._signing_key(token),
                algorithms=ALGORITHMS,
                audience=self.settings.auth_audience,
                issuer=self.settings.auth_issuer,
                options={"require": ["exp", "iat", "iss", "aud", "sub", "oid"]},
                leeway=30,
            )
        except UnauthorizedError:
            raise
        except jwt.PyJWTError as exc:
            raise UnauthorizedError("Invalid or expired token") from exc
        try:
            oid = uuid.UUID(str(claims["oid"]))
        except ValueError as exc:
            raise UnauthorizedError("Invalid object id claim") from exc
        email = claims.get("preferred_username") or claims.get("email")
        return TokenClaims(oid=oid, subject=str(claims["sub"]), email=email, raw=claims)
