# Log Analytics + workspace-based Application Insights, an action group, and the platform alerts (doc 07 §5).
terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = ">= 4.81, < 5.0" }
  }
}

resource "azurerm_log_analytics_workspace" "this" {
  name                = "log-${var.name_prefix}"
  location            = var.location
  resource_group_name = var.resource_group_name
  sku                 = "PerGB2018"
  retention_in_days   = var.retention_days
  daily_quota_gb      = var.daily_quota_gb
  tags                = var.tags
}

resource "azurerm_application_insights" "this" {
  name                = "appi-${var.name_prefix}"
  location            = var.location
  resource_group_name = var.resource_group_name
  workspace_id        = azurerm_log_analytics_workspace.this.id
  application_type    = "other"
  retention_in_days   = var.retention_days
  # Ingestion with Entra tokens only: services authenticate with their managed identity.
  local_authentication_enabled = false
  tags                         = var.tags
}

resource "azurerm_monitor_action_group" "ops" {
  name                = "ag-${var.name_prefix}-ops"
  resource_group_name = var.resource_group_name
  short_name          = "fp-ops"
  tags                = var.tags

  dynamic "email_receiver" {
    for_each = var.alert_emails
    content {
      name                    = "email-${email_receiver.key}"
      email_address           = email_receiver.value
      use_common_alert_schema = true
    }
  }
}

# Log-based alerts over the services' OpenTelemetry data (doc 07 §5). Metric alerts on individual resources
# (Postgres CPU, Service Bus dead letters) live in those modules' callers.
locals {
  log_alerts = {
    agent-failure-rate = {
      description = "More than 10 % of agent runs failed over 15 minutes"
      severity    = 2
      query       = <<-KQL
        AppTraces
        | where Message == "agent run finished"
        | extend status = tostring(Properties.status)
        | summarize total = count(), failed = countif(status in ("FAILED", "TIMED_OUT"))
        | where total >= 5 and todouble(failed) / total > 0.10
      KQL
    }
    api-5xx = {
      description = "API 5xx responses above 2 % over 15 minutes"
      severity    = 2
      query       = <<-KQL
        AppRequests
        | where AppRoleName == "factorypulse-api"
        | summarize total = count(), errors = countif(toint(ResultCode) >= 500)
        | where total >= 50 and todouble(errors) / total > 0.02
      KQL
    }
    stream-lag = {
      description = "Telemetry detection latency above 60 s"
      severity    = 2
      query       = <<-KQL
        AppMetrics
        | where Name == "fp.detection.latency_ms"
        | summarize p95 = percentile(Max, 95)
        | where p95 > 60000
      KQL
    }
  }
}

resource "azurerm_monitor_scheduled_query_rules_alert_v2" "this" {
  for_each             = local.log_alerts
  name                 = "alert-${var.name_prefix}-${each.key}"
  location             = var.location
  resource_group_name  = var.resource_group_name
  description          = each.value.description
  severity             = each.value.severity
  scopes               = [azurerm_log_analytics_workspace.this.id]
  evaluation_frequency = "PT5M"
  window_duration      = "PT15M"
  enabled              = var.alerts_enabled
  tags                 = var.tags

  criteria {
    query                   = each.value.query
    time_aggregation_method = "Count"
    operator                = "GreaterThan"
    threshold               = 0
    failing_periods {
      minimum_failing_periods_to_trigger_alert = 1
      number_of_evaluation_periods             = 1
    }
  }

  action {
    action_groups = [azurerm_monitor_action_group.ops.id]
  }
}
