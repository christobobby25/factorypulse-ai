variable "name" {
  description = "Globally unique cluster name (lowercase alphanumerics)."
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

variable "sku_name" {
  description = "Dev(No SLA)_Standard_E2a_v4 in dev; Standard_E2ads_v5 in prod."
  type        = string
  default     = "Dev(No SLA)_Standard_E2a_v4"
}

variable "capacity" {
  description = "Instance count (Dev SKU: 1)."
  type        = number
  default     = 1
}

variable "zones" {
  description = "Availability zones (prod)."
  type        = list(string)
  default     = null
}

variable "auto_stop" {
  description = "Stop the cluster when idle (dev)."
  type        = bool
  default     = true
}

variable "double_encryption" {
  description = "Infrastructure (double) encryption; set at creation only."
  type        = bool
  default     = true
}

variable "public_network_access" {
  description = "Public endpoint (dev); prod uses a private endpoint."
  type        = bool
  default     = true
}

variable "hot_cache_period" {
  description = "Hot cache window (ISO 8601 duration)."
  type        = string
  default     = "P31D"
}

variable "schema_kql" {
  description = "Database schema script (backend/src/factorypulse/timeseries/kql/schema.kql)."
  type        = string
}

variable "eventhub_id" {
  description = "`telemetry` hub to ingest from."
  type        = string
}

variable "consumer_group" {
  description = "Consumer group reserved for ADX ingestion."
  type        = string
  default     = "adx-ingest"
}

variable "viewer_client_ids" {
  description = "Client ids of identities granted database Viewer, keyed by workload."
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
