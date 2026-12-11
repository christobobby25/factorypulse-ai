module "platform" {
  source = "../../modules/platform"

  environment            = var.environment
  location               = var.location
  location_short         = var.location_short
  image_tag              = var.image_tag
  image_repository       = var.image_repository
  private_networking     = var.private_networking
  entra                  = var.entra
  sizes                  = var.sizes
  workload_profiles      = var.workload_profiles
  alert_emails           = var.alert_emails
  budget_amount          = var.budget_amount
  budget_start_date      = var.budget_start_date
  secret_expiration_date = var.secret_expiration_date
  mcp_resource_url       = var.mcp_resource_url
}
