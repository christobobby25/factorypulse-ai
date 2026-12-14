output "log_analytics_workspace_id" {
  description = "Log Analytics workspace id (diagnostic settings, Container Apps environment)."
  value       = azurerm_log_analytics_workspace.this.id
}

output "app_insights_id" {
  description = "Application Insights resource id."
  value       = azurerm_application_insights.this.id
}

output "app_insights_connection_string" {
  description = "Application Insights connection string (not a credential: ingestion requires Entra tokens)."
  value       = azurerm_application_insights.this.connection_string
  sensitive   = true
}

output "action_group_id" {
  description = "Ops action group for metric alerts defined elsewhere."
  value       = azurerm_monitor_action_group.ops.id
}

output "workbook_ids" {
  description = "Workbook resource ids, by view."
  value       = { for k, w in azurerm_application_insights_workbook.this : k => w.id }
}
