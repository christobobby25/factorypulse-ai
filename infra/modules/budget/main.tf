# Monthly cost budget on the environment's resource group, alerting at 50/80/100 % of actual and 100 % forecast.
terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = ">= 4.81, < 5.0" }
  }
}

resource "azurerm_consumption_budget_resource_group" "this" {
  name              = "budget-${var.name}"
  resource_group_id = var.resource_group_id
  amount            = var.amount
  time_grain        = "Monthly"

  time_period {
    start_date = var.start_date
  }

  dynamic "notification" {
    for_each = { actual-50 = ["Actual", 50], actual-80 = ["Actual", 80], actual-100 = ["Actual", 100], forecast-100 = ["Forecasted", 100] }
    content {
      enabled        = true
      threshold_type = notification.value[0]
      threshold      = notification.value[1]
      operator       = "GreaterThanOrEqualTo"
      contact_emails = var.contact_emails
      contact_groups = var.action_group_id == null ? [] : [var.action_group_id]
    }
  }
}
