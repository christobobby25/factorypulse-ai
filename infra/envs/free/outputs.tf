output "web_url" {
  description = "Public URL of the web app."
  value       = "https://${module.containerapps.app_fqdns["web"]}"
}

output "resource_group" {
  description = "Resource group holding every tier-B resource (delete it to remove everything)."
  value       = azurerm_resource_group.this.name
}

output "iothub_hostname" {
  description = "IoT Hub host name the simulator sends to."
  value       = module.iothub.hostname
}

output "identities" {
  description = "Workload identity client ids (grant the stream identity ingest rights on the free ADX database)."
  value       = { for k, v in module.identity.identities : k => v.client_id }
}
