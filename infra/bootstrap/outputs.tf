output "state_storage_account" {
  description = "Pass to each environment: terraform init -backend-config=\"storage_account_name=<this>\"."
  value       = azurerm_storage_account.tfstate.name
}

output "entra" {
  description = "Value for the `entra` variable of every environment."
  value = {
    tenant_id     = data.azurerm_client_config.current.tenant_id
    api_audience  = azuread_application_identifier_uri.api.identifier_uri
    spa_client_id = azuread_application.web.client_id
  }
}

output "github_variables" {
  description = "Set as GitHub environment variables (not secrets: none of these are credentials)."
  value = {
    AZURE_TENANT_ID       = data.azurerm_client_config.current.tenant_id
    AZURE_SUBSCRIPTION_ID = data.azurerm_subscription.current.subscription_id
    AZURE_CLIENT_ID       = { for k, a in azuread_application.deployer : k => a.client_id }
    AZURE_PLAN_CLIENT_ID  = azuread_application.plan.client_id
    TF_STATE_ACCOUNT      = azurerm_storage_account.tfstate.name
  }
}
