"""Local development OIDC-style token issuer.

Issues RS256 JWTs with the same claim shape as Entra ID access tokens (``oid``, ``sub``, ``preferred_username``,
``aud``, ``iss``). Settings refuse to enable it in staging/production. The signing key is persisted under
``FP_DEV_STATE_DIR`` so tokens survive restarts; the directory is git-ignored.
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey

KEY_FILE = "dev_signing_key.pem"
DEMO_USERS_FILE = "demo-users.json"


class DevIssuer:
    def __init__(self, issuer: str, audience: str, ttl_seconds: int, state_dir: Path | None) -> None:
        self.issuer = issuer
        self.audience = audience
        self.ttl_seconds = ttl_seconds
        self.state_dir = state_dir
        self._private_key = self._load_or_create_key()
        self.kid = "dev-" + str(uuid.uuid5(uuid.NAMESPACE_URL, self.public_pem.decode()))[:8]

    def _load_or_create_key(self) -> RSAPrivateKey:
        path = self.state_dir / KEY_FILE if self.state_dir else None
        if path and path.exists():
            key = serialization.load_pem_private_key(path.read_bytes(), password=None)
            assert isinstance(key, RSAPrivateKey)
            return key
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
            path.chmod(0o600)
        return key

    @property
    def public_key(self) -> RSAPublicKey:
        return self._private_key.public_key()

    @property
    def public_pem(self) -> bytes:
        return self.public_key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)

    def jwks(self) -> dict[str, Any]:
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.public_key))
        jwk.update({"kid": self.kid, "use": "sig", "alg": "RS256"})
        return {"keys": [jwk]}

    def issue(self, *, oid: uuid.UUID, email: str, name: str = "", ttl_seconds: int | None = None) -> str:
        now = int(time.time())
        claims = {
            "iss": self.issuer,
            "aud": self.audience,
            "sub": str(oid),
            "oid": str(oid),
            "preferred_username": email,
            "name": name,
            "iat": now,
            "nbf": now,
            "exp": now + (ttl_seconds if ttl_seconds is not None else self.ttl_seconds),
            "scp": "access_as_user",
        }
        return jwt.encode(claims, self._private_key, algorithm="RS256", headers={"kid": self.kid})

    def demo_users(self) -> list[dict[str, Any]]:
        """Demo users written by the seed tool (deterministic ids), offered by the dev login page."""
        if not self.state_dir:
            return []
        path = self.state_dir / DEMO_USERS_FILE
        users: list[dict[str, Any]] = json.loads(path.read_text()) if path.exists() else []
        return users
