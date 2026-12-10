# PostgreSQL Flexible Server with Entra ID authentication only (no passwords anywhere, doc 07 §4).
# The migrations identity is the Entra administrator; it maps the workload identities onto the database roles
# (fp_app, fp_worker) after each migration (see infra/scripts/entra-principals.sql).
terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = ">= 4.81, < 5.0" }
  }
}

data "azurerm_client_config" "current" {}

resource "azurerm_postgresql_flexible_server" "this" {
  #checkov:skip=CKV2_AZURE_57:With private networking the server is VNet-injected (delegated subnet, no public endpoint), which Checkov does not recognise as private access.
  #checkov:skip=CKV_AZURE_136:Geo-redundant backup is per environment (var.geo_redundant_backup, on in prod).
  name                          = var.name
  location                      = var.location
  resource_group_name           = var.resource_group_name
  version                       = "16"
  sku_name                      = var.sku_name
  storage_mb                    = var.storage_mb
  storage_tier                  = var.storage_tier
  backup_retention_days         = var.backup_retention_days
  geo_redundant_backup_enabled  = var.geo_redundant_backup
  auto_grow_enabled             = true
  zone                          = var.zone
  delegated_subnet_id           = var.delegated_subnet_id
  private_dns_zone_id           = var.delegated_subnet_id == null ? null : var.private_dns_zone_id
  public_network_access_enabled = var.delegated_subnet_id == null
  tags                          = var.tags

  authentication {
    active_directory_auth_enabled = true
    password_auth_enabled         = false
    tenant_id                     = data.azurerm_client_config.current.tenant_id
  }

  dynamic "high_availability" {
    for_each = var.high_availability ? [1] : []
    content {
      mode                      = "ZoneRedundant"
      standby_availability_zone = var.standby_zone
    }
  }

  maintenance_window {
    day_of_week  = 0
    start_hour   = 3
    start_minute = 0
  }

  lifecycle {
    # Azure may move the primary to the standby zone after a failover.
    ignore_changes = [zone, high_availability[0].standby_availability_zone]
  }
}

resource "azurerm_postgresql_flexible_server_active_directory_administrator" "migrations" {
  server_name         = azurerm_postgresql_flexible_server.this.name
  resource_group_name = var.resource_group_name
  tenant_id           = data.azurerm_client_config.current.tenant_id
  object_id           = var.entra_admin.principal_id
  principal_name      = var.entra_admin.name
  principal_type      = "ServicePrincipal"
}

resource "azurerm_postgresql_flexible_server_database" "app" {
  name      = "factorypulse"
  server_id = azurerm_postgresql_flexible_server.this.id
  charset   = "UTF8"
  collation = "en_US.utf8"

  lifecycle {
    prevent_destroy = true
  }
}

locals {
  configurations = merge(
    {
      "azure.extensions"           = "LTREE,PGCRYPTO,BTREE_GIST"
      "require_secure_transport"   = "on"
      "ssl_min_protocol_version"   = "TLSv1.2"
      "log_checkpoints"            = "on"
      "log_connections"            = "on"
      "log_disconnections"         = "on"
      "connection_throttle.enable" = "on"
      "log_retention_days"         = "7"
      "pg_qs.query_capture_mode"   = "top"
    },
    # The built-in PgBouncer is not offered on Burstable SKUs.
    startswith(var.sku_name, "B_") ? {} : { "pgbouncer.enabled" = "true" },
  )
}

resource "azurerm_postgresql_flexible_server_configuration" "this" {
  for_each  = local.configurations
  name      = each.key
  server_id = azurerm_postgresql_flexible_server.this.id
  value     = each.value
}

# Public mode (dev): only Azure-hosted callers, i.e. the Container Apps environment. Authentication is Entra-only.
resource "azurerm_postgresql_flexible_server_firewall_rule" "azure" {
  #checkov:skip=CKV2_AZURE_26:0.0.0.0 is Azure's "allow Azure services" marker, used only in dev (no VNet); password auth is disabled, so callers still need an Entra token mapped to a database role.
  count            = var.delegated_subnet_id == null ? 1 : 0
  name             = "allow-azure-services"
  server_id        = azurerm_postgresql_flexible_server.this.id
  start_ip_address = "0.0.0.0"
  end_ip_address   = "0.0.0.0"
}

resource "azurerm_monitor_diagnostic_setting" "this" {
  name                       = "diag-to-law"
  target_resource_id         = azurerm_postgresql_flexible_server.this.id
  log_analytics_workspace_id = var.log_analytics_workspace_id

  enabled_log {
    category_group = "allLogs"
  }

  enabled_metric {
    category = "AllMetrics"
  }
}

resource "azurerm_monitor_metric_alert" "cpu" {
  name                = "alert-${var.name}-cpu"
  resource_group_name = var.resource_group_name
  scopes              = [azurerm_postgresql_flexible_server.this.id]
  description         = "PostgreSQL CPU above 80 % for 15 minutes"
  severity            = 2
  frequency           = "PT5M"
  window_size         = "PT15M"
  tags                = var.tags

  criteria {
    metric_namespace = "Microsoft.DBforPostgreSQL/flexibleServers"
    metric_name      = "cpu_percent"
    aggregation      = "Average"
    operator         = "GreaterThan"
    threshold        = 80
  }

  action {
    action_group_id = var.action_group_id
  }
}
