# GitHub Actions deploys with OIDC federation: no client secrets anywhere. Each GitHub environment (dev, staging,
# prod, free) has its own identity, trusted only for jobs that run in that environment (protection rules and
# reviewers are configured on the GitHub side). Pull requests get a read-only identity for `terraform plan`.

locals {
  oidc_issuer   = "https://token.actions.githubusercontent.com"
  oidc_audience = "api://AzureADTokenExchange"

  # Data-plane roles the platform grants to workload identities; the deployers may assign these and nothing else.
  assignable_roles = toset([
    "AcrPull",
    "Azure Event Hubs Data Receiver",
    "Azure Event Hubs Data Sender",
    "Azure Service Bus Data Receiver",
    "Azure Service Bus Data Sender",
    "Cognitive Services OpenAI User",
    "Cognitive Services User",
    "IoT Hub Registry Contributor",
    "Key Vault Secrets Officer",
    "Key Vault Secrets User",
    "Monitoring Metrics Publisher",
    "Search Index Data Contributor",
    "Search Index Data Reader",
    "Storage Blob Data Contributor",
    "Storage Blob Data Reader",
  ])

  assignable_guids = join(", ", [for r in data.azurerm_role_definition.assignable : basename(r.role_definition_id)])

  # Constrained delegation: role assignments may be created or deleted only for the roles above, so a compromised
  # pipeline cannot grant itself Owner or User Access Administrator.
  rbac_condition = <<-COND
    (
      (
        !(ActionMatches{'Microsoft.Authorization/roleAssignments/write'})
      )
      OR
      (
        @Request[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {${local.assignable_guids}}
      )
    )
    AND
    (
      (
        !(ActionMatches{'Microsoft.Authorization/roleAssignments/delete'})
      )
      OR
      (
        @Resource[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {${local.assignable_guids}}
      )
    )
  COND
}

data "azurerm_role_definition" "assignable" {
  for_each = local.assignable_roles
  name     = each.key
}

resource "azuread_application" "deployer" {
  for_each     = var.environments
  display_name = "factorypulse-deploy-${each.key}"
}

resource "azuread_service_principal" "deployer" {
  for_each  = var.environments
  client_id = azuread_application.deployer[each.key].client_id
}

resource "azuread_application_federated_identity_credential" "deployer" {
  #checkov:skip=CKV_AZURE_249:The subject is repo:<owner>/<name>:<context> with no wildcards; Checkov cannot resolve var.github_repository, which is validated against that pattern.
  for_each       = var.environments
  application_id = azuread_application.deployer[each.key].id
  display_name   = "github-${each.key}"
  description    = "GitHub Actions jobs running in the ${each.key} environment."
  issuer         = local.oidc_issuer
  audiences      = [local.oidc_audience]
  subject        = "repo:${var.github_repository}:environment:${each.key}"
}

# Environments create their own resource groups, so the deployer works at subscription scope.
resource "azurerm_role_assignment" "deployer_contributor" {
  for_each             = var.environments
  scope                = data.azurerm_subscription.current.id
  role_definition_name = "Contributor"
  principal_id         = azuread_service_principal.deployer[each.key].object_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "deployer_rbac" {
  for_each             = var.environments
  scope                = data.azurerm_subscription.current.id
  role_definition_name = "Role Based Access Control Administrator"
  principal_id         = azuread_service_principal.deployer[each.key].object_id
  principal_type       = "ServicePrincipal"
  condition_version    = "2.0"
  condition            = local.rbac_condition
  description          = "Assign only the platform's data-plane roles (constrained delegation)."
}

resource "azurerm_role_assignment" "deployer_state" {
  for_each             = var.environments
  scope                = azurerm_storage_container.tfstate[each.key].id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azuread_service_principal.deployer[each.key].object_id
  principal_type       = "ServicePrincipal"
}

# Read-only identity for `terraform plan` on pull requests.
resource "azuread_application" "plan" {
  display_name = "factorypulse-plan"
}

resource "azuread_service_principal" "plan" {
  client_id = azuread_application.plan.client_id
}

resource "azuread_application_federated_identity_credential" "plan" {
  #checkov:skip=CKV_AZURE_249:The subject is repo:<owner>/<name>:<context> with no wildcards; Checkov cannot resolve var.github_repository, which is validated against that pattern.
  application_id = azuread_application.plan.id
  display_name   = "github-pull-request"
  description    = "GitHub Actions pull_request jobs (plan only)."
  issuer         = local.oidc_issuer
  audiences      = [local.oidc_audience]
  subject        = "repo:${var.github_repository}:pull_request"
}

resource "azurerm_role_assignment" "plan_reader" {
  scope                = data.azurerm_subscription.current.id
  role_definition_name = "Reader"
  principal_id         = azuread_service_principal.plan.object_id
  principal_type       = "ServicePrincipal"
}

# Plan reads state but never writes it (terraform plan -lock=false).
resource "azurerm_role_assignment" "plan_state" {
  scope                = azurerm_storage_account.tfstate.id
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = azuread_service_principal.plan.object_id
  principal_type       = "ServicePrincipal"
}
