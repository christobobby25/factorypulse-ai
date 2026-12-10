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

variable "throughput_units" {
  description = "Base throughput units (1 TU = 1 MB/s or 1,000 events/s in)."
  type        = number
  default     = 2
}

variable "max_throughput_units" {
  description = "Auto-inflate ceiling; equal to throughput_units disables auto-inflate."
  type        = number
  default     = 10
}

variable "partition_count" {
  description = "Partitions on `telemetry` (fixed after creation on Standard)."
  type        = number
  default     = 32
}

variable "retention_days" {
  description = "Event retention in days (replay window)."
  type        = number
  default     = 1
}

variable "consumer_groups" {
  description = "One consumer group per independent reader (doc 04 §2.1)."
  type        = list(string)
  default     = ["stream-processor", "ts-sink", "adx-ingest", "replay"]
}

variable "capture_storage_account_id" {
  description = "ADLS account for Capture (container telemetry-capture); null disables Capture."
  type        = string
  default     = null
}

variable "sender_principal_ids" {
  description = "Identities granted Data Sender on `telemetry`, keyed by workload."
  type        = map(string)
  default     = {}
}

variable "receiver_principal_ids" {
  description = "Identities granted Data Receiver on `telemetry`, keyed by workload."
  type        = map(string)
  default     = {}
}

variable "private_endpoint_subnet_id" {
  description = "Subnet for a private endpoint; null keeps a public endpoint (Entra-only access)."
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

variable "tags" {
  description = "Tags applied to every resource."
  type        = map(string)
  default     = {}
}
