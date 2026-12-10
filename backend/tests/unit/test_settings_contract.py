"""The settings Terraform sets (infra/modules/platform/apps.tf) must be accepted and must fail loudly when
incomplete: a misconfigured service should not start."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from factorypulse.core.config import Environment, Settings

TENANT = "11111111-2222-3333-4444-555555555555"


def test_entra_mode_derives_issuer_jwks_and_audience() -> None:
    s = Settings(
        _env_file=None,
        environment=Environment.PRODUCTION,
        auth_mode="entra",
        entra_tenant_id=TENANT,
        entra_audience="api://abc",
        dev_auth_enabled=False,
    )
    assert s.auth_issuer == f"https://login.microsoftonline.com/{TENANT}/v2.0"
    assert s.auth_jwks_url == f"https://login.microsoftonline.com/{TENANT}/discovery/v2.0/keys"
    assert s.auth_audience == "api://abc"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"auth_mode": "entra", "dev_auth_enabled": False}, "FP_ENTRA_TENANT_ID"),
        (
            {"auth_mode": "entra", "entra_tenant_id": TENANT, "entra_audience": "api://x", "dev_auth_enabled": True},
            "FP_DEV_AUTH_ENABLED=false",
        ),
        ({"event_bus": "servicebus"}, "FP_SERVICEBUS_NAMESPACE"),
        ({"timeseries_backend": "adx"}, "FP_ADX_CLUSTER_URI"),
        ({"environment": Environment.PRODUCTION, "dev_auth_enabled": True}, "never be enabled"),
    ],
)
def test_incomplete_configuration_is_rejected(kwargs: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        Settings(_env_file=None, **kwargs)  # type: ignore[arg-type]


def test_app_insights_connection_string_uses_the_standard_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "InstrumentationKey=x")
    assert Settings(_env_file=None).applicationinsights_connection_string == "InstrumentationKey=x"
