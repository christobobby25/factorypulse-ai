# Event Hubs: hub `telemetry` with one consumer group per reader and Capture to ADLS (doc 04 §2.1, doc 07 §2).
# Local (SAS) auth is disabled; senders and receivers use managed identities.
terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = ">= 4.81, < 5.0" }
  }
}

resource "azurerm_eventhub_namespace" "this" {
  name                          = var.name
  location                      = var.location
  resource_group_name           = var.resource_group_name
  sku                           = "Standard"
  capacity                      = var.throughput_units
  auto_inflate_enabled          = var.max_throughput_units > var.throughput_units
  maximum_throughput_units      = var.max_throughput_units > var.throughput_units ? var.max_throughput_units : null
  local_authentication_enabled  = false
  minimum_tls_version           = "1.2"
  public_network_access_enabled = var.private_endpoint_subnet_id == null
  tags                          = var.tags

  identity {
    type = "SystemAssigned" # Capture writes to storage with this identity
  }

  network_rulesets {
    default_action                 = var.private_endpoint_subnet_id == null ? "Allow" : "Deny"
    public_network_access_enabled  = var.private_endpoint_subnet_id == null
    trusted_service_access_enabled = true
  }
}

resource "azurerm_role_assignment" "capture" {
  count                = var.capture_storage_account_id == null ? 0 : 1
  scope                = var.capture_storage_account_id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_eventhub_namespace.this.identity[0].principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_eventhub" "telemetry" {
  name              = "telemetry"
  namespace_id      = azurerm_eventhub_namespace.this.id
  partition_count   = var.partition_count
  message_retention = var.retention_days

  dynamic "capture_description" {
    for_each = var.capture_storage_account_id == null ? [] : [1]
    content {
      enabled             = true
      encoding            = "Avro"
      interval_in_seconds = 300
      size_limit_in_bytes = 314572800
      skip_empty_archives = true

      destination {
        name                = "EventHubArchive.AzureBlockBlob"
        archive_name_format = "{Namespace}/{EventHub}/{PartitionId}/{Year}/{Month}/{Day}/{Hour}/{Minute}/{Second}"
        blob_container_name = "telemetry-capture"
        storage_account_id  = var.capture_storage_account_id
      }
    }
  }

  depends_on = [azurerm_role_assignment.capture]
}

resource "azurerm_eventhub_consumer_group" "this" {
  for_each            = toset(var.consumer_groups)
  name                = each.key
  namespace_name      = azurerm_eventhub_namespace.this.name
  eventhub_name       = azurerm_eventhub.telemetry.name
  resource_group_name = var.resource_group_name
}

resource "azurerm_role_assignment" "senders" {
  for_each             = var.sender_principal_ids
  scope                = azurerm_eventhub.telemetry.id
  role_definition_name = "Azure Event Hubs Data Sender"
  principal_id         = each.value
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "receivers" {
  for_each             = var.receiver_principal_ids
  scope                = azurerm_eventhub.telemetry.id
  role_definition_name = "Azure Event Hubs Data Receiver"
  principal_id         = each.value
  principal_type       = "ServicePrincipal"
}

resource "azurerm_private_endpoint" "this" {
  count               = var.private_endpoint_subnet_id == null ? 0 : 1
  name                = "pe-${var.name}"
  location            = var.location
  resource_group_name = var.resource_group_name
  subnet_id           = var.private_endpoint_subnet_id
  tags                = var.tags

  private_service_connection {
    name                           = "psc-${var.name}"
    private_connection_resource_id = azurerm_eventhub_namespace.this.id
    subresource_names              = ["namespace"]
    is_manual_connection           = false
  }

  private_dns_zone_group {
    name                 = "default"
    private_dns_zone_ids = [var.private_dns_zone_id]
  }
}

resource "azurerm_monitor_diagnostic_setting" "this" {
  name                       = "diag-to-law"
  target_resource_id         = azurerm_eventhub_namespace.this.id
  log_analytics_workspace_id = var.log_analytics_workspace_id

  enabled_log {
    category_group = "allLogs"
  }

  enabled_metric {
    category = "AllMetrics"
  }
}
