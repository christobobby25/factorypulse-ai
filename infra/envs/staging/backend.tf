# Remote state in the bootstrap storage account, authenticated with Entra ID (no access keys). The account name is
# supplied at init: terraform init -backend-config="storage_account_name=<from infra/bootstrap output>".
terraform {
  backend "azurerm" {
    resource_group_name = "rg-fp-tfstate"
    container_name      = "tfstate-staging"
    key                 = "factorypulse.tfstate"
    use_azuread_auth    = true
    use_oidc            = true
  }
}
