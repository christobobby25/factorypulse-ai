variable "subscription_id" {
  description = "Target subscription (from ARM_SUBSCRIPTION_ID or the CI environment)."
  type        = string
  default     = null
}

variable "location" {
  description = "Azure region."
  type        = string
  default     = "swedencentral"
}

variable "location_short" {
  description = "Short region code used in names."
  type        = string
  default     = "swc"
}

variable "image_repository" {
  description = "Public image repository prefix, e.g. ghcr.io/<owner>/factorypulse-ai (GHCR is free for public images)."
  type        = string
}

variable "image_tag" {
  description = "Image tag (git SHA) to deploy."
  type        = string
  default     = "latest"
}

variable "database_urls" {
  description = "Connection URLs on the external free Postgres host (e.g. Neon): owner (migrations), app (fp_app_login, RLS) and worker (fp_worker_login)."
  type = object({
    owner  = string
    app    = string
    worker = string
  })
  sensitive = true
}

variable "github_models_token" {
  description = "Fine-grained GitHub token with the models:read permission, for GitHub Models (free tier). Null uses the offline playbook model."
  type        = string
  default     = null
  sensitive   = true
}

variable "adx_cluster_uri" {
  description = "URI of an Azure Data Explorer free cluster (created at dataexplorer.azure.com; it cannot be created through ARM). Null keeps time series in Postgres."
  type        = string
  default     = null
}

variable "adx_database" {
  description = "Database on the free ADX cluster."
  type        = string
  default     = "telemetry"
}

variable "search_enabled" {
  description = "Create an AI Search Free service (one per subscription) for the knowledge index."
  type        = bool
  default     = false
}

variable "budget_contact_emails" {
  description = "Addresses notified by the US$1 budget. Set at least one before applying."
  type        = list(string)

  validation {
    condition     = length(var.budget_contact_emails) > 0
    error_message = "Set budget_contact_emails: the budget alert is the safety net for tier B."
  }
}

variable "budget_start_date" {
  description = "First day of the current or a future month (RFC 3339)."
  type        = string
}
