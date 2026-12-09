"""Application settings, loaded from environment variables (prefix ``FP_``) or a ``.env`` file."""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Environment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    DEV = "dev"
    STAGING = "staging"
    PRODUCTION = "production"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FP_", env_file=".env", extra="ignore")

    environment: Environment = Environment.LOCAL
    service_name: str = "factorypulse-api"
    log_level: str = "INFO"

    # Runtime connection: a non-owner role subject to RLS (fp_app).
    database_url: str = "postgresql+psycopg://fp_app_login:fp_app_dev@localhost:5432/factorypulse"
    # Migration / seed connection: the schema owner. Never used by request handling.
    database_owner_url: str = "postgresql+psycopg://fp_owner:fp_owner_dev@localhost:5432/factorypulse"
    db_pool_size: int = 10
    # Background workers (stream processor, ts sink, correlator) connect as fp_worker.
    worker_database_url: str = "postgresql+psycopg://fp_worker_login:fp_worker_dev@localhost:5432/factorypulse"

    # Streaming. Local defaults target the Event Hubs emulator + Azurite from docker-compose.yml.
    eventhub_connection_string: str = (
        "Endpoint=sb://localhost;SharedAccessKeyName=RootManageSharedAccessKey;"
        "SharedAccessKey=SAS_KEY_VALUE;UseDevelopmentEmulator=true;"
    )
    eventhub_name: str = "telemetry"
    checkpoint_storage_connection_string: str = (
        "DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;"
        "AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;"
        "BlobEndpoint=http://localhost:10000/devstoreaccount1;"
    )
    checkpoint_container: str = "eh-checkpoints"

    # Token validation. With dev auth enabled, the API trusts its own local issuer.
    auth_issuer: str = "https://dev-issuer.factorypulse.local"
    auth_audience: str = "api://factorypulse-api"
    auth_jwks_url: str | None = None  # e.g. https://login.microsoftonline.com/<tenant>/discovery/v2.0/keys
    dev_auth_enabled: bool = True
    dev_state_dir: Path = Path(".dev")
    dev_token_ttl_seconds: int = 3600

    # Agents (doc 06 §8, ADR-0007). "playbook" is a deterministic offline model: zero cost, no network.
    # github = GitHub Models (free tier), ollama = local, openai / azure_openai = paid endpoints.
    llm_provider: Literal["playbook", "github", "ollama", "openai", "azure_openai"] = "playbook"
    llm_base_url: str | None = None  # defaults per provider; Azure: https://<resource>.openai.azure.com
    llm_api_key: SecretStr | None = None
    llm_model: str | None = None  # model (or Azure deployment) for every deployment class in M3
    llm_api_version: str = "2024-10-21"  # Azure OpenAI only
    llm_timeout_s: float = 60.0
    agent_lease_s: int = 300

    otel_exporter_otlp_endpoint: str | None = None
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])

    @model_validator(mode="after")
    def _guard_dev_auth(self) -> Settings:
        if self.dev_auth_enabled and self.environment in (Environment.STAGING, Environment.PRODUCTION):
            raise ValueError("dev auth must never be enabled in staging or production")
        if not self.dev_auth_enabled and not self.auth_jwks_url:
            raise ValueError("FP_AUTH_JWKS_URL is required when dev auth is disabled")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
