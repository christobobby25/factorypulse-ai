# One user-assigned managed identity per workload (doc 07 §4). Role assignments are made by the modules that own
# the target resources, so each grant sits next to the resource it opens.
terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = ">= 4.81, < 5.0" }
  }
}

resource "azurerm_user_assigned_identity" "this" {
  for_each            = toset(var.workloads)
  name                = "id-${var.name_prefix}-${each.key}"
  location            = var.location
  resource_group_name = var.resource_group_name
  tags                = var.tags
}
