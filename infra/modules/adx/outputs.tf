output "cluster_uri" {
  description = "Query endpoint."
  value       = azurerm_kusto_cluster.this.uri
}

output "database" {
  description = "Database name."
  value       = azurerm_kusto_database.this.name
}
