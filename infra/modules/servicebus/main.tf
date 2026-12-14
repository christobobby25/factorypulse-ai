# Service Bus: the Azure implementation of the event bus (doc 04 §3). Entities mirror the Postgres bus exactly:
# topics fan out to subscriptions, queues are addressed directly, sessions give per-key ordering.
terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = ">= 4.81, < 5.0" }
  }
}

resource "azurerm_servicebus_namespace" "this" {
  name                          = var.name
  location                      = var.location
  resource_group_name           = var.resource_group_name
  sku                           = var.sku
  capacity                      = var.sku == "Premium" ? var.premium_messaging_units : 0
  premium_messaging_partitions  = var.sku == "Premium" ? 1 : 0
  local_auth_enabled            = false
  minimum_tls_version           = "1.2"
  public_network_access_enabled = var.private_endpoint_subnet_id == null
  tags                          = var.tags

  identity {
    type = "SystemAssigned"
  }
}

resource "azurerm_servicebus_queue" "this" {
  for_each                                = var.queues
  name                                    = each.key
  namespace_id                            = azurerm_servicebus_namespace.this.id
  requires_session                        = each.value.sessions
  max_delivery_count                      = each.value.max_delivery_count
  default_message_ttl                     = each.value.ttl
  lock_duration                           = each.value.lock_duration
  dead_lettering_on_message_expiration    = true
  requires_duplicate_detection            = true
  duplicate_detection_history_time_window = "PT10M"
}

resource "azurerm_servicebus_topic" "this" {
  for_each                                = var.topics
  name                                    = each.key
  namespace_id                            = azurerm_servicebus_namespace.this.id
  default_message_ttl                     = each.value.ttl
  requires_duplicate_detection            = true
  duplicate_detection_history_time_window = "PT10M"
}

locals {
  subscriptions = merge([
    for topic, t in var.topics : {
      for sub in t.subscriptions : "${topic}/${sub}" => { topic = topic, name = sub, sessions = t.sessions }
    }
  ]...)
}

resource "azurerm_servicebus_subscription" "this" {
  for_each                             = local.subscriptions
  name                                 = each.value.name
  topic_id                             = azurerm_servicebus_topic.this[each.value.topic].id
  max_delivery_count                   = 5
  requires_session                     = each.value.sessions
  dead_lettering_on_message_expiration = true
  lock_duration                        = "PT1M"
  # Forwarded messages keep their SessionId, so a session-enabled target queue still orders them per key.
  forward_to = lookup(var.forwarding, each.value.name, null) == null ? null : azurerm_servicebus_queue.this[var.forwarding[each.value.name]].name
}

# Grants per entity: { key, principal_id, role = "sender" | "receiver", entity = "queue/<name>" | "topic/<name>" |
# "subscription/<topic>/<name>" }.
locals {
  role_names = {
    sender   = "Azure Service Bus Data Sender"
    receiver = "Azure Service Bus Data Receiver"
  }
  entity_ids = merge(
    { for k, q in azurerm_servicebus_queue.this : "queue/${k}" => q.id },
    { for k, t in azurerm_servicebus_topic.this : "topic/${k}" => t.id },
    { for k, s in azurerm_servicebus_subscription.this : "subscription/${k}" => s.id },
  )
}

resource "azurerm_role_assignment" "this" {
  for_each             = { for g in var.role_assignments : "${g.key}:${g.role}:${g.entity}" => g }
  scope                = local.entity_ids[each.value.entity]
  role_definition_name = local.role_names[each.value.role]
  principal_id         = each.value.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_private_endpoint" "this" {
  count               = var.sku == "Premium" && var.private_endpoint_subnet_id != null ? 1 : 0
  name                = "pe-${var.name}"
  location            = var.location
  resource_group_name = var.resource_group_name
  subnet_id           = var.private_endpoint_subnet_id
  tags                = var.tags

  private_service_connection {
    name                           = "psc-${var.name}"
    private_connection_resource_id = azurerm_servicebus_namespace.this.id
    subresource_names              = ["namespace"]
    is_manual_connection           = false
  }

  private_dns_zone_group {
    name                 = "default"
    private_dns_zone_ids = [var.private_dns_zone_id]
  }
}

resource "azurerm_monitor_diagnostic_setting" "this" {
  name                       = "diag-to-law"
  target_resource_id         = azurerm_servicebus_namespace.this.id
  log_analytics_workspace_id = var.log_analytics_workspace_id

  enabled_log {
    category_group = "allLogs"
  }

  enabled_metric {
    category = "AllMetrics"
  }
}

resource "azurerm_monitor_metric_alert" "dead_letters" {
  name                = "alert-${var.name}-dlq"
  resource_group_name = var.resource_group_name
  scopes              = [azurerm_servicebus_namespace.this.id]
  description         = "Dead-lettered messages present"
  severity            = 2
  frequency           = "PT5M"
  window_size         = "PT15M"
  tags                = var.tags

  criteria {
    metric_namespace = "Microsoft.ServiceBus/namespaces"
    metric_name      = "DeadletteredMessages"
    aggregation      = "Maximum"
    operator         = "GreaterThan"
    threshold        = 0
  }

  action {
    action_group_id = var.action_group_id
  }
}
