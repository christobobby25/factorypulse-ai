# Container registry. Basic in dev; Premium in prod for private endpoints. Pulls use managed identities (AcrPull);
# the admin user stays disabled.
terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = ">= 4.81, < 5.0" }
  }
}

resource "azurerm_container_registry" "this" {
  #checkov:skip=CKV_AZURE_164:Docker Content Trust is being retired by Azure; images carry signed SLSA provenance and SBOM attestations from build.yml instead.
  name                          = var.name
  location                      = var.location
  resource_group_name           = var.resource_group_name
  sku                           = var.sku
  admin_enabled                 = false
  public_network_access_enabled = var.sku != "Premium" || var.private_endpoint_subnet_id == null
  anonymous_pull_enabled        = false
  data_endpoint_enabled         = var.sku == "Premium"
  tags                          = var.tags

  retention_policy_in_days = var.sku == "Premium" ? 30 : null
  trust_policy_enabled     = var.sku == "Premium"
}

resource "azurerm_role_assignment" "pull" {
  for_each             = var.pull_principal_ids
  scope                = azurerm_container_registry.this.id
  role_definition_name = "AcrPull"
  principal_id         = each.value
  principal_type       = "ServicePrincipal"
}

resource "azurerm_private_endpoint" "this" {
  count               = var.sku == "Premium" && var.private_endpoint_subnet_id != null ? 1 : 0
  name                = "pe-${var.name}"
  location            = var.location
  resource_group_name = var.resource_group_name
  subnet_id           = var.private_endpoint_subnet_id
  tags                = var.tags

  private_service_connection {
    name                           = "psc-${var.name}"
    private_connection_resource_id = azurerm_container_registry.this.id
    subresource_names              = ["registry"]
    is_manual_connection           = false
  }

  private_dns_zone_group {
    name                 = "default"
    private_dns_zone_ids = [var.private_dns_zone_id]
  }
}
