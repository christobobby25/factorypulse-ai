output "namespace_id" {
  description = "Namespace id."
  value       = azurerm_eventhub_namespace.this.id
}

output "fully_qualified_namespace" {
  description = "Host name clients connect to with Entra credentials."
  value       = "${azurerm_eventhub_namespace.this.name}.servicebus.windows.net"
}

output "eventhub_id" {
  description = "`telemetry` hub id."
  value       = azurerm_eventhub.telemetry.id
}

output "eventhub_name" {
  description = "Hub name."
  value       = azurerm_eventhub.telemetry.name
}
