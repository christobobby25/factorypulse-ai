variable "name_prefix" {
  description = "Resource name prefix, e.g. fp-dev-swc."
  type        = string
}

variable "location" {
  description = "Azure region."
  type        = string
}

variable "resource_group_name" {
  description = "Resource group for the workspace and alerts."
  type        = string
}

variable "retention_days" {
  description = "Log and trace retention in days."
  type        = number
  default     = 30
}

variable "daily_quota_gb" {
  description = "Daily ingestion cap in GB (-1 for none). Keeps a runaway logger from running up a bill."
  type        = number
  default     = 1
}

variable "alert_emails" {
  description = "Addresses notified by the ops action group."
  type        = list(string)
  default     = []
}

variable "alerts_enabled" {
  description = "Enable the log-based alert rules."
  type        = bool
  default     = true
}

variable "tags" {
  description = "Tags applied to every resource."
  type        = map(string)
  default     = {}
}
