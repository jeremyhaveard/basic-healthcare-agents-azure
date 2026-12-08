# Agent lockdown resources:
#   - EHR data in Blob Storage, readable ONLY by the EHR MCP server's identity (Azure RBAC, no keys)
#   - Azure AI Content Safety (free F0 tier) for Prompt Shields

# ------------------------------------------------------------------ EHR data
resource "azurerm_storage_account" "data" {
  name                            = "st${local.flat_name}"
  location                        = azurerm_resource_group.main.location
  resource_group_name             = azurerm_resource_group.main.name
  account_tier                    = "Standard"
  account_replication_type        = "LRS" # cents per month for a 35 MB file
  min_tls_version                 = "TLS1_2"
  shared_access_key_enabled       = false # Entra ID only: no account keys, no SAS tokens
  allow_nested_items_to_be_public = false
  https_traffic_only_enabled      = true
  tags                            = var.tags
}

resource "azurerm_storage_container" "ehr" {
  name                  = "ehr"
  storage_account_id    = azurerm_storage_account.data.id
  container_access_type = "private"
}

# The deployer uploads the database (Terraform uses Entra auth: storage_use_azuread = true).
resource "azurerm_role_assignment" "data_deployer" {
  scope                = azurerm_storage_account.data.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = data.azurerm_client_config.current.object_id
}

resource "time_sleep" "data_rbac" {
  create_duration = "60s"
  depends_on      = [azurerm_role_assignment.data_deployer]
}

resource "azurerm_storage_blob" "synthea" {
  name                   = "synthea.db"
  storage_account_name   = azurerm_storage_account.data.name
  storage_container_name = azurerm_storage_container.ehr.name
  type                   = "Block"
  source                 = "${path.module}/../runtime/data/synthea.db" # built by runtime/scripts/load_synthea.py
  content_md5            = filemd5("${path.module}/../runtime/data/synthea.db")
  depends_on             = [time_sleep.data_rbac]
}

# The one identity in the system that can read patient data.
resource "azurerm_role_assignment" "ehr_data_reader" {
  scope                = azurerm_storage_container.ehr.id
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = azurerm_user_assigned_identity.svc["mcp_ehr"].principal_id
  principal_type       = "ServicePrincipal"
}

# ------------------------------------------------------------ Prompt Shields
resource "azurerm_cognitive_account" "content_safety" {
  name                  = "cs-${local.name}"
  location              = var.location
  resource_group_name   = azurerm_resource_group.main.name
  kind                  = "ContentSafety"
  sku_name              = "F0" # free tier: 5,000 text records / month
  custom_subdomain_name = "cs-${local.name}"
  local_auth_enabled    = false # managed identity only
  tags                  = var.tags
}

resource "azurerm_role_assignment" "content_safety" {
  for_each             = toset(["orchestrator", "trials", "pophealth"]) # the services that read untrusted text
  scope                = azurerm_cognitive_account.content_safety.id
  role_definition_name = "Cognitive Services User"
  principal_id         = azurerm_user_assigned_identity.svc[each.key].principal_id
  principal_type       = "ServicePrincipal"
}
