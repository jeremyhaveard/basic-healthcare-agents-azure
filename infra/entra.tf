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

# ======================================================================
# One app registration (= one token audience) per downstream service.
#
#   browser --token(aud=ui app)--> orchestrator --OBO(aud=ehr agent)--> EHR agent --OBO(aud=ehr-mcp)--> EHR MCP
#                                               --OBO(aud=trials)-----> trials agent
#                                               --OBO(aud=pophealth)--> pop-health agent
#
# A token is only accepted by the service it was issued for, so a compromised agent can't replay
# its token against another agent or the data server. OBO keeps the same user and roles at each hop.
# The OBO clients (orchestrator = ui app, EHR agent) authenticate with their managed identity through a
# federated identity credential: there are no client secrets.
# ======================================================================
locals {
  api_apps = {
    ehr       = { name = "EHR agent", scope = "agents.access" }
    trials    = { name = "Clinical trials agent", scope = "agents.access" }
    pophealth = { name = "Population health agent", scope = "agents.access" }
    mcp_ehr   = { name = "EHR MCP server (data)", scope = "ehr.read" }
  }
  # Every user needs their role on each downstream app: OBO tokens carry the roles assigned there.
  api_user_roles = merge([
    for app in keys(local.api_apps) : {
      for oid, role in local.user_roles : "${app}/${oid}" => { app = app, oid = oid, role = role }
    }
  ]...)
  fic_issuer = "https://login.microsoftonline.com/${data.azurerm_client_config.current.tenant_id}/v2.0"
}

resource "random_uuid" "api_scope" {
  for_each = local.api_apps
}

resource "azuread_application" "api" {
  for_each         = local.api_apps
  display_name     = "Healthcare A2A ${each.value.name} (${local.name})"
  sign_in_audience = "AzureADMyOrg"

  api {
    requested_access_token_version = 2
    oauth2_permission_scope {
      id                         = random_uuid.api_scope[each.key].result
      value                      = each.value.scope
      type                       = "User"
      enabled                    = true
      admin_consent_display_name = "Call the ${each.value.name}"
      admin_consent_description  = "Call the ${each.value.name} as the signed-in user."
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

  lifecycle {
    ignore_changes = [identifier_uris]
  }
}

resource "azuread_application_identifier_uri" "api" {
  for_each       = local.api_apps
  application_id = azuread_application.api[each.key].id
  identifier_uri = "api://${azuread_application.api[each.key].client_id}"
}

resource "azuread_service_principal" "api" {
  for_each                     = local.api_apps
  client_id                    = azuread_application.api[each.key].client_id
  app_role_assignment_required = true
  tags                         = ["HideApp", "WindowsAzureActiveDirectoryIntegratedApp"]
}

resource "azuread_app_role_assignment" "api_users" {
  for_each            = local.api_user_roles
  app_role_id         = random_uuid.app_role[each.value.role].result
  principal_object_id = each.value.oid
  resource_object_id  = azuread_service_principal.api[each.value.app].object_id
  depends_on          = [azuread_application.api]
}

# Admin consent for the OBO hops: orchestrator (ui app) -> each agent, EHR agent -> EHR MCP server.
resource "azuread_service_principal_delegated_permission_grant" "orchestrator_agents" {
  for_each                             = toset(["ehr", "trials", "pophealth"])
  service_principal_object_id          = azuread_service_principal.ui.object_id
  resource_service_principal_object_id = azuread_service_principal.api[each.key].object_id
  claim_values                         = ["agents.access"]
  depends_on                           = [azuread_application.api, azuread_application_identifier_uri.api]
}

resource "azuread_service_principal_delegated_permission_grant" "ehr_agent_mcp" {
  service_principal_object_id          = azuread_service_principal.api["ehr"].object_id
  resource_service_principal_object_id = azuread_service_principal.api["mcp_ehr"].object_id
  claim_values                         = ["ehr.read"]
  depends_on                           = [azuread_application.api, azuread_application_identifier_uri.api]
}

# Secretless OBO: the app trusts tokens of one specific managed identity as its client credential.
resource "azuread_application_federated_identity_credential" "orchestrator" {
  application_id = azuread_application.ui.id
  display_name   = "orchestrator-managed-identity"
  description    = "Orchestrator container app: On-Behalf-Of exchange for the agents"
  audiences      = ["api://AzureADTokenExchange"]
  issuer         = local.fic_issuer
  subject        = azurerm_user_assigned_identity.svc["orchestrator"].principal_id
}

resource "azuread_application_federated_identity_credential" "ehr_agent" {
  application_id = azuread_application.api["ehr"].id
  display_name   = "ehr-agent-managed-identity"
  description    = "EHR agent container app: On-Behalf-Of exchange for the EHR MCP server"
  audiences      = ["api://AzureADTokenExchange"]
  issuer         = local.fic_issuer
  subject        = azurerm_user_assigned_identity.svc["ehr"].principal_id
}
