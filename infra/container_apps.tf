# Container Apps: consumption-only environment, scale-to-zero by default.

locals {
  min_replicas   = var.demo_mode ? 1 : 0
  runtime_image  = "${azurerm_container_registry.main.login_server}/healthcare-runtime:${var.image_tag}"
  ui_image       = "${azurerm_container_registry.main.login_server}/healthcare-ui:${var.image_tag}"
  easy_auth_name = "microsoft-provider-authentication-secret"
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

# ------------------------------------------------------------- agent runtime
# Internal ingress only: reachable from the UI app inside the environment, never from the internet.
resource "azurerm_container_app" "runtime" {
  name                         = local.rt_app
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

  dynamic "secret" {
    for_each = azurerm_key_vault_secret.census
    content {
      name                = "census-api-key"
      key_vault_secret_id = secret.value.versionless_id
      identity            = azurerm_user_assigned_identity.apps.id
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
    # Task state and uploaded protocols live in memory, so keep a single replica.
    max_replicas = 1

    container {
      name   = "runtime"
      image  = local.runtime_image
      cpu    = 0.5
      memory = "1Gi"

      env {
        name  = "AZURE_OPENAI_ENDPOINT"
        value = azurerm_cognitive_account.openai.endpoint
      }
      env {
        name  = "AZURE_OPENAI_DEPLOYMENT"
        value = azurerm_cognitive_deployment.chat.name
      }
      env {
        name  = "AZURE_CLIENT_ID" # DefaultAzureCredential -> this user-assigned identity
        value = azurerm_user_assigned_identity.apps.client_id
      }
      env {
        name  = "LLM_PROVIDER"
        value = "azure_openai"
      }
      env {
        name  = "REQUIRE_AUTH"
        value = "true"
      }
      env {
        name  = "A2A_BASE_URL"
        value = "http://localhost:8000"
      }
      env {
        name  = "APPLICATIONINSIGHTS_CONNECTION_STRING"
        value = azurerm_application_insights.main.connection_string
      }
      dynamic "env" {
        for_each = azurerm_key_vault_secret.census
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

  secret {
    name                = local.easy_auth_name
    key_vault_secret_id = azurerm_key_vault_secret.easy_auth.versionless_id
    identity            = azurerm_user_assigned_identity.apps.id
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

# Built-in authentication (Easy Auth) with Entra ID: every request to the UI requires sign-in.
resource "azapi_resource" "ui_auth" {
  type      = "Microsoft.App/containerApps/authConfigs@2024-03-01"
  name      = "current"
  parent_id = azurerm_container_app.ui.id

  body = {
    properties = {
      platform = { enabled = true }
      globalValidation = {
        # The static UI loads anonymously so it can show its own "Log in" page; Entra ID is the only
        # provider. Every /api route still requires sign-in: the runtime (REQUIRE_AUTH=true) rejects
        # requests that don't carry the identity headers Easy Auth injects after login.
        unauthenticatedClientAction = "AllowAnonymous"
        redirectToProvider          = "azureactivedirectory"
      }
      identityProviders = {
        azureActiveDirectory = {
          enabled = true
          registration = {
            clientId                = azuread_application.ui.client_id
            clientSecretSettingName = local.easy_auth_name
            openIdIssuer            = "https://login.microsoftonline.com/${data.azurerm_client_config.current.tenant_id}/v2.0"
          }
          validation = {
            allowedAudiences = ["api://${azuread_application.ui.client_id}", azuread_application.ui.client_id]
          }
          # Always show Entra's account picker so presenters can switch between demo users.
          login = {
            loginParameters = ["prompt=select_account"]
          }
        }
      }
      login = {
        tokenStore = { enabled = false }
      }
    }
  }
}
