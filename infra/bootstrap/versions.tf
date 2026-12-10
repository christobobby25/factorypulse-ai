# One-time bootstrap, applied by a subscription Owner with `az login` (local state, kept out of git; it holds no
# secrets). It creates what every other root depends on: the remote-state account, the Entra app registrations for
# sign-in, and the GitHub OIDC identities that CI deploys with.
terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.81"
    }
    azuread = {
      source  = "hashicorp/azuread"
      version = "~> 3.10"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.9"
    }
  }
}

provider "azurerm" {
  subscription_id     = var.subscription_id
  storage_use_azuread = true

  features {}
}

provider "azuread" {}
