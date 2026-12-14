# The services on Container Apps, and the settings contract between this Terraform and the application
# (factorypulse.core.config.Settings). Every Azure dependency is addressed by host name and reached with the
# workload's managed identity: there are no connection strings or passwords in this file.

locals {
  repo = var.image_repository == null ? "${module.registry[0].login_server}/" : "${var.image_repository}/"

  db_host = module.postgres.fqdn
  # The user name in an Entra-authenticated PostgreSQL connection is the identity's name; the password is a token
  # fetched at connect time (FP_DATABASE_AUTH=entra).
  db_url = { for k in local.backend : k => "postgresql+psycopg://${local.ids[k].name}@${local.db_host}:5432/${module.postgres.database}?sslmode=require" }

  backend_env = {
    FP_DATABASE_AUTH          = "entra"
    FP_EVENT_BUS              = "servicebus"
    FP_SERVICEBUS_NAMESPACE   = module.servicebus.fully_qualified_namespace
    FP_EVENTHUB_NAMESPACE     = module.eventhubs.fully_qualified_namespace
    FP_EVENTHUB_NAME          = module.eventhubs.eventhub_name
    FP_CHECKPOINT_STORAGE_URL = module.storage.blob_endpoint
    FP_TIMESERIES_BACKEND     = "adx"
    FP_ADX_CLUSTER_URI        = module.adx.cluster_uri
    FP_ADX_DATABASE           = module.adx.database
    FP_AUTH_MODE              = "entra"
    FP_ENTRA_TENANT_ID        = var.entra.tenant_id
    FP_ENTRA_AUDIENCE         = var.entra.api_audience
    FP_DEV_AUTH_ENABLED       = "false"
    FP_LOG_LEVEL              = "INFO"
  }

  appinsights = { APPLICATIONINSIGHTS_CONNECTION_STRING = module.keyvault.secret_ids["appinsights-connection-string"] }

  # The API connects as fp_app; workers as fp_worker. infra/scripts/entra-principals.sql maps identities to roles.
  worker_env = { for k in ["stream", "correlator", "agent", "executor"] : k => merge(local.backend_env, {
    FP_DATABASE_URL        = local.db_url[k]
    FP_WORKER_DATABASE_URL = local.db_url[k]
    FP_SERVICE_NAME        = "factorypulse-${k}"
    # JSON list (pydantic settings): the outbox destinations this worker forwards to Service Bus.
    FP_SERVICEBUS_RELAY_DESTINATIONS = jsonencode(local.relay_destinations[k])
  }) }

  # MCP server (doc 08 M6): the same tools, authorization and audit as the API for external agents. It runs as
  # fp_app, like the API, so RLS applies to every call. Entra OAuth: the token's audience is the API's.
  mcp_app = var.mcp_resource_url == null ? {} : {
    mcp = {
      image        = "${local.repo}fp-api"
      identity     = "mcp"
      command      = ["fp-mcp"]
      cpu          = 0.5
      memory       = "1Gi"
      min_replicas = var.sizes.min_replicas
      max_replicas = 3
      health_path  = "/healthz"
      ingress      = { external = true, port = 8001 }
      env = merge(local.backend_env, {
        FP_DATABASE_URL            = local.db_url.mcp
        FP_SERVICE_NAME            = "factorypulse-mcp"
        FP_MCP_RESOURCE_URL        = var.mcp_resource_url
        FP_MCP_REQUIRED_SCOPE      = "${var.entra.api_audience}/access_as_user"
        FP_PROMPT_SHIELD           = "azure"
        FP_CONTENT_SAFETY_ENDPOINT = module.ai.content_safety_endpoint
      })
      secret_env = local.appinsights
    }
  }

  apps = merge(local.mcp_app, {
    api = {
      image        = "${local.repo}fp-api"
      identity     = "api"
      cpu          = 1
      memory       = "2Gi"
      min_replicas = max(var.sizes.min_replicas, 1)
      max_replicas = 10
      health_path  = "/healthz"
      # Internal only: browsers reach the API through the web app's /api proxy (same origin, no CORS).
      ingress = { external = false, port = 8000 }
      env = merge(local.backend_env, {
        FP_DATABASE_URL = local.db_url.api
        FP_SERVICE_NAME = "factorypulse-api"
        # Reached only through the web app's nginx and the Container Apps ingress, which append the caller's
        # address to X-Forwarded-For (rate limiting per client IP, doc 07 §6).
        FP_RATE_LIMIT_TRUST_FORWARDED = "true"
      })
      secret_env = local.appinsights
    }
    web = {
      image        = "${local.repo}fp-web"
      identity     = "web"
      cpu          = 0.25
      memory       = "0.5Gi"
      min_replicas = var.sizes.min_replicas
      max_replicas = 5
      health_path  = "/healthz"
      ingress      = { external = true, port = 8080 }
      env = {
        FP_API_UPSTREAM    = "http://ca-${local.prefix}-api"
        FP_AUTH_MODE       = "entra"
        FP_ENTRA_TENANT_ID = var.entra.tenant_id
        FP_ENTRA_CLIENT_ID = var.entra.spa_client_id
        FP_ENTRA_API_SCOPE = "${var.entra.api_audience}/access_as_user"
      }
    }
    stream-processor = {
      image        = "${local.repo}fp-api"
      identity     = "stream"
      command      = ["fp-worker", "stream-processor"]
      cpu          = 1
      memory       = "2Gi"
      min_replicas = 1 # holds Event Hubs partition leases; scales with partitions, not HTTP
      max_replicas = 4
      env          = local.worker_env.stream
      secret_env   = local.appinsights
    }
    correlator = {
      image        = "${local.repo}fp-api"
      identity     = "correlator"
      command      = ["fp-worker", "correlator"]
      min_replicas = 1
      max_replicas = 2
      env          = local.worker_env.correlator
      secret_env   = local.appinsights
    }
    agent-worker = {
      image        = "${local.repo}fp-api"
      identity     = "agent"
      command      = ["fp-worker", "agent"]
      cpu          = 1
      memory       = "2Gi"
      min_replicas = 1
      max_replicas = 3
      env = merge(local.worker_env.agent, {
        FP_LLM_PROVIDER = "azure_openai"
        FP_LLM_BASE_URL = module.ai.openai_endpoint
        FP_LLM_AUTH     = "entra"
        FP_LLM_MODEL    = "orchestrator" # deployment name (modules/ai model_deployments)
        # Prompt Shields screen every untrusted tool result and user question (doc 06 §5.2).
        FP_PROMPT_SHIELD           = "azure"
        FP_CONTENT_SAFETY_ENDPOINT = module.ai.content_safety_endpoint
      })
      secret_env = local.appinsights
    }
    executor = {
      image        = "${local.repo}fp-api"
      identity     = "executor"
      command      = ["fp-worker", "executor"]
      min_replicas = 1
      max_replicas = 2
      env          = local.worker_env.executor
      secret_env   = local.appinsights
    }
  })

  jobs = {
    migrate = {
      image    = "${local.repo}fp-api"
      identity = "migrate"
      command  = ["fp-db", "upgrade-azure"]
      env = merge(local.backend_env, {
        FP_DATABASE_OWNER_URL = local.db_url.migrate
        FP_DATABASE_URL       = local.db_url.migrate
        # Workload identities mapped to database roles after the migration.
        FP_DB_PRINCIPALS = jsonencode({
          fp_app    = [local.ids.api.name, local.ids.mcp.name]
          fp_worker = [for k in ["stream", "correlator", "agent", "executor", "sim"] : local.ids[k].name]
        })
      })
    }
    simulator = {
      image     = "${local.repo}fp-api"
      identity  = "sim"
      command   = ["fp-sim", "run", "--scenario", "mixed", "--duration", "3600", "--transport", "eventhubs"]
      timeout_s = 4200
      env = merge(local.backend_env, {
        FP_DATABASE_URL = local.db_url.sim
      })
    }
    # Runs requested in the web app (M8, doc 05 §2.8): every minute, claim queued runs, stream them in real time,
    # exit when none is left. No replica runs between requests. One run per organization at a time (database).
    simulator-runner = {
      image     = "${local.repo}fp-api"
      identity  = "sim"
      command   = ["fp-worker", "simulator", "--drain"]
      schedule  = "* * * * *"
      timeout_s = 86400 + 600 # the longest run (24 h) plus margin
      env = merge(local.backend_env, {
        FP_DATABASE_URL        = local.db_url.sim
        FP_WORKER_DATABASE_URL = local.db_url.sim
        FP_SERVICE_NAME        = "factorypulse-simulator"
      })
    }
  }
}

module "containerapps" {
  source                     = "../containerapps"
  name_prefix                = local.prefix
  environment                = local.env == "prod" ? "production" : local.env
  location                   = var.location
  resource_group_name        = azurerm_resource_group.this.name
  log_analytics_workspace_id = module.observability.log_analytics_workspace_id
  infrastructure_subnet_id   = var.private_networking ? module.network[0].subnet_ids.aca : null
  zone_redundant             = var.private_networking
  workload_profiles          = var.workload_profiles
  registry_server            = var.image_repository == null ? module.registry[0].login_server : null
  image_tag                  = var.image_tag
  identities                 = local.ids
  apps                       = local.apps
  jobs                       = local.jobs
  tags                       = local.tags
}
