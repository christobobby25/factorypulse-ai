# One FactoryPulse environment (doc 07 §2): every data service, the workload identities and their least-privilege
# grants (doc 07 §4), and the Container Apps that run the services.

resource "random_string" "suffix" {
  length  = 5
  lower   = true
  upper   = false
  numeric = true
  special = false
}

locals {
  env    = var.environment
  prefix = "fp-${local.env}-${var.location_short}"
  sfx    = random_string.suffix.result
  # Compact form for names that allow only lowercase alphanumerics.
  compact = "fp${local.env}${local.sfx}"
  tags = merge({
    project     = "factorypulse"
    environment = local.env
    managed-by  = "terraform"
  }, var.tags)

  # api: REST + SSE. stream: stream processor. correlator, agent, executor: bus consumers. migrate: Entra admin of
  # PostgreSQL, runs migrations. sim: simulator job. web: nginx (pulls its image only).
  workloads = ["api", "mcp", "web", "stream", "correlator", "agent", "executor", "migrate", "sim"]
  backend   = ["api", "mcp", "stream", "correlator", "agent", "executor", "migrate", "sim"]
  pe        = var.private_networking ? module.network[0].subnet_ids.pe : null
  zones     = var.private_networking ? module.network[0].private_dns_zone_ids : {}
}

resource "azurerm_resource_group" "this" {
  name     = "rg-${local.prefix}"
  location = var.location
  tags     = local.tags
}

module "identity" {
  source              = "../identity"
  name_prefix         = local.prefix
  location            = var.location
  resource_group_name = azurerm_resource_group.this.name
  workloads           = local.workloads
  tags                = local.tags
}

locals {
  ids        = module.identity.identities
  principals = { for k, v in local.ids : k => v.principal_id }
}

module "observability" {
  source              = "../observability"
  name_prefix         = local.prefix
  location            = var.location
  resource_group_name = azurerm_resource_group.this.name
  retention_days      = var.sizes.log_retention_days
  daily_quota_gb      = var.sizes.log_daily_quota_gb
  alert_emails        = var.alert_emails
  tags                = local.tags
}

# Services export traces and metrics to Application Insights with their identity.
resource "azurerm_role_assignment" "telemetry_publisher" {
  for_each             = toset(local.backend)
  scope                = module.observability.app_insights_id
  role_definition_name = "Monitoring Metrics Publisher"
  principal_id         = local.principals[each.key]
  principal_type       = "ServicePrincipal"
}

module "network" {
  count               = var.private_networking ? 1 : 0
  source              = "../network"
  name_prefix         = local.prefix
  location            = var.location
  resource_group_name = azurerm_resource_group.this.name
  tags                = local.tags
}

module "keyvault" {
  source                      = "../keyvault"
  name                        = "kv-${local.env}-${local.sfx}-fp"
  location                    = var.location
  resource_group_name         = azurerm_resource_group.this.name
  secret_reader_principal_ids = { for k in local.backend : k => local.principals[k] }
  secrets = {
    "appinsights-connection-string" = module.observability.app_insights_connection_string
  }
  secret_expiration_date     = var.secret_expiration_date
  private_endpoint_subnet_id = local.pe
  private_dns_zone_id        = try(local.zones.keyvault, null)
  log_analytics_workspace_id = module.observability.log_analytics_workspace_id
  tags                       = local.tags
}

module "registry" {
  count                      = var.image_repository == null ? 1 : 0
  source                     = "../registry"
  name                       = "cr${local.compact}"
  location                   = var.location
  resource_group_name        = azurerm_resource_group.this.name
  sku                        = var.sizes.registry_sku
  pull_principal_ids         = local.principals
  private_endpoint_subnet_id = local.pe
  private_dns_zone_id        = try(local.zones.acr, null)
  tags                       = local.tags
}

module "storage" {
  source                     = "../storage"
  name                       = "st${local.compact}"
  location                   = var.location
  resource_group_name        = azurerm_resource_group.this.name
  replication_type           = var.sizes.storage_replication
  log_analytics_workspace_id = module.observability.log_analytics_workspace_id
  role_assignments = [
    { key = "stream", principal_id = local.principals.stream, role = "Storage Blob Data Contributor", scope = "eh-checkpoints" },
    { key = "api", principal_id = local.principals.api, role = "Storage Blob Data Reader", scope = "exports" },
    { key = "agent", principal_id = local.principals.agent, role = "Storage Blob Data Reader", scope = "knowledge-docs" },
  ]
  private_endpoint_subnet_id = local.pe
  private_dns_zone_ids       = var.private_networking ? { blob = local.zones.blob, dfs = local.zones.dfs } : {}
  tags                       = local.tags
}

module "postgres" {
  source                     = "../postgres"
  name                       = "psql-${local.prefix}-${local.sfx}"
  location                   = var.location
  resource_group_name        = azurerm_resource_group.this.name
  sku_name                   = var.sizes.postgres_sku
  storage_mb                 = var.sizes.postgres_storage_mb
  storage_tier               = var.sizes.postgres_storage_tier
  high_availability          = var.sizes.postgres_ha
  geo_redundant_backup       = var.sizes.postgres_ha
  backup_retention_days      = var.sizes.postgres_ha ? 35 : 7
  delegated_subnet_id        = var.private_networking ? module.network[0].subnet_ids.pg : null
  private_dns_zone_id        = try(local.zones.postgres, null)
  entra_admin                = { name = local.ids.migrate.name, principal_id = local.ids.migrate.principal_id }
  log_analytics_workspace_id = module.observability.log_analytics_workspace_id
  action_group_id            = module.observability.action_group_id
  tags                       = local.tags
}

module "eventhubs" {
  source                     = "../eventhubs"
  name                       = "evhns-${local.prefix}-${local.sfx}"
  location                   = var.location
  resource_group_name        = azurerm_resource_group.this.name
  throughput_units           = var.sizes.eventhubs_tu
  max_throughput_units       = var.sizes.eventhubs_max_tu
  partition_count            = var.sizes.eventhubs_partitions
  capture_storage_account_id = module.storage.id
  sender_principal_ids       = { sim = local.principals.sim }
  receiver_principal_ids     = { stream = local.principals.stream }
  private_endpoint_subnet_id = local.pe
  private_dns_zone_id        = try(local.zones.servicebus, null)
  log_analytics_workspace_id = module.observability.log_analytics_workspace_id
  tags                       = local.tags
}

module "iothub" {
  source                     = "../iothub"
  name                       = "iot-${local.prefix}-${local.sfx}"
  location                   = var.location
  resource_group_name        = azurerm_resource_group.this.name
  sku                        = var.sizes.iothub_sku
  eventhub_id                = module.eventhubs.eventhub_id
  eventhub_fqdn              = module.eventhubs.fully_qualified_namespace
  registry_principal_ids     = { sim = local.principals.sim }
  log_analytics_workspace_id = module.observability.log_analytics_workspace_id
  tags                       = local.tags
}

module "adx" {
  source                = "../adx"
  name                  = "adx${local.compact}"
  location              = var.location
  resource_group_name   = azurerm_resource_group.this.name
  sku_name              = var.sizes.adx_sku
  capacity              = var.sizes.adx_capacity
  auto_stop             = local.env == "dev"
  public_network_access = !var.private_networking
  schema_kql            = file("${path.module}/../../../backend/src/factorypulse/timeseries/kql/schema.kql")
  eventhub_id           = module.eventhubs.eventhub_id
  viewer_client_ids = merge(
    { api = local.ids.api.client_id, agent = local.ids.agent.client_id },
    var.mcp_resource_url == null ? {} : { mcp = local.ids.mcp.client_id }, # get_machine_history over MCP
  )
  log_analytics_workspace_id = module.observability.log_analytics_workspace_id
  tags                       = local.tags
}

locals {
  # Who publishes and consumes what (doc 04 §3); the code's bus topology is the source of truth. Publishing goes
  # through the Postgres outbox; each worker relays its own destinations (FP_SERVICEBUS_RELAY_DESTINATIONS, from
  # this list), and the executor also relays the API's (agent-tasks, action-execution, approval-events,
  # incidents, business-events), so the API holds no Service Bus rights and never reads other services' envelopes.
  sb_grants = [
    { key = "stream", principal_id = local.principals.stream, role = "sender", entity = "topic/anomalies" },
    { key = "correlator", principal_id = local.principals.correlator, role = "receiver", entity = "subscription/anomalies/correlator" },
    { key = "correlator", principal_id = local.principals.correlator, role = "receiver", entity = "subscription/business-events/business-rules" },
    { key = "correlator", principal_id = local.principals.correlator, role = "receiver", entity = "queue/notifications" },
    { key = "correlator", principal_id = local.principals.correlator, role = "sender", entity = "topic/incidents" },
    { key = "correlator", principal_id = local.principals.correlator, role = "sender", entity = "queue/agent-tasks" },
    { key = "agent", principal_id = local.principals.agent, role = "receiver", entity = "queue/agent-tasks" },
    { key = "agent", principal_id = local.principals.agent, role = "sender", entity = "topic/agent-events" },
    { key = "agent", principal_id = local.principals.agent, role = "sender", entity = "topic/approval-events" },
    { key = "executor", principal_id = local.principals.executor, role = "receiver", entity = "queue/action-execution" },
    { key = "executor", principal_id = local.principals.executor, role = "sender", entity = "topic/action-events" },
    { key = "executor", principal_id = local.principals.executor, role = "sender", entity = "topic/approval-events" },
    { key = "executor", principal_id = local.principals.executor, role = "sender", entity = "topic/business-events" },
    { key = "executor", principal_id = local.principals.executor, role = "sender", entity = "topic/incidents" },
    { key = "executor", principal_id = local.principals.executor, role = "sender", entity = "queue/agent-tasks" },
    { key = "executor", principal_id = local.principals.executor, role = "sender", entity = "queue/action-execution" },
  ]
  relay_destinations = {
    for k in ["stream", "correlator", "agent", "executor"] : k => distinct([
      for g in local.sb_grants : element(split("/", g.entity), 1) if g.key == k && g.role == "sender"
    ])
  }
}

module "servicebus" {
  source                     = "../servicebus"
  name                       = "sbns-${local.prefix}-${local.sfx}"
  location                   = var.location
  resource_group_name        = azurerm_resource_group.this.name
  sku                        = var.sizes.servicebus_sku
  role_assignments           = local.sb_grants
  private_endpoint_subnet_id = var.sizes.servicebus_sku == "Premium" ? local.pe : null
  private_dns_zone_id        = try(local.zones.servicebus, null)
  log_analytics_workspace_id = module.observability.log_analytics_workspace_id
  action_group_id            = module.observability.action_group_id
  tags                       = local.tags
}

module "ai" {
  source                   = "../ai"
  name_prefix              = "${local.prefix}-${local.sfx}"
  location                 = var.location
  resource_group_name      = azurerm_resource_group.this.name
  model_deployments        = var.model_deployments
  search_sku               = var.sizes.search_sku
  search_replicas          = local.env == "prod" ? 3 : 1 # 3 replicas: read and index-update SLA
  model_user_principal_ids = { agent = local.principals.agent }
  # The MCP server screens tool results with Prompt Shields but never calls a model.
  content_safety_user_principal_ids = var.mcp_resource_url == null ? {} : { mcp = local.principals.mcp }
  private_endpoint_subnet_id        = local.pe
  private_dns_zone_ids              = local.zones
  log_analytics_workspace_id        = module.observability.log_analytics_workspace_id
  tags                              = local.tags
}

module "budget" {
  source            = "../budget"
  name              = local.prefix
  resource_group_id = azurerm_resource_group.this.id
  amount            = var.budget_amount
  start_date        = var.budget_start_date
  contact_emails    = var.alert_emails
  action_group_id   = module.observability.action_group_id
}
