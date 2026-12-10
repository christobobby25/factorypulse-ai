"""Event Hubs and checkpoint-store clients for every tier.

* Local / emulator and tier B: connection strings (the emulator and IoT Hub's built-in endpoint only accept SAS).
* Tier C: ``FP_EVENTHUB_NAMESPACE`` and ``FP_CHECKPOINT_STORAGE_URL`` with the workload's managed identity; local
  authentication is disabled on the namespace and the storage account.

Each setting is independent: tier B reads IoT Hub's endpoint with a connection string but checkpoints to a
storage account with Entra.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from azure.eventhub.aio import EventHubConsumerClient, EventHubProducerClient
from azure.eventhub.extensions.checkpointstoreblobaio import BlobCheckpointStore
from azure.storage.blob.aio import BlobServiceClient

from factorypulse.core.azure import async_credential
from factorypulse.core.config import Settings


def consumer(
    settings: Settings, group: str, checkpoint_store: BlobCheckpointStore | None = None
) -> EventHubConsumerClient:
    kwargs: dict[str, Any] = {"consumer_group": group, "eventhub_name": settings.eventhub_name}
    if checkpoint_store is not None:
        kwargs["checkpoint_store"] = checkpoint_store
    if settings.eventhub_namespace:
        return EventHubConsumerClient(settings.eventhub_namespace, credential=async_credential(), **kwargs)
    return EventHubConsumerClient.from_connection_string(settings.eventhub_connection_string, **kwargs)


def producer(settings: Settings) -> EventHubProducerClient:
    if settings.eventhub_namespace:
        return EventHubProducerClient(
            settings.eventhub_namespace, eventhub_name=settings.eventhub_name, credential=async_credential()
        )
    return EventHubProducerClient.from_connection_string(
        settings.eventhub_connection_string, eventhub_name=settings.eventhub_name
    )


def checkpoint_store(settings: Settings) -> BlobCheckpointStore:
    if settings.checkpoint_storage_url:
        return BlobCheckpointStore(
            settings.checkpoint_storage_url, settings.checkpoint_container, credential=async_credential()
        )
    return BlobCheckpointStore.from_connection_string(
        settings.checkpoint_storage_connection_string, settings.checkpoint_container
    )


def blob_service(settings: Settings) -> BlobServiceClient:
    if settings.checkpoint_storage_url:
        return BlobServiceClient(settings.checkpoint_storage_url, credential=async_credential())
    return BlobServiceClient.from_connection_string(settings.checkpoint_storage_connection_string)


def namespace_host(settings: Settings) -> str:
    """The namespace host name the checkpoint store keys its blobs by."""
    if settings.eventhub_namespace:
        return settings.eventhub_namespace
    for part in settings.eventhub_connection_string.split(";"):
        if part.lower().startswith("endpoint="):
            return urlparse(part.split("=", 1)[1]).hostname or ""
    raise ValueError("Event Hubs connection string has no Endpoint")
