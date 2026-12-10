output "environment_id" {
  description = "Container Apps environment id."
  value       = azurerm_container_app_environment.this.id
}

output "default_domain" {
  description = "Environment default domain."
  value       = azurerm_container_app_environment.this.default_domain
}

output "app_fqdns" {
  description = "Ingress host name per app with ingress."
  value       = { for k, a in azurerm_container_app.this : k => try(a.ingress[0].fqdn, null) }
}

output "app_names" {
  description = "Container App resource names (az containerapp update --name …)."
  value       = { for k, a in azurerm_container_app.this : k => a.name }
}

output "job_names" {
  description = "Job resource names (az containerapp job start --name …)."
  value       = { for k, j in azurerm_container_app_job.this : k => j.name }
}
