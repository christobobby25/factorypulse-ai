# Container Apps environment, one app per service and jobs for migrations and the simulator (doc 01 §3.1).
# Each workload runs as its own user-assigned identity: it pulls images, reads Key Vault references and reaches
# every data service with that identity. No registry passwords or connection-string secrets.
terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = ">= 4.81, < 5.0" }
  }
}

resource "azurerm_container_app_environment" "this" {
  name                               = "cae-${var.name_prefix}"
  location                           = var.location
  resource_group_name                = var.resource_group_name
  log_analytics_workspace_id         = var.log_analytics_workspace_id
  infrastructure_subnet_id           = var.infrastructure_subnet_id
  internal_load_balancer_enabled     = var.infrastructure_subnet_id == null ? null : var.internal_load_balancer
  infrastructure_resource_group_name = var.infrastructure_subnet_id == null ? null : "rg-${var.name_prefix}-aca-infra"
  zone_redundancy_enabled            = var.zone_redundant
  tags                               = var.tags

  dynamic "workload_profile" {
    for_each = var.workload_profiles
    content {
      name                  = workload_profile.key
      workload_profile_type = workload_profile.value.type
      minimum_count         = workload_profile.value.min
      maximum_count         = workload_profile.value.max
    }
  }
}

locals {
  # Settings every service gets: which identity DefaultAzureCredential uses, and telemetry export.
  common_env = {
    FP_ENVIRONMENT = var.environment
  }
}

resource "azurerm_container_app" "this" {
  for_each                     = var.apps
  name                         = "ca-${var.name_prefix}-${each.key}"
  container_app_environment_id = azurerm_container_app_environment.this.id
  resource_group_name          = var.resource_group_name
  revision_mode                = "Single"
  workload_profile_name        = length(var.workload_profiles) == 0 ? null : each.value.workload_profile
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [var.identities[each.value.identity].id]
  }

  dynamic "registry" {
    for_each = var.registry_server == null ? [] : [1]
    content {
      server   = var.registry_server
      identity = var.identities[each.value.identity].id
    }
  }

  dynamic "secret" {
    for_each = each.value.secret_env
    content {
      name                = lower(replace(secret.key, "_", "-"))
      key_vault_secret_id = secret.value
      identity            = var.identities[each.value.identity].id
    }
  }

  dynamic "secret" {
    for_each = toset(each.value.inline_secret_env)
    content {
      name  = lower(replace(secret.key, "_", "-"))
      value = var.inline_secrets[secret.key]
    }
  }

  dynamic "ingress" {
    for_each = each.value.ingress == null ? [] : [each.value.ingress]
    content {
      external_enabled = ingress.value.external
      target_port      = ingress.value.port
      transport        = "auto"
      # Server-sent events and agent runs hold connections open; HTTP/1.1 keep-alive is fine.
      allow_insecure_connections = false

      traffic_weight {
        latest_revision = true
        percentage      = 100
      }
    }
  }

  template {
    min_replicas = each.value.min_replicas
    max_replicas = each.value.max_replicas

    container {
      name    = each.key
      image   = "${each.value.image}:${var.image_tag}"
      cpu     = each.value.cpu
      memory  = each.value.memory
      command = each.value.command

      dynamic "env" {
        for_each = merge(local.common_env, { AZURE_CLIENT_ID = var.identities[each.value.identity].client_id }, each.value.env)
        content {
          name  = env.key
          value = env.value
        }
      }

      dynamic "env" {
        for_each = each.value.secret_env
        content {
          name        = env.key
          secret_name = lower(replace(env.key, "_", "-"))
        }
      }

      dynamic "env" {
        for_each = toset(each.value.inline_secret_env)
        content {
          name        = env.key
          secret_name = lower(replace(env.key, "_", "-"))
        }
      }

      dynamic "liveness_probe" {
        for_each = each.value.health_path == null ? [] : [1]
        content {
          transport = "HTTP"
          path      = each.value.health_path
          port      = each.value.ingress.port
        }
      }

      dynamic "readiness_probe" {
        for_each = each.value.health_path == null ? [] : [1]
        content {
          transport = "HTTP"
          path      = each.value.health_path
          port      = each.value.ingress.port
        }
      }
    }

    dynamic "http_scale_rule" {
      for_each = each.value.ingress == null ? [] : [1]
      content {
        name                = "http"
        concurrent_requests = tostring(each.value.http_concurrency)
      }
    }
  }
}

resource "azurerm_container_app_job" "this" {
  for_each                     = var.jobs
  name                         = "caj-${var.name_prefix}-${each.key}"
  location                     = var.location
  resource_group_name          = var.resource_group_name
  container_app_environment_id = azurerm_container_app_environment.this.id
  replica_timeout_in_seconds   = each.value.timeout_s
  replica_retry_limit          = 1
  workload_profile_name        = length(var.workload_profiles) == 0 ? null : "Consumption"
  tags                         = var.tags

  dynamic "manual_trigger_config" {
    for_each = each.value.schedule == null ? [1] : []
    content {
      parallelism              = 1
      replica_completion_count = 1
    }
  }

  dynamic "schedule_trigger_config" {
    for_each = each.value.schedule == null ? [] : [1]
    content {
      cron_expression          = each.value.schedule
      parallelism              = 1
      replica_completion_count = 1
    }
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [var.identities[each.value.identity].id]
  }

  dynamic "registry" {
    for_each = var.registry_server == null ? [] : [1]
    content {
      server   = var.registry_server
      identity = var.identities[each.value.identity].id
    }
  }

  dynamic "secret" {
    for_each = toset(each.value.inline_secret_env)
    content {
      name  = lower(replace(secret.key, "_", "-"))
      value = var.inline_secrets[secret.key]
    }
  }

  template {
    container {
      name    = each.key
      image   = "${each.value.image}:${var.image_tag}"
      cpu     = each.value.cpu
      memory  = each.value.memory
      command = each.value.command

      dynamic "env" {
        for_each = merge(local.common_env, { AZURE_CLIENT_ID = var.identities[each.value.identity].client_id }, each.value.env)
        content {
          name  = env.key
          value = env.value
        }
      }

      dynamic "env" {
        for_each = toset(each.value.inline_secret_env)
        content {
          name        = env.key
          secret_name = lower(replace(env.key, "_", "-"))
        }
      }
    }
  }
}
