output "id" {
  description = "Registry id."
  value       = azurerm_container_registry.this.id
}

output "login_server" {
  description = "Registry login server, e.g. crfpdev.azurecr.io."
  value       = azurerm_container_registry.this.login_server
}
