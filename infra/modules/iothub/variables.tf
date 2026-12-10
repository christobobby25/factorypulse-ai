variable "name" {
  description = "Globally unique IoT Hub name."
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
  description = "F1 (free, one per subscription), S1, S2 or S3."
  type        = string
  default     = "S1"
}

variable "capacity" {
  description = "Units (F1 allows 1)."
  type        = number
  default     = 1
}

variable "local_authentication_enabled" {
  description = "SAS auth for devices. Devices authenticate with per-device keys or X.509; service access is Entra-only where supported."
  type        = bool
  default     = true
}

variable "eventhub_id" {
  description = "`telemetry` hub to route to; null keeps messages on the built-in endpoint."
  type        = string
  default     = null
}

variable "eventhub_fqdn" {
  description = "Event Hubs namespace host name, required with eventhub_id."
  type        = string
  default     = null
}

variable "registry_principal_ids" {
  description = "Identities allowed to manage device identities (the simulator), keyed by workload."
  type        = map(string)
  default     = {}
}

variable "log_analytics_workspace_id" {
  description = "Workspace for diagnostics."
  type        = string
}

variable "tags" {
  description = "Tags applied to every resource."
  type        = map(string)
  default     = {}
}
