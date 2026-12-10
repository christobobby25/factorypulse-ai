# Tier B keeps its state in the same bootstrap account as tier C (container tfstate-free).
terraform {
  backend "azurerm" {
    resource_group_name = "rg-fp-tfstate"
    container_name      = "tfstate-free"
    key                 = "factorypulse.tfstate"
    use_azuread_auth    = true
    use_oidc            = true
  }
}
