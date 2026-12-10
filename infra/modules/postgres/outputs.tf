output "id" {
  description = "Server id."
  value       = azurerm_postgresql_flexible_server.this.id
}

output "fqdn" {
  description = "Server host name."
  value       = azurerm_postgresql_flexible_server.this.fqdn
}

output "database" {
  description = "Application database name."
  value       = azurerm_postgresql_flexible_server_database.app.name
}
