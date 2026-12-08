# Durable state for the LangGraph orchestrator and agents.
#
#   - Azure Cosmos DB for NoSQL, serverless: pay per request (about $0 when idle), no minimum throughput.
#     One container per service. Each service's managed identity gets data-plane access to its OWN
#     container only, so the trials agent can't read the EHR agent's checkpoints (which hold patient data).
#     Account keys are disabled; Terraform owns the database and containers (services have no
#     control-plane rights). Items expire after var.state_ttl_days.
#   - A blob container for uploaded protocol PDFs, read/write for the orchestrator only.

locals {
  stateful_services = toset(["orchestrator", "ehr", "trials", "pophealth"])
  state_database    = "agent-state"
  state_env = {
    for k in local.stateful_services : k => {
      COSMOS_ENDPOINT  = azurerm_cosmosdb_account.state.endpoint
      COSMOS_DATABASE  = local.state_database
      COSMOS_CONTAINER = "state-${k}"
    }
  }
}

resource "azurerm_cosmosdb_account" "state" {
  name                          = "cosmos-${local.name}"
  location                      = azurerm_resource_group.main.location
  resource_group_name           = azurerm_resource_group.main.name
  offer_type                    = "Standard"
  kind                          = "GlobalDocumentDB"
  local_authentication_disabled = true # Entra ID only: no account keys
  minimal_tls_version           = "Tls12"
  tags                          = var.tags

  capabilities {
    name = "EnableServerless"
  }

  consistency_policy {
    consistency_level = "Session"
  }

  geo_location {
    location          = azurerm_resource_group.main.location
    failover_priority = 0
  }

  # Serverless accounts only support periodic backup.
  backup {
    type                = "Periodic"
    interval_in_minutes = 1440
    retention_in_hours  = 48
    storage_redundancy  = "Local"
  }
}

resource "azurerm_cosmosdb_sql_database" "state" {
  name                = local.state_database
  resource_group_name = azurerm_resource_group.main.name
  account_name        = azurerm_cosmosdb_account.state.name
}

resource "azurerm_cosmosdb_sql_container" "state" {
  for_each            = local.stateful_services
  name                = "state-${each.key}"
  resource_group_name = azurerm_resource_group.main.name
  account_name        = azurerm_cosmosdb_account.state.name
  database_name       = azurerm_cosmosdb_sql_database.state.name
  partition_key_paths = ["/pk"] # a conversation thread, or the owner of A2A tasks
  default_ttl         = var.state_ttl_days * 86400
}

# Built-in "Cosmos DB Built-in Data Contributor" (data plane only), scoped to one container.
resource "azurerm_cosmosdb_sql_role_assignment" "state" {
  for_each            = local.stateful_services
  resource_group_name = azurerm_resource_group.main.name
  account_name        = azurerm_cosmosdb_account.state.name
  role_definition_id  = "${azurerm_cosmosdb_account.state.id}/sqlRoleDefinitions/00000000-0000-0000-0000-000000000002"
  principal_id        = azurerm_user_assigned_identity.svc[each.key].principal_id
  scope               = "${azurerm_cosmosdb_account.state.id}/dbs/${local.state_database}/colls/${azurerm_cosmosdb_sql_container.state[each.key].name}"
}

# ---------------------------------------------------------- protocol uploads
resource "azurerm_storage_container" "protocols" {
  name                  = "protocols"
  storage_account_id    = azurerm_storage_account.data.id
  container_access_type = "private"
}

resource "azurerm_role_assignment" "protocols_orchestrator" {
  scope                = azurerm_storage_container.protocols.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_user_assigned_identity.svc["orchestrator"].principal_id
  principal_type       = "ServicePrincipal"
}

# Uploaded documents are deleted after the same retention as conversation state.
resource "azurerm_storage_management_policy" "data" {
  storage_account_id = azurerm_storage_account.data.id

  rule {
    name    = "expire-protocol-uploads"
    enabled = true
    filters {
      blob_types   = ["blockBlob"]
      prefix_match = ["protocols/"]
    }
    actions {
      base_blob {
        delete_after_days_since_modification_greater_than = var.state_ttl_days
      }
    }
  }
}
