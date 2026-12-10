# IoT Hub for the device path (ADR-0005). Telemetry is routed to the Event Hubs `telemetry` hub through an
# identity-based custom endpoint, so the stream processor reads one hub whichever path a reading took.
# With no Event Hubs (free tier), readers use the hub's built-in Event Hubs-compatible endpoint instead.
terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = ">= 4.81, < 5.0" }
  }
}

resource "azurerm_iothub" "this" {
  #checkov:skip=CKV_AZURE_108:Devices connect from plant networks over the internet by design; each authenticates with its own credential over TLS 1.2.
  name                          = var.name
  location                      = var.location
  resource_group_name           = var.resource_group_name
  local_authentication_enabled  = var.local_authentication_enabled
  public_network_access_enabled = true
  min_tls_version               = "1.2"
  tags                          = var.tags

  sku {
    name     = var.sku
    capacity = var.capacity
  }

  identity {
    type = "SystemAssigned"
  }

  # The fallback keeps unmatched messages on the built-in endpoint (the free-tier read path).
  fallback_route {
    source         = "DeviceMessages"
    endpoint_names = ["events"]
    enabled        = true
  }

  lifecycle {
    # Endpoints and routes are managed as separate resources below.
    ignore_changes = [endpoint, route]
  }
}

resource "azurerm_role_assignment" "route_sender" {
  count                = var.eventhub_id == null ? 0 : 1
  scope                = var.eventhub_id
  role_definition_name = "Azure Event Hubs Data Sender"
  principal_id         = azurerm_iothub.this.identity[0].principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_iothub_endpoint_eventhub" "telemetry" {
  count               = var.eventhub_id == null ? 0 : 1
  name                = "telemetry"
  resource_group_name = var.resource_group_name
  iothub_id           = azurerm_iothub.this.id
  authentication_type = "identityBased"
  endpoint_uri        = "sb://${var.eventhub_fqdn}"
  entity_path         = "telemetry"
  depends_on          = [azurerm_role_assignment.route_sender]
}

resource "azurerm_iothub_route" "telemetry" {
  count               = var.eventhub_id == null ? 0 : 1
  name                = "telemetry-to-eventhubs"
  resource_group_name = var.resource_group_name
  iothub_name         = azurerm_iothub.this.name
  source              = "DeviceMessages"
  condition           = "true"
  endpoint_names      = [azurerm_iothub_endpoint_eventhub.telemetry[0].name]
  enabled             = true
}

resource "azurerm_role_assignment" "registry" {
  for_each             = var.registry_principal_ids
  scope                = azurerm_iothub.this.id
  role_definition_name = "IoT Hub Registry Contributor"
  principal_id         = each.value
  principal_type       = "ServicePrincipal"
}

resource "azurerm_monitor_diagnostic_setting" "this" {
  name                       = "diag-to-law"
  target_resource_id         = azurerm_iothub.this.id
  log_analytics_workspace_id = var.log_analytics_workspace_id

  enabled_log {
    category_group = "allLogs"
  }

  enabled_metric {
    category = "AllMetrics"
  }
}
