output "web_url" {
  description = "Public URL of the web app."
  value       = module.platform.web_url
}

output "resource_group_name" {
  description = "Environment resource group."
  value       = module.platform.resource_group_name
}

output "registry_login_server" {
  description = "ACR login server for image pushes."
  value       = module.platform.registry_login_server
}

output "container_app_names" {
  description = "Container App names."
  value       = module.platform.container_app_names
}

output "job_names" {
  description = "Container Apps Job names."
  value       = module.platform.job_names
}
