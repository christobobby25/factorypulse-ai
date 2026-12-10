variable "subscription_id" {
  description = "Subscription that hosts state and every environment."
  type        = string
  default     = null
}

variable "location" {
  description = "Region for the state account."
  type        = string
  default     = "swedencentral"
}

variable "github_repository" {
  description = "owner/name of the GitHub repository whose workflows deploy (OIDC subject)."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$", var.github_repository))
    error_message = "github_repository must be owner/name, with no wildcards."
  }
}

variable "environments" {
  description = "Deployable environments: one state container, one GitHub environment and one deployer identity each."
  type        = set(string)
  default     = ["dev", "staging", "prod", "free"]
}

variable "web_redirect_uris" {
  description = "SPA redirect URIs (the web app's URL per environment, plus the local dev server)."
  type        = list(string)
  default     = ["http://localhost:5173/", "http://localhost:8080/"]
}
