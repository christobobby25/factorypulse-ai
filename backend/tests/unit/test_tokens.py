import base64
import hashlib
import hmac
import json
import time
import uuid
from pathlib import Path

import jwt
import pytest

from factorypulse.auth.dev_issuer import DevIssuer
from factorypulse.auth.tokens import TokenValidator
from factorypulse.core.config import Environment, Settings
from factorypulse.core.errors import UnauthorizedError


@pytest.fixture
def issuer(tmp_path: Path) -> DevIssuer:
    return DevIssuer("https://dev-issuer.factorypulse.local", "api://factorypulse-api", 600, tmp_path)


@pytest.fixture
def validator(issuer: DevIssuer) -> TokenValidator:
    return TokenValidator(Settings(environment=Environment.TEST), issuer)


def _claims(**overrides: object) -> dict[str, object]:
    now = int(time.time())
    oid = str(uuid.uuid4())
    base: dict[str, object] = {
        "iss": "https://dev-issuer.factorypulse.local",
        "aud": "api://factorypulse-api",
        "sub": oid,
        "oid": oid,
        "iat": now,
        "exp": now + 600,
    }
    base.update(overrides)
    return {k: v for k, v in base.items() if v is not None}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def test_valid_token(issuer: DevIssuer, validator: TokenValidator) -> None:
    oid = uuid.uuid4()
    claims = validator.validate(issuer.issue(oid=oid, email="a@b.example"))
    assert claims.oid == oid and claims.email == "a@b.example"


def test_key_is_persisted_across_restarts(issuer: DevIssuer, tmp_path: Path) -> None:
    again = DevIssuer(issuer.issuer, issuer.audience, 600, tmp_path)
    assert again.public_pem == issuer.public_pem


@pytest.mark.parametrize(
    "claims",
    [
        _claims(exp=int(time.time()) - 3600),
        _claims(aud="api://someone-else"),
        _claims(iss="https://evil.example"),
        _claims(oid=None),
        _claims(oid="not-a-uuid"),
    ],
    ids=["expired", "wrong-audience", "wrong-issuer", "missing-oid", "bad-oid"],
)
def test_rejects_bad_claims(issuer: DevIssuer, validator: TokenValidator, claims: dict[str, object]) -> None:
    token = jwt.encode(claims, issuer._private_key, algorithm="RS256")
    with pytest.raises(UnauthorizedError):
        validator.validate(token)


def test_rejects_alg_none_and_hmac(validator: TokenValidator, issuer: DevIssuer) -> None:
    unsigned = jwt.encode(_claims(), key=None, algorithm="none")  # type: ignore[arg-type]
    # Classic key-confusion attack: HS256 signed with the public key. PyJWT refuses to produce this, so forge it.
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = _b64(json.dumps(_claims()).encode())
    sig = _b64(hmac.new(issuer.public_pem, f"{header}.{body}".encode(), hashlib.sha256).digest())
    for token in (unsigned, f"{header}.{body}.{sig}", "garbage"):
        with pytest.raises(UnauthorizedError):
            validator.validate(token)


def test_rejects_token_from_another_key(validator: TokenValidator, tmp_path: Path) -> None:
    other = DevIssuer("https://dev-issuer.factorypulse.local", "api://factorypulse-api", 600, tmp_path / "other")
    with pytest.raises(UnauthorizedError):
        validator.validate(other.issue(oid=uuid.uuid4(), email="x@y.example"))


def test_dev_auth_cannot_be_enabled_in_production() -> None:
    with pytest.raises(ValueError, match="dev auth"):
        Settings(environment=Environment.PRODUCTION, dev_auth_enabled=True)
    with pytest.raises(ValueError, match="JWKS"):
        Settings(environment=Environment.PRODUCTION, dev_auth_enabled=False)
