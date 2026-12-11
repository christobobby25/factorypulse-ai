# AI services (doc 06 §8, doc 07 §2): Azure OpenAI model deployments, AI Search for retrieval, and Content Safety
# (Prompt Shields). All keyless: key auth is disabled and the agent worker calls them with its managed identity.
terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = ">= 4.81, < 5.0" }
  }
}

resource "azurerm_cognitive_account" "openai" {
  name                               = "oai-${var.name_prefix}"
  location                           = var.location
  resource_group_name                = var.resource_group_name
  kind                               = "OpenAI"
  sku_name                           = "S0"
  custom_subdomain_name              = "oai-${var.name_prefix}"
  local_auth_enabled                 = false
  public_network_access_enabled      = var.private_endpoint_subnet_id == null
  outbound_network_access_restricted = true
  # Only the knowledge index may be reached outbound (On Your Data); nothing else leaves the account.
  fqdns = ["srch-${var.name_prefix}.search.windows.net"]
  tags  = var.tags

  identity {
    type = "SystemAssigned"
  }

  network_acls {
    default_action = var.private_endpoint_subnet_id == null ? "Allow" : "Deny"
  }
}

resource "azurerm_cognitive_deployment" "this" {
  for_each               = var.model_deployments
  name                   = each.key
  cognitive_account_id   = azurerm_cognitive_account.openai.id
  version_upgrade_option = "NoAutoUpgrade" # model versions change only through Terraform, with an eval run

  model {
    format  = "OpenAI"
    name    = each.value.model
    version = each.value.version
  }

  sku {
    name     = each.value.sku
    capacity = each.value.capacity_k_tpm
  }
}

resource "azurerm_cognitive_account" "content_safety" {
  name                               = "cs-${var.name_prefix}"
  location                           = var.location
  resource_group_name                = var.resource_group_name
  kind                               = "ContentSafety"
  sku_name                           = "S0"
  custom_subdomain_name              = "cs-${var.name_prefix}"
  local_auth_enabled                 = false
  public_network_access_enabled      = var.private_endpoint_subnet_id == null
  outbound_network_access_restricted = true
  tags                               = var.tags

  identity {
    type = "SystemAssigned"
  }

  network_acls {
    default_action = var.private_endpoint_subnet_id == null ? "Allow" : "Deny"
  }
}

resource "azurerm_search_service" "this" {
  #checkov:skip=CKV_AZURE_208:Replica count is per environment (var.search_replicas: 3 in prod for the index-update SLA).
  #checkov:skip=CKV_AZURE_209:Replica count is per environment (var.search_replicas: 3 in prod for the query SLA).
  name                          = "srch-${var.name_prefix}"
  location                      = var.location
  resource_group_name           = var.resource_group_name
  sku                           = var.search_sku
  replica_count                 = var.search_replicas
  partition_count               = 1
  semantic_search_sku           = var.search_sku == "free" ? null : "standard"
  local_authentication_enabled  = false
  public_network_access_enabled = var.private_endpoint_subnet_id == null
  tags                          = var.tags

  identity {
    type = "SystemAssigned"
  }
}

# Search calls Azure OpenAI for integrated vectorization with its own identity.
resource "azurerm_role_assignment" "search_to_openai" {
  scope                = azurerm_cognitive_account.openai.id
  role_definition_name = "Cognitive Services OpenAI User"
  principal_id         = azurerm_search_service.this.identity[0].principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "openai_users" {
  for_each             = var.model_user_principal_ids
  scope                = azurerm_cognitive_account.openai.id
  role_definition_name = "Cognitive Services OpenAI User"
  principal_id         = each.value
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "content_safety_users" {
  for_each             = merge(var.model_user_principal_ids, var.content_safety_user_principal_ids)
  scope                = azurerm_cognitive_account.content_safety.id
  role_definition_name = "Cognitive Services User"
  principal_id         = each.value
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "search_readers" {
  for_each             = var.model_user_principal_ids
  scope                = azurerm_search_service.this.id
  role_definition_name = "Search Index Data Reader"
  principal_id         = each.value
  principal_type       = "ServicePrincipal"
}

locals {
  private_endpoints = var.private_endpoint_subnet_id == null ? {} : {
    openai         = { id = azurerm_cognitive_account.openai.id, subresource = "account", zone = var.private_dns_zone_ids.openai }
    content-safety = { id = azurerm_cognitive_account.content_safety.id, subresource = "account", zone = var.private_dns_zone_ids.cognitive }
    search         = { id = azurerm_search_service.this.id, subresource = "searchService", zone = var.private_dns_zone_ids.search }
  }
}

resource "azurerm_private_endpoint" "this" {
  for_each            = local.private_endpoints
  name                = "pe-${var.name_prefix}-${each.key}"
  location            = var.location
  resource_group_name = var.resource_group_name
  subnet_id           = var.private_endpoint_subnet_id
  tags                = var.tags

  private_service_connection {
    name                           = "psc-${var.name_prefix}-${each.key}"
    private_connection_resource_id = each.value.id
    subresource_names              = [each.value.subresource]
    is_manual_connection           = false
  }

  private_dns_zone_group {
    name                 = "default"
    private_dns_zone_ids = [each.value.zone]
  }
}

resource "azurerm_monitor_diagnostic_setting" "openai" {
  name                       = "diag-to-law"
  target_resource_id         = azurerm_cognitive_account.openai.id
  log_analytics_workspace_id = var.log_analytics_workspace_id

  enabled_log {
    category_group = "audit"
  }

  enabled_metric {
    category = "AllMetrics"
  }
}
