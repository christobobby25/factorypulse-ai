output "identities" {
  description = "Per workload: resource id, name, principal (object) id and client id."
  value = {
    for k, v in azurerm_user_assigned_identity.this : k => {
      id           = v.id
      name         = v.name
      principal_id = v.principal_id
      client_id    = v.client_id
    }
  }
}
