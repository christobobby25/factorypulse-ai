data "azurerm_client_config" "current" {}

data "azurerm_subscription" "current" {}

locals {
  tags = {
    application = "factorypulse"
    managed_by  = "terraform"
    component   = "bootstrap"
  }
}

resource "random_string" "suffix" {
  length  = 6
  upper   = false
  special = false
}

# --- Remote state ----------------------------------------------------------------------------------------------------
# Entra-only (no shared keys), versioned, with soft delete, so a bad apply or a deleted blob can be recovered.

resource "azurerm_resource_group" "tfstate" {
  name     = "rg-fp-tfstate"
  location = var.location
  tags     = local.tags
}

resource "azurerm_storage_account" "tfstate" {
  #checkov:skip=CKV_AZURE_59:GitHub-hosted runners have no fixed addresses; access is Entra-only (no shared keys, no SAS) and scoped per environment container.
  #checkov:skip=CKV2_AZURE_33:As above: no private endpoint, because runners reach state over the internet with Entra tokens.
  name                            = "stfptfstate${random_string.suffix.result}"
  resource_group_name             = azurerm_resource_group.tfstate.name
  location                        = var.location
  account_tier                    = "Standard"
  account_replication_type        = "GZRS"
  account_kind                    = "StorageV2"
  min_tls_version                 = "TLS1_2"
  shared_access_key_enabled       = false
  local_user_enabled              = false
  default_to_oauth_authentication = true
  allow_nested_items_to_be_public = false
  tags                            = local.tags

  blob_properties {
    versioning_enabled = true

    delete_retention_policy {
      days = 30
    }

    container_delete_retention_policy {
      days = 30
    }
  }
}

resource "azurerm_storage_container" "tfstate" {
  for_each              = var.environments
  name                  = "tfstate-${each.key}"
  storage_account_id    = azurerm_storage_account.tfstate.id
  container_access_type = "private"
}

resource "azurerm_management_lock" "tfstate" {
  name       = "no-delete"
  scope      = azurerm_storage_account.tfstate.id
  lock_level = "CanNotDelete"
  notes      = "Terraform state for every FactoryPulse environment."
}

# --- Entra app registrations for sign-in -----------------------------------------------------------------------------
# The API exposes one delegated scope; the SPA requests it with MSAL (auth code + PKCE). Roles and scopes inside the
# product live in the database (doc 04), so the token carries identity only.

resource "random_uuid" "access_as_user" {}

resource "azuread_application" "api" {
  display_name     = "factorypulse-api"
  sign_in_audience = "AzureADMyOrg"

  api {
    requested_access_token_version = 2

    oauth2_permission_scope {
      id                         = random_uuid.access_as_user.result
      value                      = "access_as_user"
      type                       = "User"
      admin_consent_display_name = "Access FactoryPulse as the signed-in user"
      admin_consent_description  = "Lets the FactoryPulse web app call the API on behalf of the signed-in user."
      user_consent_display_name  = "Access FactoryPulse as you"
      user_consent_description   = "Lets the FactoryPulse web app call the API on your behalf."
      enabled                    = true
    }
  }
}

resource "azuread_application_identifier_uri" "api" {
  application_id = azuread_application.api.id
  identifier_uri = "api://${azuread_application.api.client_id}"
}

resource "azuread_service_principal" "api" {
  client_id                    = azuread_application.api.client_id
  app_role_assignment_required = false
}

resource "azuread_application" "web" {
  display_name     = "factorypulse-web"
  sign_in_audience = "AzureADMyOrg"

  single_page_application {
    redirect_uris = var.web_redirect_uris
  }

  required_resource_access {
    resource_app_id = azuread_application.api.client_id

    resource_access {
      id   = random_uuid.access_as_user.result
      type = "Scope"
    }
  }
}

resource "azuread_service_principal" "web" {
  client_id = azuread_application.web.client_id
}

# Users are not prompted to consent to the API scope from the first-party SPA.
resource "azuread_application_pre_authorized" "web" {
  application_id       = azuread_application.api.id
  authorized_client_id = azuread_application.web.client_id
  permission_ids       = [random_uuid.access_as_user.result]
}
