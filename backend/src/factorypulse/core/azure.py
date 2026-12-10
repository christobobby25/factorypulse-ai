"""Entra ID credentials for Azure data planes (ADR-0007 tier C: no connection strings or keys).

``DefaultAzureCredential`` resolves to the workload's user-assigned managed identity in Container Apps
(``AZURE_CLIENT_ID`` is set per app by Terraform), to ``az login`` on a laptop and to OIDC in CI. One credential
per process; the SDK caches and refreshes tokens.
"""

from __future__ import annotations

import time
from functools import lru_cache
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from azure.core.credentials import TokenCredential
    from azure.core.credentials_async import AsyncTokenCredential

POSTGRES_SCOPE = "https://ossrdbms-aad.database.windows.net/.default"
COGNITIVE_SCOPE = "https://cognitiveservices.azure.com/.default"
IOTHUB_SCOPE = "https://iothubs.azure.net/.default"
REFRESH_MARGIN_S = 300


@lru_cache
def credential() -> TokenCredential:
    from azure.identity import DefaultAzureCredential

    return DefaultAzureCredential()


@lru_cache
def async_credential() -> AsyncTokenCredential:
    from azure.identity.aio import DefaultAzureCredential

    return DefaultAzureCredential()


class TokenCache:
    """A bearer token for one scope, refreshed shortly before it expires (sync and async callers)."""

    def __init__(self, scope: str) -> None:
        self.scope = scope
        self._token = ""
        self._expires_on = 0.0

    def _fresh(self) -> bool:
        return bool(self._token) and time.time() < self._expires_on - REFRESH_MARGIN_S

    def get(self) -> str:
        if not self._fresh():
            tok = credential().get_token(self.scope)
            self._token, self._expires_on = tok.token, float(tok.expires_on)
        return self._token

    async def aget(self) -> str:
        if not self._fresh():
            tok = await async_credential().get_token(self.scope)
            self._token, self._expires_on = tok.token, float(tok.expires_on)
        return self._token
