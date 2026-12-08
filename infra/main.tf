data "azurerm_client_config" "current" {}

resource "random_string" "suffix" {
  length  = 5
  upper   = false
  special = false
}

locals {
  name      = "${var.prefix}-${random_string.suffix.result}"
  flat_name = "${var.prefix}${random_string.suffix.result}" # for resources that disallow dashes
  ui_app    = "ca-${var.prefix}-ui"
  rt_app    = "ca-${var.prefix}-runtime"
}

resource "azurerm_resource_group" "main" {
  name     = "rg-${local.name}"
  location = var.location
  tags     = var.tags
}

# ------------------------------------------------------------------ monitoring
resource "azurerm_log_analytics_workspace" "main" {
  name                = "log-${local.name}"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  sku                 = "PerGB2018"
  retention_in_days   = 30
  daily_quota_gb      = 0.1 # hard cap on ingestion cost (~$0.25/day max)
  tags                = var.tags
}

resource "azurerm_application_insights" "main" {
  name                = "appi-${local.name}"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  workspace_id        = azurerm_log_analytics_workspace.main.id
  application_type    = "web"
  tags                = var.tags
}

# -------------------------------------------------------------------- identity
# Least privilege: every service has its own user-assigned identity with only the roles it needs.
#   ui           AcrPull
#   orchestrator AcrPull, OpenAI User, Content Safety (Cognitive Services User); OBO client for the agents
#   ehr          AcrPull, OpenAI User; OBO client for the EHR MCP server. NO data access.
#   trials       AcrPull, OpenAI User, Content Safety
#   pophealth    AcrPull, OpenAI User, Content Safety, read the census-api-key secret (that secret only)
#   mcp_ehr      AcrPull, Storage Blob Data Reader on the EHR data container. NO OpenAI.
locals {
  services = toset(["orchestrator", "ehr", "trials", "pophealth", "mcp_ehr"])
}

resource "azurerm_user_assigned_identity" "svc" {
  for_each            = local.services
  name                = "id-${local.name}-${replace(each.key, "_", "-")}"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  tags                = var.tags
}

# The UI's identity (pulls its image, nothing else).
resource "azurerm_user_assigned_identity" "apps" {
  name                = "id-${local.name}"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  tags                = var.tags
}

# -------------------------------------------------------------------- registry
resource "azurerm_container_registry" "main" {
  name                = "cr${local.flat_name}"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  sku                 = "Basic"
  admin_enabled       = false
  tags                = var.tags
}

resource "azurerm_role_assignment" "acr_pull" {
  scope                = azurerm_container_registry.main.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.apps.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "acr_pull_svc" {
  for_each             = local.services
  scope                = azurerm_container_registry.main.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.svc[each.key].principal_id
  principal_type       = "ServicePrincipal"
}

# ------------------------------------------------------------------- key vault
resource "azurerm_key_vault" "main" {
  name                       = "kv-${local.name}"
  location                   = azurerm_resource_group.main.location
  resource_group_name        = azurerm_resource_group.main.name
  tenant_id                  = data.azurerm_client_config.current.tenant_id
  sku_name                   = "standard"
  rbac_authorization_enabled = true
  soft_delete_retention_days = 7
  purge_protection_enabled   = false # demo: allow clean teardown
  tags                       = var.tags
}

resource "azurerm_role_assignment" "kv_deployer" {
  scope                = azurerm_key_vault.main.id
  role_definition_name = "Key Vault Secrets Officer"
  principal_id         = data.azurerm_client_config.current.object_id
}


resource "azurerm_key_vault_secret" "census" {
  count        = var.census_api_key == "" ? 0 : 1
  name         = "census-api-key"
  value        = var.census_api_key
  key_vault_id = azurerm_key_vault.main.id
  depends_on   = [azurerm_role_assignment.kv_deployer]
}

# Only the population-health agent can read the Census key, and only that one secret.
resource "azurerm_role_assignment" "kv_census_pophealth" {
  count                = var.census_api_key == "" ? 0 : 1
  scope                = azurerm_key_vault_secret.census[0].resource_versionless_id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.svc["pophealth"].principal_id
  principal_type       = "ServicePrincipal"
}

# ---------------------------------------------------------------- azure openai
resource "azurerm_cognitive_account" "openai" {
  name                  = "oai-${local.name}"
  location              = var.openai_location
  resource_group_name   = azurerm_resource_group.main.name
  kind                  = "OpenAI"
  sku_name              = "S0"
  custom_subdomain_name = "oai-${local.name}"
  local_auth_enabled    = false # Entra ID (managed identity) only, no keys
  tags                  = var.tags
}

resource "azurerm_cognitive_deployment" "chat" {
  name                 = var.openai_model
  cognitive_account_id = azurerm_cognitive_account.openai.id
  model {
    format  = "OpenAI"
    name    = var.openai_model
    version = var.openai_model_version
  }
  sku {
    name     = "GlobalStandard" # pay-per-token
    capacity = var.openai_capacity_k_tpm
  }
}

resource "azurerm_role_assignment" "openai" {
  for_each             = toset(["orchestrator", "ehr", "trials", "pophealth"]) # not the MCP server, not the UI
  scope                = azurerm_cognitive_account.openai.id
  role_definition_name = "Cognitive Services OpenAI User"
  principal_id         = azurerm_user_assigned_identity.svc[each.key].principal_id
  principal_type       = "ServicePrincipal"
}

# Role assignments take a minute to propagate; avoid first-deploy image pull failures.
resource "time_sleep" "rbac" {
  create_duration = "60s"
  depends_on = [
    azurerm_role_assignment.acr_pull,
    azurerm_role_assignment.acr_pull_svc,
    azurerm_role_assignment.kv_census_pophealth,
    azurerm_role_assignment.openai,
    azurerm_role_assignment.content_safety,
    azurerm_role_assignment.ehr_data_reader,
    azurerm_cosmosdb_sql_role_assignment.state,
    azurerm_role_assignment.protocols_orchestrator,
  ]
}
