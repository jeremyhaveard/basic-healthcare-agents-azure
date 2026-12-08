output "ui_url" {
  value = "https://${azurerm_container_app.ui.ingress[0].fqdn}"
}

output "resource_group" {
  value = azurerm_resource_group.main.name
}

output "acr_name" {
  value = azurerm_container_registry.main.name
}

output "acr_login_server" {
  value = azurerm_container_registry.main.login_server
}

output "openai_endpoint" {
  value = azurerm_cognitive_account.openai.endpoint
}

output "entra_app_client_id" {
  value = azuread_application.ui.client_id
}

output "service_apps" {
  value = merge({ orchestrator = azurerm_container_app.runtime.name }, { for k, a in azurerm_container_app.svc : k => a.name })
}

output "ehr_data_blob" {
  value = azurerm_storage_blob.synthea.url
}

output "state_store" {
  description = "Cosmos DB account and containers holding LangGraph checkpoints and A2A tasks."
  value = {
    account    = azurerm_cosmosdb_account.state.name
    database   = local.state_database
    containers = [for c in azurerm_cosmosdb_sql_container.state : c.name]
  }
}
