variable "name_prefix" {
  description = "Resource name prefix; also the custom subdomains (globally unique)."
  type        = string
}

variable "location" {
  description = "Region with the chosen models available (re-check before apply)."
  type        = string
}

variable "resource_group_name" {
  description = "Resource group."
  type        = string
}

variable "model_deployments" {
  description = "Deployment name => model, version, SKU and capacity (thousands of tokens per minute). Names match agent_definitions.model_deployment."
  nullable    = false
  type = map(object({
    model          = string
    version        = string
    sku            = string
    capacity_k_tpm = number
  }))
  default = {
    "orchestrator"    = { model = "gpt-4.1", version = "2025-04-14", sku = "GlobalStandard", capacity_k_tpm = 30 }
    "specialist-mini" = { model = "gpt-4.1-mini", version = "2025-04-14", sku = "GlobalStandard", capacity_k_tpm = 60 }
    "embeddings"      = { model = "text-embedding-3-small", version = "1", sku = "GlobalStandard", capacity_k_tpm = 60 }
  }
}

variable "search_sku" {
  description = "free, basic or standard."
  type        = string
  default     = "basic"
}

variable "search_replicas" {
  description = "Search replicas (2+ for the read SLA)."
  type        = number
  default     = 1
}

variable "content_safety_user_principal_ids" {
  description = "Identities that only screen text with Content Safety Prompt Shields (the MCP server), keyed by workload."
  type        = map(string)
  default     = {}
}

variable "model_user_principal_ids" {
  description = "Identities that call the models, Content Safety and Search (the agent worker), keyed by workload."
  type        = map(string)
  default     = {}
}

variable "private_endpoint_subnet_id" {
  description = "Subnet for private endpoints; null keeps public endpoints (Entra-only access)."
  type        = string
  default     = null
}

variable "private_dns_zone_ids" {
  description = "Zone ids for openai, cognitive and search, required with private endpoints."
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
