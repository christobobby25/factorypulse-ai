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
    # password: credentials in the URL (local, tier B). entra: the URL names the managed identity and the
    # password is an Entra token fetched at connect time (Azure Database for PostgreSQL, tier C).
    database_auth: Literal["password", "entra"] = "password"

    # Event bus (ADR-0007): postgres = outbox + SKIP LOCKED queues; servicebus = the same outbox relayed to Azure
    # Service Bus (FP_SERVICEBUS_NAMESPACE, Entra auth).
    event_bus: Literal["postgres", "servicebus"] = "postgres"
    servicebus_namespace: str | None = None  # <name>.servicebus.windows.net
    servicebus_max_delivery: int = 5  # must match the entities' max_delivery_count (infra/modules/servicebus)
    # Outbox destinations this service forwards; it must hold the Data Sender role on each (Terraform sets both).
    servicebus_relay_destinations: list[str] = Field(default_factory=list)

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
    # Azure with Entra auth instead of connection strings: the namespace FQDN and the blob endpoint.
    eventhub_namespace: str | None = None  # <name>.servicebus.windows.net
    checkpoint_storage_url: str | None = None  # https://<account>.blob.core.windows.net/
    # Tier B: simulated devices send to IoT Hub (fp-sim --transport iothub), readers use its built-in endpoint.
    iothub_hostname: str | None = None

    # Time series (ADR-0007): postgres (ts_readings / ts_minute) or Azure Data Explorer.
    timeseries_backend: Literal["postgres", "adx"] = "postgres"
    adx_cluster_uri: str | None = None
    adx_database: str = "telemetry"

    # Token validation. auth_mode=entra derives issuer, JWKS and audience from the tenant (infra/bootstrap outputs);
    # auth_mode=dev trusts the API's own local issuer (dev_auth_enabled).
    auth_mode: Literal["dev", "entra"] = "dev"
    entra_tenant_id: str | None = None
    entra_audience: str | None = None  # api://<api app client id>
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
    llm_auth: Literal["key", "entra"] = "key"  # entra: Azure OpenAI with the workload's managed identity
    agent_lease_s: int = 300
    # Input screening (doc 06 §5.3). local = built-in heuristic detector (zero cost); azure = Azure AI Content
    # Safety Prompt Shields (validated in Terraform, not deployed: ADR-0007); off = tests only.
    prompt_shield: Literal["local", "azure", "off"] = "local"
    content_safety_endpoint: str | None = None  # https://<resource>.cognitiveservices.azure.com
    content_safety_key: SecretStr | None = None  # unset in Azure: the workload's managed identity is used
    # Knowledge index (doc 06 §6). postgres = full-text search in PostgreSQL; azure_search = Azure AI Search.
    knowledge_backend: Literal["postgres", "azure_search"] = "postgres"
    search_endpoint: str | None = None
    search_index: str = "knowledge"

    # MCP server (doc 01 §3). The protected resource's public URL (RFC 9728 metadata) and the scope it requires.
    mcp_resource_url: str = "http://localhost:8001/mcp"
    mcp_required_scope: str | None = None  # Entra: "api://<app-id>/access_as_user"

    # Telemetry (core/telemetry.py). OTLP for the local Aspire dashboard; Azure Monitor in Container Apps.
    otel_exporter_otlp_endpoint: str | None = None
    otel_sample_ratio: float = Field(default=1.0, ge=0.0, le=1.0)
    applicationinsights_connection_string: str | None = Field(
        default=None, validation_alias="APPLICATIONINSIGHTS_CONNECTION_STRING"
    )
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])

    # Rate limiting (core/ratelimit.py, doc 07 §6). Requests per second; buckets hold ``burst_factor`` seconds.
    rate_limit_enabled: bool = True
    rate_limit_ip_rps: float = Field(default=50.0, gt=0)
    rate_limit_user_read_rps: float = Field(default=20.0, gt=0)
    rate_limit_user_write_rps: float = Field(default=5.0, gt=0)
    rate_limit_org_rps: float = Field(default=200.0, gt=0)
    rate_limit_burst_factor: float = Field(default=2.0, ge=1.0)
    rate_limit_agent_runs_per_minute: int = Field(default=2, ge=1)  # per user, exact (counted in the database)
    # Client IP for the IP bucket: the socket peer, or the right-most X-Forwarded-For entry when behind a trusted
    # proxy (Container Apps ingress appends the caller's address; earlier entries are client-controlled).
    rate_limit_trust_forwarded: bool = False

    @model_validator(mode="after")
    def _guard_dev_auth(self) -> Settings:
        if self.auth_mode == "entra":
            if not self.entra_tenant_id or not self.entra_audience:
                raise ValueError("FP_AUTH_MODE=entra needs FP_ENTRA_TENANT_ID and FP_ENTRA_AUDIENCE")
            if self.dev_auth_enabled:
                raise ValueError("FP_AUTH_MODE=entra requires FP_DEV_AUTH_ENABLED=false")
            authority = f"https://login.microsoftonline.com/{self.entra_tenant_id}"
            self.auth_issuer = f"{authority}/v2.0"
            self.auth_jwks_url = f"{authority}/discovery/v2.0/keys"
            self.auth_audience = self.entra_audience
        if self.event_bus == "servicebus" and not self.servicebus_namespace:
            raise ValueError("FP_EVENT_BUS=servicebus needs FP_SERVICEBUS_NAMESPACE")
        if self.timeseries_backend == "adx" and not self.adx_cluster_uri:
            raise ValueError("FP_TIMESERIES_BACKEND=adx needs FP_ADX_CLUSTER_URI")
        if self.dev_auth_enabled and self.environment in (Environment.STAGING, Environment.PRODUCTION):
            raise ValueError("dev auth must never be enabled in staging or production")
        if not self.dev_auth_enabled and not self.auth_jwks_url:
            raise ValueError("FP_AUTH_JWKS_URL is required when dev auth is disabled")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
