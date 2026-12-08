# Entra ID: one app registration that is both
#   - the SPA client (the React UI signs in with MSAL, auth code + PKCE, no client secret), and
#   - the protected API (audience of the access token the UI sends to /api and that the
#     orchestrator forwards to every A2A agent).
# App roles carry authorization (Clinician / Researcher); only assigned users can sign in.

locals {
  ui_fqdn      = "${local.ui_app}.${azurerm_container_app_environment.main.default_domain}"
  graph_app_id = "00000003-0000-0000-c000-000000000000"
  graph_scopes = {
    openid         = "37f7f235-527c-4136-accd-4a02d197296e"
    profile        = "14dad69e-099b-42c9-810b-d002981feec1"
    email          = "64a6cdd6-aab1-4aaf-94b8-3cc8405e90d0"
    offline_access = "7427e0e9-2fba-42fe-b0c0-848c9e6a8182" # MSAL needs it to refresh tokens silently
  }
  app_roles = {
    Clinician  = "Can open records of patients on their care-team panel."
    Researcher = "De-identified, aggregate cohort statistics only; no patient-level records."
  }
  # object id -> role; the deployer is always assigned.
  user_roles = merge({ (data.azurerm_client_config.current.object_id) = var.deployer_role }, var.demo_users)
}

resource "random_uuid" "scope_agents_access" {}

resource "random_uuid" "app_role" {
  for_each = local.app_roles
}

resource "azuread_application" "ui" {
  display_name     = "Healthcare A2A Demo (${local.name})"
  sign_in_audience = "AzureADMyOrg"

  single_page_application {
    redirect_uris = ["https://${local.ui_fqdn}/", "http://localhost:5173/"]
  }

  api {
    requested_access_token_version = 2
    oauth2_permission_scope {
      id                         = random_uuid.scope_agents_access.result
      value                      = "agents.access"
      type                       = "User"
      enabled                    = true
      admin_consent_display_name = "Use the healthcare agents"
      admin_consent_description  = "Call the healthcare A2A agents as the signed-in user."
      user_consent_display_name  = "Use the healthcare agents"
      user_consent_description   = "Call the healthcare A2A agents on your behalf."
    }
  }

  dynamic "app_role" {
    for_each = local.app_roles
    content {
      id                   = random_uuid.app_role[app_role.key].result
      value                = app_role.key
      display_name         = app_role.key
      description          = app_role.value
      allowed_member_types = ["User"]
      enabled              = true
    }
  }

  required_resource_access {
    resource_app_id = local.graph_app_id
    dynamic "resource_access" {
      for_each = local.graph_scopes
      content {
        id   = resource_access.value
        type = "Scope"
      }
    }
  }

  lifecycle {
    # Set by azuread_application_identifier_uri below (it needs the client id first).
    ignore_changes = [identifier_uris]
  }
}

resource "azuread_application_identifier_uri" "ui" {
  application_id = azuread_application.ui.id
  identifier_uri = "api://${azuread_application.ui.client_id}"
}

resource "azuread_service_principal" "ui" {
  client_id                    = azuread_application.ui.client_id
  app_role_assignment_required = true # only assigned users can sign in
  tags                         = ["HideApp", "WindowsAzureActiveDirectoryIntegratedApp"]
}

resource "azuread_app_role_assignment" "users" {
  for_each            = local.user_roles
  app_role_id         = random_uuid.app_role[each.value].result
  principal_object_id = each.key
  resource_object_id  = azuread_service_principal.ui.object_id
  depends_on          = [azuread_application.ui] # the app roles must exist first
}

# Tenant-wide admin consent, so assigned users who are not admins don't hit "Need admin approval":
#  - Graph sign-in scopes only (no access beyond each user's own basic profile)
#  - this app's own agents.access scope
data "azuread_service_principal" "graph" {
  client_id = local.graph_app_id
}

resource "azuread_service_principal_delegated_permission_grant" "ui_signin" {
  service_principal_object_id          = azuread_service_principal.ui.object_id
  resource_service_principal_object_id = data.azuread_service_principal.graph.object_id
  claim_values                         = keys(local.graph_scopes)
}

resource "azuread_service_principal_delegated_permission_grant" "ui_agents" {
  service_principal_object_id          = azuread_service_principal.ui.object_id
  resource_service_principal_object_id = azuread_service_principal.ui.object_id
  claim_values                         = ["agents.access"]
  depends_on                           = [azuread_application.ui, azuread_application_identifier_uri.ui]
}
