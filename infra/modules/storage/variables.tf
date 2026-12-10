variable "name" {
  description = "Globally unique storage account name (3-24 lowercase alphanumerics)."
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

variable "replication_type" {
  description = "LRS in dev, ZRS in prod."
  type        = string
  default     = "LRS"
}

variable "containers" {
  description = "Blob containers to create."
  type        = list(string)
  default     = ["telemetry-capture", "eh-checkpoints", "knowledge-docs", "exports"]
}

variable "role_assignments" {
  description = "Data-plane grants: key (workload), principal_id, role, scope (\"account\" or a container name)."
  type = list(object({
    key          = string
    principal_id = string
    role         = string
    scope        = string
  }))
  default = []
}

variable "private_endpoint_subnet_id" {
  description = "Subnet for private endpoints; null keeps a public endpoint (Entra-only access)."
  type        = string
  default     = null
}

variable "private_dns_zone_ids" {
  description = "Zone ids keyed by sub-resource (blob, dfs), used with private endpoints."
  type        = map(string)
  default     = {}
}

variable "tags" {
  description = "Tags applied to every resource."
  type        = map(string)
  default     = {}
}

variable "log_analytics_workspace_id" {
  description = "Workspace receiving blob service logs; null disables diagnostics."
  type        = string
  default     = null
}
