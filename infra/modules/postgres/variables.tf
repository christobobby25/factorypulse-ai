variable "name" {
  description = "Globally unique server name."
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
  description = "Compute SKU: B_Standard_B2s (dev), GP_Standard_D2ds_v5 (prod)."
  type        = string
  default     = "B_Standard_B2s"
}

variable "storage_mb" {
  description = "Storage size in MB."
  type        = number
  default     = 32768
}

variable "storage_tier" {
  description = "Premium SSD performance tier matching storage_mb."
  type        = string
  default     = "P4"
}

variable "backup_retention_days" {
  description = "Point-in-time restore window."
  type        = number
  default     = 7
}

variable "geo_redundant_backup" {
  description = "Geo-redundant backups (prod)."
  type        = bool
  default     = false
}

variable "zone" {
  description = "Primary availability zone."
  type        = string
  default     = "1"
}

variable "high_availability" {
  description = "Zone-redundant HA (prod)."
  type        = bool
  default     = false
}

variable "standby_zone" {
  description = "Standby availability zone when HA is on."
  type        = string
  default     = "2"
}

variable "delegated_subnet_id" {
  description = "Delegated subnet for private access (prod); null for public access with Entra-only auth (dev)."
  type        = string
  default     = null
}

variable "private_dns_zone_id" {
  description = "privatelink.postgres.database.azure.com zone id, required with a delegated subnet."
  type        = string
  default     = null
}

variable "entra_admin" {
  description = "Identity made Entra administrator: the migrations job."
  type = object({
    name         = string
    principal_id = string
  })
}

variable "log_analytics_workspace_id" {
  description = "Workspace for server logs."
  type        = string
}

variable "action_group_id" {
  description = "Action group for the CPU alert."
  type        = string
}

variable "tags" {
  description = "Tags applied to every resource."
  type        = map(string)
  default     = {}
}
