# Container Apps: consumption-only environment, scale-to-zero by default.

locals {
  min_replicas  = var.demo_mode ? 1 : 0
  runtime_image = "${azurerm_container_registry.main.login_server}/healthcare-runtime:${var.image_tag}"
  ui_image      = "${azurerm_container_registry.main.login_server}/healthcare-ui:${var.image_tag}"
}

resource "azurerm_container_app_environment" "main" {
  name                       = "cae-${local.name}"
  location                   = azurerm_resource_group.main.location
  resource_group_name        = azurerm_resource_group.main.name
  log_analytics_workspace_id = azurerm_log_analytics_workspace.main.id
  tags                       = var.tags

  # Azure always adds this serverless profile; it is pay-per-use (no dedicated nodes, no fixed cost).
  workload_profile {
    name                  = "Consumption"
    workload_profile_type = "Consumption"
  }
}

# ------------------------------------------------------------- services
# One runtime image, one container app per service (SERVICE_ROLE). Each has its own managed identity,
# its own Entra audience and internal-only ingress, so an agent process contains only its own code
# path and can only reach what its identity is granted.
locals {
  agent_app = {
    ehr       = "ca-${var.prefix}-agent-ehr"
    trials    = "ca-${var.prefix}-agent-trials"
    pophealth = "ca-${var.prefix}-agent-pophealth"
    mcp_ehr   = "ca-${var.prefix}-mcp-ehr"
  }
  openai_env = {
    AZURE_OPENAI_ENDPOINT   = azurerm_cognitive_account.openai.endpoint
    AZURE_OPENAI_DEPLOYMENT = azurerm_cognitive_deployment.chat.name
    LLM_PROVIDER            = "azure_openai"
  }
  common_env = {
    REQUIRE_AUTH                          = "true" # every call needs a valid Entra token for this service
    ENTRA_TENANT_ID                       = data.azurerm_client_config.current.tenant_id
    APPLICATIONINSIGHTS_CONNECTION_STRING = azurerm_application_insights.main.connection_string
  }
  shields_env = {
    CONTENT_SAFETY_ENDPOINT = azurerm_cognitive_account.content_safety.endpoint
  }
  # Per-service settings for the four internal services (the orchestrator is defined separately).
  svc = {
    ehr = merge(local.openai_env, {
      SERVICE_ROLE      = "agent:ehr"
      ENTRA_CLIENT_ID   = azuread_application.api["ehr"].client_id
      A2A_BASE_URL      = "http://${local.agent_app.ehr}"
      MCP_EHR_URL       = "http://${local.agent_app.mcp_ehr}/mcp/ehr/"
      DOWNSTREAM_SCOPES = jsonencode({ mcp_ehr = "api://${azuread_application.api["mcp_ehr"].client_id}/ehr.read" })
    })
    trials = merge(local.openai_env, local.shields_env, {
      SERVICE_ROLE    = "agent:trials"
      ENTRA_CLIENT_ID = azuread_application.api["trials"].client_id
      A2A_BASE_URL    = "http://${local.agent_app.trials}"
    })
    pophealth = merge(local.openai_env, local.shields_env, {
      SERVICE_ROLE    = "agent:pophealth"
      ENTRA_CLIENT_ID = azuread_application.api["pophealth"].client_id
      A2A_BASE_URL    = "http://${local.agent_app.pophealth}"
    })
    mcp_ehr = {
      SERVICE_ROLE        = "mcp:ehr"
      LLM_PROVIDER        = "mock" # no model access at all
      ENTRA_CLIENT_ID     = azuread_application.api["mcp_ehr"].client_id
      REQUIRED_SCOPE      = "ehr.read"
      SYNTHEA_DB_BLOB_URL = "${azurerm_storage_account.data.primary_blob_endpoint}${azurerm_storage_container.ehr.name}/${azurerm_storage_blob.synthea.name}"
    }
  }
  orchestrator_env = merge(local.openai_env, local.shields_env, {
    SERVICE_ROLE    = "orchestrator"
    ENTRA_CLIENT_ID = azuread_application.ui.client_id # the SPA's API audience
    A2A_BASE_URL    = "http://localhost:8000"
    AGENT_URLS = jsonencode({
      for k in ["ehr", "trials", "pophealth"] : k => "http://${local.agent_app[k]}"
    })
    DOWNSTREAM_SCOPES = jsonencode({
      for k in ["ehr", "trials", "pophealth"] : k => "api://${azuread_application.api[k].client_id}/agents.access"
    })
  })
}

# Orchestrator + the API the UI calls. Internal ingress only: reachable from the UI app, never the internet.
resource "azurerm_container_app" "runtime" {
  name                         = local.rt_app
  container_app_environment_id = azurerm_container_app_environment.main.id
  resource_group_name          = azurerm_resource_group.main.name
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.svc["orchestrator"].id]
  }

  registry {
    server   = azurerm_container_registry.main.login_server
    identity = azurerm_user_assigned_identity.svc["orchestrator"].id
  }

  ingress {
    external_enabled = false
    target_port      = 8000
    transport        = "http"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    min_replicas = local.min_replicas
    # Uploaded protocols live in memory, so keep a single replica.
    max_replicas = 1

    container {
      name   = "runtime"
      image  = local.runtime_image
      cpu    = 0.5
      memory = "1Gi"

      dynamic "env" {
        for_each = merge(local.common_env, local.orchestrator_env, local.state_env["orchestrator"], {
          AZURE_CLIENT_ID             = azurerm_user_assigned_identity.svc["orchestrator"].client_id
          PROTOCOL_BLOB_CONTAINER_URL = "${azurerm_storage_account.data.primary_blob_endpoint}${azurerm_storage_container.protocols.name}"
        })
        content {
          name  = env.key
          value = env.value
        }
      }

      liveness_probe {
        transport = "HTTP"
        port      = 8000
        path      = "/api/health"
      }
    }
  }

  depends_on = [time_sleep.rbac]
}

# EHR agent, trials agent, population-health agent and the EHR MCP server.
resource "azurerm_container_app" "svc" {
  for_each                     = local.svc
  name                         = local.agent_app[each.key]
  container_app_environment_id = azurerm_container_app_environment.main.id
  resource_group_name          = azurerm_resource_group.main.name
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.svc[each.key].id]
  }

  registry {
    server   = azurerm_container_registry.main.login_server
    identity = azurerm_user_assigned_identity.svc[each.key].id
  }

  dynamic "secret" {
    for_each = each.key == "pophealth" ? azurerm_key_vault_secret.census : []
    content {
      name                = "census-api-key"
      key_vault_secret_id = secret.value.versionless_id
      identity            = azurerm_user_assigned_identity.svc["pophealth"].id
    }
  }

  ingress {
    external_enabled = false
    target_port      = 8000
    transport        = "http"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    min_replicas = local.min_replicas
    max_replicas = 1

    container {
      name   = replace(each.key, "_", "-")
      image  = local.runtime_image
      cpu    = 0.25
      memory = "0.5Gi"

      dynamic "env" {
        for_each = merge(local.common_env, each.value, lookup(local.state_env, each.key, {}), {
          AZURE_CLIENT_ID = azurerm_user_assigned_identity.svc[each.key].client_id
        })
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = each.key == "pophealth" ? azurerm_key_vault_secret.census : []
        content {
          name        = "CENSUS_API_KEY"
          secret_name = "census-api-key"
        }
      }

      liveness_probe {
        transport = "HTTP"
        port      = 8000
        path      = "/api/health"
      }
    }
  }

  depends_on = [time_sleep.rbac]
}

# ------------------------------------------------------------------------ UI
resource "azurerm_container_app" "ui" {
  name                         = local.ui_app
  container_app_environment_id = azurerm_container_app_environment.main.id
  resource_group_name          = azurerm_resource_group.main.name
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.apps.id]
  }

  registry {
    server   = azurerm_container_registry.main.login_server
    identity = azurerm_user_assigned_identity.apps.id
  }

  ingress {
    external_enabled = true
    target_port      = 8080
    transport        = "auto"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    min_replicas = local.min_replicas
    max_replicas = 2

    container {
      name   = "ui"
      image  = local.ui_image
      cpu    = 0.25
      memory = "0.5Gi"

      env {
        # Container Apps in one environment reach each other by app name.
        name  = "RUNTIME_URL"
        value = "http://${azurerm_container_app.runtime.name}"
      }
    }
  }

  depends_on = [time_sleep.rbac]
}
