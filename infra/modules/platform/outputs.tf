output "resource_group_name" {
  description = "Environment resource group."
  value       = azurerm_resource_group.this.name
}

output "web_url" {
  description = "Public URL of the web app."
  value       = "https://${module.containerapps.app_fqdns["web"]}"
}

output "registry_login_server" {
  description = "ACR the deploy workflow pushes to (null when images come from another registry)."
  value       = var.image_repository == null ? module.registry[0].login_server : null
}

output "container_app_names" {
  description = "App resource names for `az containerapp update`."
  value       = module.containerapps.app_names
}

output "job_names" {
  description = "Job resource names for `az containerapp job start` (migrate before each rollout)."
  value       = module.containerapps.job_names
}

output "workload_identities" {
  description = "Workload identity names and client ids (database principals, debugging)."
  value       = { for k, v in local.ids : k => { name = v.name, client_id = v.client_id } }
}
