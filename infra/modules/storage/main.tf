# ADLS Gen2 account: Event Hubs Capture, stream-processor checkpoints, knowledge documents, exports.
# Shared keys and SAS are disabled; every caller uses Entra ID (the provider needs storage_use_azuread = true).
terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = ">= 4.81, < 5.0" }
  }
}

resource "azurerm_storage_account" "this" {
  #checkov:skip=CKV_AZURE_35:Default action follows private_networking: Deny with private endpoints (staging/prod); dev has no VNet and relies on Entra-only data-plane auth.
  #checkov:skip=CKV_AZURE_206:Replication is per environment (dev LRS, staging ZRS, prod GZRS) through var.replication_type.
  name                              = var.name
  location                          = var.location
  resource_group_name               = var.resource_group_name
  account_tier                      = "Standard"
  account_replication_type          = var.replication_type
  account_kind                      = "StorageV2"
  is_hns_enabled                    = true
  min_tls_version                   = "TLS1_2"
  https_traffic_only_enabled        = true
  shared_access_key_enabled         = false
  local_user_enabled                = false
  default_to_oauth_authentication   = true
  allow_nested_items_to_be_public   = false
  public_network_access_enabled     = var.private_endpoint_subnet_id == null
  cross_tenant_replication_enabled  = false
  infrastructure_encryption_enabled = true
  tags                              = var.tags

  blob_properties {
    delete_retention_policy {
      days = 7
    }
    container_delete_retention_policy {
      days = 7
    }
  }

  network_rules {
    default_action = var.private_endpoint_subnet_id == null ? "Allow" : "Deny"
    bypass         = ["AzureServices", "Logging", "Metrics"]
  }

  sas_policy {
    expiration_period = "00.01:00:00"
  }
}

resource "azurerm_storage_container" "this" {
  for_each              = toset(var.containers)
  name                  = each.key
  storage_account_id    = azurerm_storage_account.this.id
  container_access_type = "private"
}

# Blob read/write/delete logs go to Log Analytics (the replacement for classic Storage Analytics logging).
resource "azurerm_monitor_diagnostic_setting" "blob" {
  count                      = var.log_analytics_workspace_id == null ? 0 : 1
  name                       = "diag-to-law"
  target_resource_id         = "${azurerm_storage_account.this.id}/blobServices/default"
  log_analytics_workspace_id = var.log_analytics_workspace_id

  enabled_log {
    category_group = "audit"
  }

  enabled_log {
    category = "StorageRead"
  }

  enabled_metric {
    category = "Transaction"
  }
}

# Data-plane grants. scope = "account" or a container name.
resource "azurerm_role_assignment" "this" {
  for_each             = { for g in var.role_assignments : "${g.key}-${g.scope}-${g.role}" => g }
  scope                = each.value.scope == "account" ? azurerm_storage_account.this.id : azurerm_storage_container.this[each.value.scope].id
  role_definition_name = each.value.role
  principal_id         = each.value.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_private_endpoint" "this" {
  for_each            = var.private_endpoint_subnet_id == null ? {} : var.private_dns_zone_ids
  name                = "pe-${var.name}-${each.key}"
  location            = var.location
  resource_group_name = var.resource_group_name
  subnet_id           = var.private_endpoint_subnet_id
  tags                = var.tags

  private_service_connection {
    name                           = "psc-${var.name}-${each.key}"
    private_connection_resource_id = azurerm_storage_account.this.id
    subresource_names              = [each.key]
    is_manual_connection           = false
  }

  private_dns_zone_group {
    name                 = "default"
    private_dns_zone_ids = [each.value]
  }
}
