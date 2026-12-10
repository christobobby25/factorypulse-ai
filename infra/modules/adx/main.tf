# Azure Data Explorer: the time-series store in Azure (doc 02 §8). Ingests the `telemetry` hub through a
# managed-identity data connection; the schema (tables, update policy, query functions) is the same KQL file the
# backend adapter applies to Kustainer in CI.
terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = ">= 4.81, < 5.0" }
  }
}

data "azurerm_client_config" "current" {}

resource "azurerm_kusto_cluster" "this" {
  name                          = var.name
  location                      = var.location
  resource_group_name           = var.resource_group_name
  streaming_ingestion_enabled   = false
  auto_stop_enabled             = var.auto_stop
  purge_enabled                 = false
  disk_encryption_enabled       = true
  double_encryption_enabled     = var.double_encryption
  public_network_access_enabled = var.public_network_access
  zones                         = var.zones
  tags                          = var.tags

  sku {
    name     = var.sku_name
    capacity = var.capacity
  }

  identity {
    type = "SystemAssigned"
  }
}

resource "azurerm_kusto_database" "this" {
  name                = "factorypulse"
  resource_group_name = var.resource_group_name
  location            = var.location
  cluster_name        = azurerm_kusto_cluster.this.name
  hot_cache_period    = var.hot_cache_period
  soft_delete_period  = "P365D"
}

resource "azurerm_kusto_script" "schema" {
  name                               = "schema"
  database_id                        = azurerm_kusto_database.this.id
  script_content                     = var.schema_kql
  continue_on_errors_enabled         = false
  force_an_update_when_value_changed = sha256(var.schema_kql)
}

resource "azurerm_role_assignment" "ingest" {
  scope                = var.eventhub_id
  role_definition_name = "Azure Event Hubs Data Receiver"
  principal_id         = azurerm_kusto_cluster.this.identity[0].principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_kusto_eventhub_data_connection" "telemetry" {
  name                = "telemetry"
  resource_group_name = var.resource_group_name
  location            = var.location
  cluster_name        = azurerm_kusto_cluster.this.name
  database_name       = azurerm_kusto_database.this.name
  eventhub_id         = var.eventhub_id
  consumer_group      = var.consumer_group
  identity_id         = azurerm_kusto_cluster.this.id
  table_name          = "TelemetryRaw"
  mapping_rule_name   = "TelemetryRawMapping"
  data_format         = "MULTIJSON"
  depends_on          = [azurerm_kusto_script.schema, azurerm_role_assignment.ingest]
}

# Workloads query with their managed identity (App principals are addressed by client id).
resource "azurerm_kusto_database_principal_assignment" "viewers" {
  for_each            = var.viewer_client_ids
  name                = "viewer-${each.key}"
  resource_group_name = var.resource_group_name
  cluster_name        = azurerm_kusto_cluster.this.name
  database_name       = azurerm_kusto_database.this.name
  tenant_id           = data.azurerm_client_config.current.tenant_id
  principal_id        = each.value
  principal_type      = "App"
  role                = "Viewer"
}

resource "azurerm_monitor_diagnostic_setting" "this" {
  name                       = "diag-to-law"
  target_resource_id         = azurerm_kusto_cluster.this.id
  log_analytics_workspace_id = var.log_analytics_workspace_id

  enabled_log {
    category_group = "allLogs"
  }

  enabled_metric {
    category = "AllMetrics"
  }
}
