output "id" {
  description = "IoT Hub id."
  value       = azurerm_iothub.this.id
}

output "hostname" {
  description = "IoT Hub host name devices connect to."
  value       = azurerm_iothub.this.hostname
}

output "builtin_eventhub_endpoint" {
  description = "Event Hubs-compatible endpoint and path of the built-in `events` endpoint."
  value = {
    endpoint = azurerm_iothub.this.event_hub_events_endpoint
    path     = azurerm_iothub.this.event_hub_events_path
  }
}
