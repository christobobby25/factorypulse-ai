# Log Analytics + workspace-based Application Insights, an action group, and the platform alerts (doc 07 §5).
terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = ">= 4.81, < 5.0" }
    random  = { source = "hashicorp/random", version = ">= 3.9, < 4.0" }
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
    break-glass = {
      description = "A platform administrator opened a break-glass session into a tenant"
      severity    = 1
      query       = <<-KQL
        AppTraces
        | where Message == "break-glass session opened"
        | project TimeGenerated, session_id = tostring(Properties.session_id),
            target_org = tostring(Properties.target_org), ticket = tostring(Properties.ticket)
      KQL
    }
    agent-budget = {
      description = "Agent runs stopped by the organization's daily token budget"
      severity    = 3
      query       = <<-KQL
        AppTraces
        | where Message == "agent run finished" and tostring(Properties.status) == "BUDGET_EXCEEDED"
        | summarize runs = count()
        | where runs >= 3
      KQL
    }
    rate-limited = {
      description = "Sustained 429 responses: a client or tenant is hammering the API"
      severity    = 3
      query       = <<-KQL
        AppMetrics
        | where Name == "fp.api.rate_limited"
        | summarize refused = sum(Sum)
        | where refused > 500
      KQL
    }
    authz-denied = {
      description = "Burst of 403 responses: possible privilege probing"
      severity    = 2
      query       = <<-KQL
        AppMetrics
        | where Name == "fp.api.authz_denied"
        | summarize denied = sum(Sum)
        | where denied > 100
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

# Workbooks (doc 07 §5): one per operational view, built from the same OpenTelemetry tables as the alerts.
locals {
  workbooks = {
    streaming = {
      title = "FactoryPulse - streaming"
      tiles = {
        "Detection latency p50/p95 (ms)" = "AppMetrics | where Name == 'fp.detection.latency_ms' | summarize p50 = percentile(Max, 50), p95 = percentile(Max, 95) by bin(TimeGenerated, 5m) | render timechart"
        "Anomalies by type"              = "AppMetrics | where Name == 'fp.anomalies.detected' | summarize n = sum(Sum) by type = tostring(Properties.type), bin(TimeGenerated, 15m) | render columnchart"
        "Bus messages by queue/outcome"  = "AppMetrics | where Name == 'fp.bus.messages' | summarize n = sum(Sum) by queue = tostring(Properties.queue), outcome = tostring(Properties.outcome), bin(TimeGenerated, 15m) | render timechart"
        "Dead letters resolved"          = "AppMetrics | where Name == 'fp.bus.dead_letters.resolved' | summarize n = sum(Sum) by action = tostring(Properties.action), bin(TimeGenerated, 1h) | render columnchart"
      }
    }
    agents = {
      title = "FactoryPulse - agents, tokens and cost"
      tiles = {
        "Runs by agent and status"  = "AppMetrics | where Name == 'fp.agent.runs' | summarize n = sum(Sum) by agent = tostring(Properties['gen_ai.agent.name']), status = tostring(Properties.status), bin(TimeGenerated, 1h) | render columnchart"
        "Tokens by model"           = "AppMetrics | where Name == 'fp.agent.tokens' | summarize tokens = sum(Sum) by model = tostring(Properties['gen_ai.request.model']), bin(TimeGenerated, 1h) | render timechart"
        "Estimated cost (USD)"      = "AppMetrics | where Name == 'fp.agent.cost_usd' | summarize usd = sum(Sum) by bin(TimeGenerated, 1d) | render columnchart"
        "Run duration p95 (ms)"     = "AppMetrics | where Name == 'fp.agent.run.duration_ms' | summarize p95 = percentile(Max, 95) by agent = tostring(Properties['gen_ai.agent.name']), bin(TimeGenerated, 1h) | render timechart"
        "Approval time to decision" = "AppMetrics | where Name == 'fp.approval.time_to_decision_s' | summarize p50 = percentile(Max, 50), p95 = percentile(Max, 95) by bin(TimeGenerated, 1d) | render timechart"
      }
    }
    api = {
      title = "FactoryPulse - API and security"
      tiles = {
        "Requests and failures"     = "AppRequests | where AppRoleName == 'factorypulse-api' | summarize total = count(), failed = countif(toint(ResultCode) >= 500) by bin(TimeGenerated, 5m) | render timechart"
        "Latency p95 by route (ms)" = "AppRequests | where AppRoleName == 'factorypulse-api' | summarize p95 = percentile(DurationMs, 95) by Name | top 20 by p95"
        "429 by limiter"            = "AppMetrics | where Name == 'fp.api.rate_limited' | summarize n = sum(Sum) by limiter = tostring(Properties.limiter), bin(TimeGenerated, 15m) | render timechart"
        "403 by permission"         = "AppMetrics | where Name == 'fp.api.authz_denied' | summarize n = sum(Sum) by permission = tostring(Properties.permission) | top 20 by n"
        "Break-glass events"        = "AppMetrics | where Name == 'fp.security.break_glass' | summarize n = sum(Sum) by event = tostring(Properties.event), bin(TimeGenerated, 1d)"
        "Notifications by kind"     = "AppMetrics | where Name == 'fp.notifications' | summarize n = sum(Sum) by kind = tostring(Properties.kind), bin(TimeGenerated, 1h) | render columnchart"
      }
    }
  }
}

resource "random_uuid" "workbook" {
  for_each = local.workbooks
}

resource "azurerm_application_insights_workbook" "this" {
  for_each            = local.workbooks
  name                = random_uuid.workbook[each.key].result
  location            = var.location
  resource_group_name = var.resource_group_name
  display_name        = each.value.title
  source_id           = lower(azurerm_application_insights.this.id)
  tags                = var.tags
  data_json = jsonencode({
    version = "Notebook/1.0"
    items = [for title, query in each.value.tiles : {
      type = 3
      name = title
      content = {
        version                 = "KqlItem/1.0"
        title                   = title
        query                   = query
        size                    = 0
        timeContext             = { durationMs = 86400000 }
        queryType               = 0
        resourceType            = "microsoft.operationalinsights/workspaces"
        crossComponentResources = [azurerm_log_analytics_workspace.this.id]
      }
    }]
    isLocked = false
  })
}
