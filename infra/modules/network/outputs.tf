output "vnet_id" {
  description = "VNet id."
  value       = azurerm_virtual_network.this.id
}

output "subnet_ids" {
  description = "Subnet ids: aca (Container Apps), pe (private endpoints), pg (PostgreSQL)."
  value = {
    aca = azurerm_subnet.aca.id
    pe  = azurerm_subnet.pe.id
    pg  = azurerm_subnet.pg.id
  }
}

output "private_dns_zone_ids" {
  description = "Private DNS zone ids by service key."
  value       = { for k, z in azurerm_private_dns_zone.this : k => z.id }
}
