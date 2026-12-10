variable "name" {
  description = "Budget name suffix."
  type        = string
}

variable "resource_group_id" {
  description = "Resource group the budget covers."
  type        = string
}

variable "amount" {
  description = "Monthly budget in the billing currency."
  type        = number
}

variable "start_date" {
  description = "First day of a month, RFC 3339 (e.g. 2027-01-01T00:00:00Z). Must not be in the past at creation."
  type        = string
}

variable "contact_emails" {
  description = "Addresses notified at each threshold."
  type        = list(string)
  default     = []
}

variable "action_group_id" {
  description = "Optional action group notified at each threshold."
  type        = string
  default     = null
}
