# Entra ID app registration used by Container Apps built-in auth (Easy Auth) on the UI.
# Only users assigned to the enterprise app can sign in.

locals {
  ui_fqdn         = "${local.ui_app}.${azurerm_container_app_environment.main.default_domain}"
  ui_callback_url = "https://${local.ui_fqdn}/.auth/login/aad/callback"
  graph_app_id    = "00000003-0000-0000-c000-000000000000"
  graph_user_read = "e1fe6dd8-ba31-4d61-89e7-88639da4683d" # delegated User.Read
  allowed_users   = toset(concat([data.azurerm_client_config.current.object_id], var.demo_user_object_ids))
}

resource "azuread_application" "ui" {
  display_name     = "Healthcare A2A Demo (${local.name})"
  sign_in_audience = "AzureADMyOrg"

  web {
    redirect_uris = [local.ui_callback_url]
    implicit_grant {
      id_token_issuance_enabled = true
    }
  }

  required_resource_access {
    resource_app_id = local.graph_app_id
    resource_access {
      id   = local.graph_user_read
      type = "Scope"
    }
  }
}

resource "azuread_application_password" "ui" {
  application_id = azuread_application.ui.id
  display_name   = "container-apps-easy-auth"
  end_date       = timeadd(time_static.secret_start.rfc3339, "4320h") # 180 days
}

resource "time_static" "secret_start" {}

resource "azuread_service_principal" "ui" {
  client_id                    = azuread_application.ui.client_id
  app_role_assignment_required = true # only assigned users can sign in
  tags                         = ["HideApp", "WindowsAzureActiveDirectoryIntegratedApp"]
}

resource "azuread_app_role_assignment" "users" {
  for_each            = local.allowed_users
  app_role_id         = "00000000-0000-0000-0000-000000000000" # default access
  principal_object_id = each.value
  resource_object_id  = azuread_service_principal.ui.object_id
}

# Admin consent (tenant-wide) for the sign-in scopes only, so assigned users who are not admins
# don't hit "Need admin approval". No access beyond each user's own basic profile.
data "azuread_service_principal" "graph" {
  client_id = local.graph_app_id
}

resource "azuread_service_principal_delegated_permission_grant" "ui_signin" {
  service_principal_object_id          = azuread_service_principal.ui.object_id
  resource_service_principal_object_id = data.azuread_service_principal.graph.object_id
  claim_values                         = ["openid", "profile", "email"] # exactly what Easy Auth requests at sign-in
}
