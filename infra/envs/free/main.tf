# Tier B (ADR-0007, doc 07): an optional live link on Azure free tiers. Everything here is either free or covered by
# a monthly free grant, behind a US$1 budget:
#   * Container Apps (consumption, scale to zero) running public GHCR images; no registry.
#   * IoT Hub F1, read through its built-in Event Hubs-compatible endpoint; no Event Hubs namespace.
#   * Postgres on an external free host (Neon); the Postgres-backed event bus replaces Service Bus.
#   * Time series in Postgres, or an ADX free cluster when adx_cluster_uri is set.
#   * Log Analytics within the free ingestion allowance (daily cap), no alert rules (they are billed).
#   * LLM through GitHub Models (free, rate-limited) or the offline playbook model.
# Not free and therefore not here: Key Vault (per-operation billing; secrets are Container Apps secrets instead),
# Service Bus, Event Hubs, Azure OpenAI. The checkpoint store is one LRS blob container (fractions of a cent).
# Re-check every quota before applying: free grants change.

locals {
  env    = "free"
  prefix = "fp-${local.env}-${var.location_short}"
  tags = {
    application = "factorypulse"
    environment = local.env
    managed_by  = "terraform"
    cost_tier   = "B-free"
  }
  repo = "${var.image_repository}/"
}

resource "azurerm_resource_group" "this" {
  name     = "rg-${local.prefix}"
  location = var.location
  tags     = local.tags
}

resource "random_string" "suffix" {
  length  = 5
  upper   = false
  special = false
}

module "budget" {
  source            = "../../modules/budget"
  name              = local.prefix
  resource_group_id = azurerm_resource_group.this.id
  amount            = 1
  start_date        = var.budget_start_date
  contact_emails    = var.budget_contact_emails
}

module "observability" {
  source              = "../../modules/observability"
  name_prefix         = local.prefix
  location            = var.location
  resource_group_name = azurerm_resource_group.this.name
  retention_days      = 30
  daily_quota_gb      = 0.15 # ~4.5 GB a month, inside the 5 GB free allowance
  alerts_enabled      = false
  alert_emails        = var.budget_contact_emails
  tags                = local.tags
}

module "identity" {
  source              = "../../modules/identity"
  name_prefix         = local.prefix
  location            = var.location
  resource_group_name = azurerm_resource_group.this.name
  workloads           = ["api", "web", "stream", "correlator", "agent", "executor", "migrate", "sim"]
  tags                = local.tags
}

module "iothub" {
  source              = "../../modules/iothub"
  name                = "iot-${local.prefix}-${random_string.suffix.result}"
  location            = var.location
  resource_group_name = azurerm_resource_group.this.name
  sku                 = "F1"
  capacity            = 1
  # The built-in endpoint and device SAS authentication need local auth; tier C routes to Event Hubs with Entra.
  local_authentication_enabled = true
  registry_principal_ids       = { sim = module.identity.identities.sim.principal_id }
  log_analytics_workspace_id   = module.observability.log_analytics_workspace_id
  tags                         = local.tags
}

# Read-only policy for the stream processor on the built-in endpoint (service connect only).
resource "azurerm_iothub_shared_access_policy" "reader" {
  name                = "fp-stream-reader"
  resource_group_name = azurerm_resource_group.this.name
  iothub_name         = split("/", module.iothub.id)[8]
  service_connect     = true
}

# Event Hubs checkpoints for the built-in endpoint. Shared keys are off; the stream identity writes with Entra.
resource "azurerm_storage_account" "checkpoints" {
  #checkov:skip=CKV_AZURE_59:Tier B has no VNet (a NAT gateway or private endpoint would be billed); access is Entra-only.
  #checkov:skip=CKV2_AZURE_33:As above.
  #checkov:skip=CKV_AZURE_206:Checkpoints are rebuildable offsets; LRS keeps tier B free.
  #checkov:skip=CKV_AZURE_35:Container Apps on the consumption plan have no fixed egress addresses to allow-list.
  name                            = "stfpfree${random_string.suffix.result}"
  resource_group_name             = azurerm_resource_group.this.name
  location                        = var.location
  account_tier                    = "Standard"
  account_replication_type        = "LRS"
  account_kind                    = "StorageV2"
  min_tls_version                 = "TLS1_2"
  shared_access_key_enabled       = false
  local_user_enabled              = false
  allow_nested_items_to_be_public = false
  default_to_oauth_authentication = true
  tags                            = local.tags

  blob_properties {
    delete_retention_policy {
      days = 7
    }
    container_delete_retention_policy {
      days = 7
    }
  }
}

resource "azurerm_storage_container" "checkpoints" {
  name                  = "eh-checkpoints"
  storage_account_id    = azurerm_storage_account.checkpoints.id
  container_access_type = "private"
}

resource "azurerm_role_assignment" "checkpoints" {
  scope                = azurerm_storage_container.checkpoints.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = module.identity.identities.stream.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "metrics" {
  for_each             = toset(["api", "stream", "correlator", "agent", "executor"])
  scope                = module.observability.app_insights_id
  role_definition_name = "Monitoring Metrics Publisher"
  principal_id         = module.identity.identities[each.key].principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_search_service" "this" {
  count                         = var.search_enabled ? 1 : 0
  name                          = "srch-${local.prefix}-${random_string.suffix.result}"
  resource_group_name           = azurerm_resource_group.this.name
  location                      = var.location
  sku                           = "free"
  local_authentication_enabled  = false
  public_network_access_enabled = true
  tags                          = local.tags
}

locals {
  ids = module.identity.identities

  builtin = module.iothub.builtin_eventhub_endpoint
  # Event Hubs-compatible connection string for the built-in endpoint (Endpoint is sb://...; EntityPath the hub).
  builtin_connection_string = "Endpoint=${local.builtin.endpoint};SharedAccessKeyName=${azurerm_iothub_shared_access_policy.reader.name};SharedAccessKey=${azurerm_iothub_shared_access_policy.reader.primary_key};EntityPath=${local.builtin.path}"

  backend_env = merge({
    FP_EVENT_BUS              = "postgres"
    FP_EVENTHUB_NAME          = local.builtin.path
    FP_CHECKPOINT_STORAGE_URL = azurerm_storage_account.checkpoints.primary_blob_endpoint
    FP_TIMESERIES_BACKEND     = var.adx_cluster_uri == null ? "postgres" : "adx"
    FP_AUTH_MODE              = "dev"
    FP_DEV_AUTH_ENABLED       = "true" # demo sign-in (seeded personas); tier B holds synthetic data only
    FP_LLM_PROVIDER           = var.github_models_token == null ? "playbook" : "github"
    FP_LOG_LEVEL              = "INFO"
    }, var.adx_cluster_uri == null ? {} : {
    FP_ADX_CLUSTER_URI = var.adx_cluster_uri
    FP_ADX_DATABASE    = var.adx_database
  })

  inline_secrets = merge({
    FP_DATABASE_URL                       = var.database_urls.app
    FP_WORKER_DATABASE_URL                = var.database_urls.worker
    FP_DATABASE_OWNER_URL                 = var.database_urls.owner
    FP_EVENTHUB_CONNECTION_STRING         = local.builtin_connection_string
    APPLICATIONINSIGHTS_CONNECTION_STRING = module.observability.app_insights_connection_string
    }, var.github_models_token == null ? {} : {
    FP_LLM_API_KEY = var.github_models_token
  })

  llm_secret = var.github_models_token == null ? [] : ["FP_LLM_API_KEY"]

  worker = {
    min_replicas = 0
    max_replicas = 1
    cpu          = 0.25
    memory       = "0.5Gi"
  }

  apps = {
    api = {
      image             = "${local.repo}fp-api"
      identity          = "api"
      cpu               = 0.5
      memory            = "1Gi"
      min_replicas      = 0
      max_replicas      = 1
      health_path       = "/healthz"
      ingress           = { external = false, port = 8000 }
      env               = merge(local.backend_env, { FP_SERVICE_NAME = "factorypulse-api", FP_RATE_LIMIT_TRUST_FORWARDED = "true" })
      inline_secret_env = ["FP_DATABASE_URL", "APPLICATIONINSIGHTS_CONNECTION_STRING"]
    }
    web = {
      image        = "${local.repo}fp-web"
      identity     = "web"
      cpu          = 0.25
      memory       = "0.5Gi"
      min_replicas = 0
      max_replicas = 1
      health_path  = "/healthz"
      ingress      = { external = true, port = 8080 }
      env = {
        FP_API_UPSTREAM = "http://ca-${local.prefix}-api"
        FP_AUTH_MODE    = "dev"
      }
    }
    # Consuming the built-in endpoint keeps a receiver open, so the stream processor cannot scale to zero; it is
    # the one always-on replica, sized to stay inside the monthly vCPU-second grant.
    stream-processor = merge(local.worker, {
      image             = "${local.repo}fp-api"
      identity          = "stream"
      command           = ["fp-worker", "stream-processor"]
      min_replicas      = 1
      env               = merge(local.backend_env, { FP_SERVICE_NAME = "factorypulse-stream" })
      inline_secret_env = ["FP_DATABASE_URL", "FP_WORKER_DATABASE_URL", "FP_EVENTHUB_CONNECTION_STRING", "APPLICATIONINSIGHTS_CONNECTION_STRING"]
    })
    correlator = merge(local.worker, {
      image             = "${local.repo}fp-api"
      identity          = "correlator"
      command           = ["fp-worker", "correlator"]
      env               = merge(local.backend_env, { FP_SERVICE_NAME = "factorypulse-correlator" })
      inline_secret_env = ["FP_DATABASE_URL", "FP_WORKER_DATABASE_URL", "APPLICATIONINSIGHTS_CONNECTION_STRING"]
    })
    agent-worker = merge(local.worker, {
      image             = "${local.repo}fp-api"
      identity          = "agent"
      command           = ["fp-worker", "agent"]
      env               = merge(local.backend_env, { FP_SERVICE_NAME = "factorypulse-agent" })
      inline_secret_env = concat(["FP_DATABASE_URL", "FP_WORKER_DATABASE_URL", "APPLICATIONINSIGHTS_CONNECTION_STRING"], local.llm_secret)
    })
    executor = merge(local.worker, {
      image             = "${local.repo}fp-api"
      identity          = "executor"
      command           = ["fp-worker", "executor"]
      env               = merge(local.backend_env, { FP_SERVICE_NAME = "factorypulse-executor" })
      inline_secret_env = ["FP_DATABASE_URL", "FP_WORKER_DATABASE_URL", "APPLICATIONINSIGHTS_CONNECTION_STRING"]
    })
  }

  jobs = {
    migrate = {
      image             = "${local.repo}fp-api"
      identity          = "migrate"
      command           = ["fp-db", "upgrade"]
      env               = local.backend_env
      inline_secret_env = ["FP_DATABASE_OWNER_URL", "FP_DATABASE_URL"]
    }
    # IoT Hub F1 allows 8,000 messages a day: the simulator runs one line, one reading per machine every 5 s, for
    # 15 minutes (well under 2,000 messages), on demand.
    simulator = {
      image     = "${local.repo}fp-api"
      identity  = "sim"
      command   = ["fp-sim", "run", "--scenario", "mixed", "--lines", "1", "--interval", "5", "--duration", "900", "--transport", "iothub"]
      timeout_s = 1200
      env = merge(local.backend_env, {
        FP_IOTHUB_HOSTNAME = module.iothub.hostname
      })
      inline_secret_env = ["FP_DATABASE_URL"]
    }
  }
}

module "containerapps" {
  source                     = "../../modules/containerapps"
  name_prefix                = local.prefix
  environment                = "dev"
  location                   = var.location
  resource_group_name        = azurerm_resource_group.this.name
  log_analytics_workspace_id = module.observability.log_analytics_workspace_id
  image_tag                  = var.image_tag
  identities                 = local.ids
  apps                       = local.apps
  jobs                       = local.jobs
  inline_secrets             = local.inline_secrets
  tags                       = local.tags
}
