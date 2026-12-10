output "id" {
  description = "Storage account id."
  value       = azurerm_storage_account.this.id
}

output "name" {
  description = "Storage account name."
  value       = azurerm_storage_account.this.name
}

output "blob_endpoint" {
  description = "Primary blob endpoint (checkpoint store URL)."
  value       = azurerm_storage_account.this.primary_blob_endpoint
}

output "container_ids" {
  description = "Container resource ids by name."
  value       = { for k, c in azurerm_storage_container.this : k => c.id }
}
