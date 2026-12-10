# dev: public endpoints with Entra-only auth, smallest SKUs, ADX auto-stop (doc 07 §1–3). Reference only: not applied
# under the zero-cost plan (ADR-0007). Re-check SKUs, quotas and prices before any apply.
environment        = "dev"
location           = "swedencentral"
location_short     = "swc"
private_networking = false

entra = {
  tenant_id     = "00000000-0000-0000-0000-000000000000" # from infra/bootstrap
  api_audience  = "api://factorypulse-api"
  spa_client_id = "00000000-0000-0000-0000-000000000000"
}

sizes = {
  postgres_sku          = "B_Standard_B2s"
  postgres_storage_mb   = 32768
  postgres_storage_tier = "P4"
  postgres_ha           = false
  eventhubs_tu          = 2
  eventhubs_max_tu      = 10
  eventhubs_partitions  = 32
  iothub_sku            = "S1"
  adx_sku               = "Dev(No SLA)_Standard_E2a_v4"
  adx_capacity          = 1
  servicebus_sku        = "Standard"
  registry_sku          = "Basic"
  storage_replication   = "LRS"
  search_sku            = "basic"
  log_retention_days    = 30
  log_daily_quota_gb    = 1
  min_replicas          = 0
}

budget_amount          = 500
budget_start_date      = "2027-01-01T00:00:00Z"
secret_expiration_date = "2027-12-31T00:00:00Z"
