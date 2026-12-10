terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = ">= 4.81, < 5.0" }
    random  = { source = "hashicorp/random", version = ">= 3.9, < 4.0" }
  }
}
