output "id" {
  description = "Key Vault id."
  value       = azurerm_key_vault.this.id
}

output "uri" {
  description = "Vault URI."
  value       = azurerm_key_vault.this.vault_uri
}

output "secret_ids" {
  description = "Versionless secret ids by name, for Container Apps Key Vault references."
  value       = { for k, s in azurerm_key_vault_secret.this : k => s.versionless_id }
}
