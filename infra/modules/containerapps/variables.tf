variable "name_prefix" {
  description = "Resource name prefix."
  type        = string
}

variable "environment" {
  description = "Application environment name (FP_ENVIRONMENT): dev, staging or production."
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

variable "log_analytics_workspace_id" {
  description = "Workspace receiving container logs."
  type        = string
}

variable "infrastructure_subnet_id" {
  description = "Delegated subnet for VNet integration (prod); null for the public consumption environment."
  type        = string
  default     = null
}

variable "internal_load_balancer" {
  description = "With VNet integration: internal-only ingress (fronted by Front Door or a gateway)."
  type        = bool
  default     = false
}

variable "zone_redundant" {
  description = "Zone redundancy (requires VNet integration)."
  type        = bool
  default     = false
}

variable "workload_profiles" {
  description = "Workload profiles (prod); empty uses the consumption-only environment."
  type = map(object({
    type = string
    min  = number
    max  = number
  }))
  default = {}
}

variable "registry_server" {
  description = "Private registry login server pulled with each app's identity; null for public images (e.g. GHCR)."
  type        = string
  default     = null
}

variable "image_tag" {
  description = "Image tag deployed to every app (the git SHA)."
  type        = string
}

variable "identities" {
  description = "Workload identities from the identity module."
  type = map(object({
    id           = string
    name         = string
    principal_id = string
    client_id    = string
  }))
}

variable "apps" {
  description = "Services. ingress = null for workers; secret_env maps variable name => Key Vault secret id."
  type = map(object({
    image            = string
    identity         = string
    command          = optional(list(string))
    cpu              = optional(number, 0.5)
    memory           = optional(string, "1Gi")
    min_replicas     = optional(number, 0)
    max_replicas     = optional(number, 3)
    http_concurrency = optional(number, 50)
    workload_profile = optional(string, "Consumption")
    health_path      = optional(string)
    ingress = optional(object({
      external = bool
      port     = number
    }))
    env        = optional(map(string), {})
    secret_env = optional(map(string), {})
    # Names of variables whose values come from var.inline_secrets (tier B, where Key Vault is not used).
    inline_secret_env = optional(list(string), [])
  }))
}

variable "jobs" {
  description = "Jobs: manually triggered (migrations, ad-hoc simulator runs), or on a cron schedule when `schedule` is set (the simulator runner)."
  type = map(object({
    image     = string
    identity  = string
    command   = list(string)
    cpu       = optional(number, 0.5)
    memory    = optional(string, "1Gi")
    timeout_s = optional(number, 1800)
    schedule  = optional(string) # cron expression; null = manual trigger
    env       = optional(map(string), {})
    # Names of variables whose values come from var.inline_secrets.
    inline_secret_env = optional(list(string), [])
  }))
  default = {}
}

variable "tags" {
  description = "Tags applied to every resource."
  type        = map(string)
  default     = {}
}

variable "inline_secrets" {
  description = "Secret values stored as Container Apps secrets, keyed by variable name. Tier B only: tier C uses Key Vault references (secret_env) and leaves this empty."
  type        = map(string)
  default     = {}
  sensitive   = true
}
