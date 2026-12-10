variable "name" {
  description = "Globally unique Key Vault name (3-24 characters)."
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

variable "secret_reader_principal_ids" {
  description = "Workload identities allowed to read secrets, keyed by workload."
  type        = map(string)
  default     = {}
}

variable "secrets" {
  description = "Secrets to store, by name."
  type        = map(string)
  default     = {}
  sensitive   = true
}

variable "secret_expiration_date" {
  description = "Expiry stamped on stored secrets (RFC 3339); rotate before it."
  type        = string
}

variable "allowed_ip_ranges" {
  description = "Public IP ranges allowed through the firewall when no private endpoint is used."
  type        = list(string)
  default     = []
}

variable "private_endpoint_subnet_id" {
  description = "Subnet for a private endpoint; null keeps a public endpoint (Entra-only access)."
  type        = string
  default     = null
}

variable "private_dns_zone_id" {
  description = "privatelink.vaultcore.azure.net zone id, required with a private endpoint."
  type        = string
  default     = null
}

variable "log_analytics_workspace_id" {
  description = "Workspace for audit logs."
  type        = string
}

variable "tags" {
  description = "Tags applied to every resource."
  type        = map(string)
  default     = {}
}
