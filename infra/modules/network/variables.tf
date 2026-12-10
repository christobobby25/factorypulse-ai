variable "name_prefix" {
  description = "Resource name prefix."
  type        = string
}

variable "location" {
  description = "Azure region (also used in the ADX private DNS zone name)."
  type        = string
}

variable "resource_group_name" {
  description = "Resource group for network resources."
  type        = string
}

variable "address_space" {
  description = "VNet address space; subnets are carved from it."
  type        = string
  default     = "10.40.0.0/16"
}

variable "tags" {
  description = "Tags applied to every resource."
  type        = map(string)
  default     = {}
}
