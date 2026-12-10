# staging: created for the M10 benchmark run and destroyed afterwards (doc 07 §1). Prod-shaped, larger ingest.
environment        = "staging"
location           = "swedencentral"
location_short     = "swc"
private_networking = true

entra = {
  tenant_id     = "00000000-0000-0000-0000-000000000000"
  api_audience  = "api://factorypulse-api"
  spa_client_id = "00000000-0000-0000-0000-000000000000"
}

sizes = {
  postgres_sku          = "GP_Standard_D2ds_v5"
  postgres_storage_mb   = 131072
  postgres_storage_tier = "P10"
  postgres_ha           = false
  eventhubs_tu          = 10
  eventhubs_max_tu      = 20
  eventhubs_partitions  = 32
  iothub_sku            = "S1"
  adx_sku               = "Standard_E2ads_v5"
  adx_capacity          = 2
  servicebus_sku        = "Premium"
  registry_sku          = "Premium"
  storage_replication   = "ZRS"
  search_sku            = "basic"
  log_retention_days    = 30
  log_daily_quota_gb    = 5
  min_replicas          = 1
}

workload_profiles = {
  "Consumption" = { type = "Consumption", min = 0, max = 0 }
  "d4"          = { type = "D4", min = 1, max = 6 }
}

budget_amount          = 300
budget_start_date      = "2027-01-01T00:00:00Z"
secret_expiration_date = "2027-12-31T00:00:00Z"
