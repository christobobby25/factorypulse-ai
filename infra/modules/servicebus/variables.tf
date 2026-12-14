variable "name" {
  description = "Globally unique namespace name."
  type        = string
}

variable "location" {
  description = "Azure region."
  type        = string
}

variable "resource_group_name" {
  description = "Resource group."
  type        = string
}

variable "sku" {
  description = "Standard (dev) or Premium (prod: private endpoints)."
  type        = string
  default     = "Standard"

  validation {
    condition     = contains(["Standard", "Premium"], var.sku)
    error_message = "sku must be Standard or Premium (Basic has no topics)."
  }
}

variable "premium_messaging_units" {
  description = "Messaging units on Premium."
  type        = number
  default     = 1
}

variable "queues" {
  description = "Queues addressed directly by the application (doc 04 §3)."
  type = map(object({
    sessions           = bool
    max_delivery_count = number
    ttl                = string
    lock_duration      = string
  }))
  default = {
    "agent-tasks"      = { sessions = true, max_delivery_count = 3, ttl = "PT1H", lock_duration = "PT5M" }
    "action-execution" = { sessions = true, max_delivery_count = 5, ttl = "P1D", lock_duration = "PT1M" }
    # Fed by auto-forwarding subscriptions (var.forwarding), consumed by the correlator (M9).
    "notifications" = { sessions = true, max_delivery_count = 5, ttl = "P7D", lock_duration = "PT1M" }
  }
}

variable "topics" {
  description = "Topics and their subscriptions (a subscription is the consuming service's queue)."
  type = map(object({
    ttl           = string
    sessions      = bool
    subscriptions = list(string)
  }))
  default = {
    "anomalies"       = { ttl = "P1D", sessions = true, subscriptions = ["correlator"] }
    "incidents"       = { ttl = "P7D", sessions = false, subscriptions = ["notifications"] }
    "approval-events" = { ttl = "P7D", sessions = false, subscriptions = ["notifications"] }
    "agent-events"    = { ttl = "P7D", sessions = false, subscriptions = [] }
    "action-events"   = { ttl = "P7D", sessions = false, subscriptions = ["notifications"] }
    "business-events" = { ttl = "P1D", sessions = true, subscriptions = ["business-rules"] }
  }
}

variable "forwarding" {
  description = "Subscription name -> queue it auto-forwards to. Several topics feed one consumer through one queue."
  type        = map(string)
  default     = { notifications = "notifications" }
}

variable "role_assignments" {
  description = "Data-plane grants: key (workload), principal_id, role (sender|receiver), entity (queue/<q>, topic/<t>, subscription/<t>/<s>)."
  type = list(object({
    key          = string
    principal_id = string
    role         = string
    entity       = string
  }))
  default = []
}

variable "private_endpoint_subnet_id" {
  description = "Subnet for a private endpoint (Premium only)."
  type        = string
  default     = null
}

variable "private_dns_zone_id" {
  description = "privatelink.servicebus.windows.net zone id, required with a private endpoint."
  type        = string
  default     = null
}

variable "log_analytics_workspace_id" {
  description = "Workspace for diagnostics."
  type        = string
}

variable "action_group_id" {
  description = "Action group for the dead-letter alert."
  type        = string
}

variable "tags" {
  description = "Tags applied to every resource."
  type        = map(string)
  default     = {}
}
