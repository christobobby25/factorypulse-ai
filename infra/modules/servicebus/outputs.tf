output "namespace_id" {
  description = "Namespace id."
  value       = azurerm_servicebus_namespace.this.id
}

output "fully_qualified_namespace" {
  description = "Host name clients connect to with Entra credentials."
  value       = "${azurerm_servicebus_namespace.this.name}.servicebus.windows.net"
}
