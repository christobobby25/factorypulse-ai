variable "environment" {
  description = "dev, staging or prod."
  type        = string

  validation {
    condition     = contains(["dev", "staging", "prod"], var.environment)
    error_message = "environment must be dev, staging or prod."
  }
}

variable "location" {
  description = "Azure region (one with the chosen OpenAI models)."
  type        = string
}

variable "location_short" {
  description = "Short region code used in names, e.g. swc."
  type        = string
}

variable "image_tag" {
  description = "Image tag (git SHA) deployed to every app."
  type        = string
}

variable "image_repository" {
  description = "Repository prefix for images; null uses the environment's ACR (fp-api, fp-web)."
  type        = string
  default     = null
}

variable "private_networking" {
  description = "VNet integration, private endpoints and no public data-plane access (prod)."
  type        = bool
  default     = false
}

variable "entra" {
  description = "Entra ID settings from infra/bootstrap: tenant, API audience and SPA client id."
  type = object({
    tenant_id     = string
    api_audience  = string
    spa_client_id = string
  })
}

variable "mcp_resource_url" {
  description = <<-EOT
    Public URL of the MCP server's /mcp endpoint (its OAuth protected-resource identifier, RFC 9728), e.g.
    https://mcp.example.com/mcp. The MCP server is deployed only when this is set: the URL must be known before the
    app exists, so it is a custom domain or the predictable ca-<prefix>-mcp.<environment domain> host.
  EOT
  type        = string
  default     = null
}

variable "sizes" {
  description = "Per-environment SKUs and capacities."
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
  description = "Container Apps workload profiles (prod); empty for consumption only."
  type = map(object({
    type = string
    min  = number
    max  = number
  }))
  default = {}
}

variable "model_deployments" {
  description = "Azure OpenAI deployments; null keeps the module default (orchestrator, specialist-mini, embeddings)."
  type = map(object({
    model          = string
    version        = string
    sku            = string
    capacity_k_tpm = number
  }))
  default = null
}

variable "alert_emails" {
  description = "Ops and budget notification addresses."
  type        = list(string)
  default     = []
}

variable "budget_amount" {
  description = "Monthly budget for the environment's resource group."
  type        = number
}

variable "budget_start_date" {
  description = "First day of the current or a future month (RFC 3339)."
  type        = string
}

variable "secret_expiration_date" {
  description = "Expiry stamped on Key Vault secrets."
  type        = string
}

variable "tags" {
  description = "Extra tags."
  type        = map(string)
  default     = {}
}
