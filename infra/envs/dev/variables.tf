variable "subscription_id" {
  description = "Target subscription (from the CI environment or ARM_SUBSCRIPTION_ID)."
  type        = string
  default     = null
}

variable "environment" {
  description = "dev, staging or prod."
  type        = string
}

variable "location" {
  description = "Azure region."
  type        = string
}

variable "location_short" {
  description = "Short region code used in names."
  type        = string
}

variable "image_tag" {
  description = "Image tag to deploy (git SHA); set by the deploy workflow."
  type        = string
  default     = "latest"
}

variable "image_repository" {
  description = "Image repository prefix; null uses the environment's ACR."
  type        = string
  default     = null
}

variable "private_networking" {
  description = "VNet integration and private endpoints."
  type        = bool
}

variable "entra" {
  description = "Outputs of infra/bootstrap: tenant id, API audience, SPA client id."
  type = object({
    tenant_id     = string
    api_audience  = string
    spa_client_id = string
  })
}

variable "sizes" {
  description = "SKUs and capacities (see modules/platform/variables.tf)."
  type = object({
    postgres_sku          = string
    postgres_storage_mb   = number
    postgres_storage_tier = string
    postgres_ha           = bool
    eventhubs_tu          = number
    eventhubs_max_tu      = number
    eventhubs_partitions  = number
    iothub_sku            = string
    adx_sku               = string
    adx_capacity          = number
    servicebus_sku        = string
    registry_sku          = string
    storage_replication   = string
    search_sku            = string
    log_retention_days    = number
    log_daily_quota_gb    = number
    min_replicas          = number
  })
}

variable "workload_profiles" {
  description = "Container Apps workload profiles."
  type = map(object({
    type = string
    min  = number
    max  = number
  }))
  default = {}
}

variable "alert_emails" {
  description = "Ops and budget notification addresses."
  type        = list(string)
  default     = []
}

variable "budget_amount" {
  description = "Monthly budget."
  type        = number
}

variable "budget_start_date" {
  description = "Budget start (first day of a month, RFC 3339)."
  type        = string
}

variable "secret_expiration_date" {
  description = "Expiry for Key Vault secrets."
  type        = string
}

variable "mcp_resource_url" {
  description = "Public URL of the MCP server's /mcp endpoint; the MCP server is deployed only when set."
  type        = string
  default     = null
}
