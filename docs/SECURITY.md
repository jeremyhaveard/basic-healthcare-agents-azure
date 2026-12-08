# Security design

How identity, authorization and data protection work in the Healthcare A2A Agent Demo, and how to
verify them. Everything here is enforced in code or infrastructure in this repo; the file and function
names are given so you can check.

> The demo uses **synthetic data only** (Synthea). The controls below follow the patterns you'd use with
> real PHI, but this deployment is not a HIPAA-compliant production system (see [Limitations](#limitations)).

## Contents

1. [Principles](#principles)
2. [Architecture and trust boundaries](#architecture-and-trust-boundaries)
3. [How the bearer token is generated](#how-the-bearer-token-is-generated)
4. [What's in the token](#whats-in-the-token)
5. [Token validation (every hop)](#token-validation-every-hop)
6. [Passing identity to the A2A agents](#passing-identity-to-the-a2a-agents)
7. [Authorization: roles and care-team relationships](#authorization-roles-and-care-team-relationships)
8. [Audit logging](#audit-logging)
9. [Infrastructure security](#infrastructure-security)
10. [Managing users and roles](#managing-users-and-roles)
11. [Verifying it yourself](#verifying-it-yourself)
12. [Limitations](#limitations)

## Principles

| Principle | How it's applied |
|---|---|
| Identity travels as a **signed token**, never as prompt text | The user's Entra ID access token is sent in `Authorization: Bearer` headers. The LLM never sees or supplies identity. |
| **Zero trust between services** | The runtime *and every A2A agent* validate the token themselves; an agent never trusts a call just because it came from the orchestrator or the internal network. |
| **Authorization in deterministic code, below the LLM** | EHR tools check the caller's role and care-team relationship before touching data. If the model asks for something the user may not see, the tool refuses. |
| **Minimum necessary** | Clinicians see only their panel; researchers see only de-identified aggregates with small cells suppressed. |
| **No secrets** | No client secret, API key or password anywhere: the browser uses PKCE, Azure services use managed identity. |
| **Audit every decision** | Every allow / deny / filter is logged with who and which record, never with clinical content. |

## Architecture and trust boundaries

```
 Internet                         │  Azure Container Apps environment (private network)
                                  │
 Browser ──HTTPS──► UI app (nginx, public ingress)
  (MSAL)            serves static files; proxies /api/* ─────► Runtime app (internal ingress only)
     │                                                           ├─ /api/*   FastAPI: validates token
     │ sign-in                                                   ├─ orchestrator ──A2A + Bearer──┐
     ▼                                                           ├─ /agents/ehr/       ◄─────────┤ each validates
 Microsoft Entra ID                                              ├─ /agents/trials/    ◄─────────┤ the token again
  (issues + signs tokens)                                        └─ /agents/pophealth/ ◄─────────┘
                                                                       │ managed identity (no keys)
                                                                       ▼
                                                                 Azure OpenAI, Key Vault, ACR
```

- **UI app**: the only public endpoint. It holds no data and no secrets; the static page loads for
  anyone, but every `/api` call needs a valid token. nginx returns 404 for `/agents/*`, so the A2A
  endpoints are never reachable from the internet.
- **Runtime app**: internal ingress only (reachable from inside the Container Apps environment), *and*
  it requires a valid token on every `/api` and A2A call. Network isolation is a second layer, not the
  control that decides access.

## How the bearer token is generated

The app never creates tokens. **Microsoft Entra ID issues and signs them**; the browser obtains them
with the OAuth 2.0 **authorization code flow with PKCE**, implemented by MSAL (`ui/src/auth.ts`).

```
Browser (MSAL)                     Entra ID (login.microsoftonline.com)           Runtime / agents
──────────────                     ───────────────────────────────────           ────────────────
1. "Log in" clicked
   generate random code_verifier,
   code_challenge = SHA256(verifier)
2. redirect ──────────────────────► /authorize?client_id=<app>
                                      &scope=api://<app>/agents.access openid profile offline_access
                                      &code_challenge=…&prompt=select_account
                                   3. User picks an account, password + MFA.
                                      Entra checks the user is ASSIGNED to the app
                                      (not assigned → blocked here)
4. ◄────────── redirect back to https://<ui>/?code=<one-time code>
5. POST /token  ──────────────────► code + code_verifier
                                   6. Entra checks verifier matches challenge (proves this
                                      browser started the login), then builds the access
                                      token and SIGNS it with its private key (RS256)
7. ◄────────── access token (JWT) + ID token + refresh token
8. kept in sessionStorage (this tab only)
9. every /api call: Authorization: Bearer <access token> ─────────────────────► validated with
                                                                                 Entra's PUBLIC keys
```

Why PKCE: a single-page app can't keep a client secret. The one-time `code` is useless without the
`code_verifier`, which never leaves the browser that started the sign-in.

**Renewal.** Before each API call `getAccessToken()` calls MSAL `acquireTokenSilent`, which returns the
cached token or uses the refresh token (`offline_access`) to get a new one in the background. If Entra
requires interaction (expired session, password change, MFA policy), MSAL redirects to sign-in.

**Storage.** `sessionStorage`: tokens don't outlive the browser tab and aren't shared across tabs. The
UI never displays the raw token; the trace panel shows only the claims the runtime validated.

## What's in the token

An access token is a JWT, three base64url parts: `header.payload.signature`. The claims the app relies on:

| Claim | Example | Used for |
|---|---|---|
| `iss` | `https://login.microsoftonline.com/<tenant>/v2.0` | Proves the token was issued by this tenant's Entra |
| `aud` | the app registration's client id | Proves it was issued for *this* API |
| `scp` | `agents.access` | The delegated permission the user granted the app |
| `oid` | user's object id | Stable user identity (audit, panel mapping) |
| `name`, `preferred_username` | `Patrick Drone`, `patrick.drone@…` | Display |
| `roles` | `["Clinician"]` | App role assignment (Terraform); drives EHR access |
| `exp`, `iat`, `nbf` | timestamps | Lifetime, typically 60–90 minutes |

**Why it can't be forged:** the signature is made with a private key only Entra holds. Changing any
claim (say, adding `Clinician` to `roles`) breaks the signature, and validation rejects it.

To inspect a real token: sign in, open browser DevTools → Network → any `/api/chat` request → copy the
`Authorization` header value → paste it into [jwt.ms](https://jwt.ms) (Microsoft's decoder, which decodes
locally in the browser).

## Token validation (every hop)

`runtime/app/auth.py` → `TokenValidator.validate()` runs for every `/api` request (`get_user` in
`app/main.py`) and every A2A request (`BearerAuthMiddleware` in `app/agents/a2a_server.py`):

| Check | Rejects |
|---|---|
| Signature (RS256) against Entra's public keys from `/discovery/v2.0/keys` (cached 1 h) | forged or tampered tokens |
| `iss` = `https://login.microsoftonline.com/<tenant>/v2.0` | tokens from other tenants or issuers |
| `aud` = this app's client id (or `api://<client id>`) | tokens issued for other APIs (e.g. Graph) |
| `exp` / `iat` present and valid (60 s clock-skew leeway) | expired tokens |
| `oid` present | malformed tokens |
| `scp` contains `agents.access` | tokens without the delegated permission |

Failures return **HTTP 401** with `WWW-Authenticate: Bearer` and are written to the audit log.

`REQUIRE_AUTH=true` in Azure. Only for local development (`REQUIRE_AUTH=false`, no Entra settings) does
the runtime fall back to a fixed "local developer" identity with roles from `DEV_USER_ROLES`; the UI
labels this clearly. Identity headers from other sources (for example Easy Auth's `X-MS-CLIENT-PRINCIPAL*`)
are ignored.

## Passing identity to the A2A agents

1. The runtime validates the token and binds the user to the request (`current_user` context variable).
2. For each agent call the orchestrator sends the **same token** as
   `Authorization: Bearer <token>` (`call_agent` in `app/orchestrator.py`, via the A2A SDK's
   `ClientCallContext(service_parameters=…)`).
3. The agent's `BearerAuthMiddleware` validates it again; without a valid token the A2A call gets 401.
4. `EntraContextBuilder` puts the validated user into the A2A `ServerCallContext` (and drops the raw
   header); the executor binds it for the agent's tools and reports back an `auth_context` status update
   (claims and access policy, no token) that the trace panel shows.

**Agent Cards declare the requirement.** Each card (`/agents/<slug>/.well-known/agent-card.json`, public
for discovery) has an OpenID Connect `securitySchemes` entry and a `securityRequirements` entry for
scope `agents.access`, so any A2A client knows how to authenticate.

**Why the token is forwarded as-is:** all three agents share one app registration, so they share one
audience. With separate app registrations per agent (the production pattern for independently owned
agents), the orchestrator would instead use the **On-Behalf-Of flow** (RFC 8693 token exchange) to get a
new Entra-signed token for each agent's audience. Never forward a token to a service it wasn't issued for.

## Authorization: roles and care-team relationships

Authorization is decided in `EhrClaimsAgent._access()` / `_resolve()` (`runtime/app/agents/ehr.py`) from
the **validated token** (roles, oid) plus the **`care_team` table**, never from the prompt.

| Role (token `roles` claim) | EHR & Claims agent | Trials / Census & CDC agents |
|---|---|---|
| **Clinician** | Full records, **only for patients on their care-team panel**. Patients off the panel are treated as "not found" (their existence isn't confirmed). Searches report how many matches were withheld. | Allowed (public data) |
| **Researcher** | **No** patient-level records and no name searches. Cohort queries return **de-identified aggregates** (gender, age band, county) with counts under 5 suppressed. | Allowed (public data) |
| No role | Every EHR tool denied | Allowed (public data) |

- **Relationship-based access:** `care_team(panel, patient_id)` is built by `scripts/load_synthea.py`.
  The demo panel `demo-clinic` has 15 patients, including the UI's scenario patients. Clinicians map to a
  panel via `CLINICIAN_PANELS` (`{"<oid>": "<panel>"}`), otherwise `DEFAULT_CARE_PANEL`.
- **Enforced below the LLM:** the identity is bound to the request context; tools read it with
  `require_user()`. It is never a tool argument, so the model can't change it. A refused tool returns an
  access error to the model, and the system prompt tells it to report this plainly, not work around it.
- **Patient context between agents** (age, sex, county, conditions) is only produced when the EHR agent
  returned a record the user was allowed to see.
- **Visible in the UI:** the A2A panel shows, per agent call, who it ran as, the agent's token check,
  the access policy for that role, and every access decision (🔒 denied, 🔎 withheld, 🛡️ de-identified).

## Audit logging

`audit()` in `app/auth.py` writes one line per decision to the `audit` logger (App Insights / Log Analytics in Azure):

```
audit event=ehr_access user=<oid> roles=Clinician tool=get_patient_summary patient=<id> decision=allow panel=demo-clinic
audit event=ehr_denied user=<oid> roles=Researcher tool=get_patient_summary reason=researcher_record_level
audit event=ehr_access user=<oid> roles=Clinician tool=find_patients decision=filter shown=2 withheld=7
audit event=api_denied user=- path=/api/chat reason=Missing_bearer_token
```

Events: `chat`, `api_denied`, `a2a_task`, `a2a_denied`, `ehr_access`, `ehr_denied`, `ehr_aggregate`.
Logged: who (oid, roles), what (tool, agent), which record (patient id), decision. **Never logged:**
prompt text, answers, clinical content or tokens.

The LLM trace in the UI (full prompts and responses) is streamed only to the signed-in user's own browser
session; it is not written to logs.

## Infrastructure security

| Area | Control | Where |
|---|---|---|
| Sign-in | Single-tenant Entra app; `app_role_assignment_required = true` (unassigned users can't sign in); MFA per tenant policy | `infra/entra.tf` |
| App registration | SPA redirect URIs only (no implicit flow, no client secret); API scope `agents.access`; app roles | `infra/entra.tf` |
| Consent | Tenant-wide admin consent limited to `openid profile email offline_access` (Graph) and the app's own `agents.access` | `infra/entra.tf` |
| Network | Runtime: internal ingress only. UI: HTTPS ingress, `/agents/*` blocked, security headers (`nosniff`, `X-Frame-Options DENY`, `Referrer-Policy`) | `infra/container_apps.tf`, `ui/nginx.conf.template` |
| Azure OpenAI | `local_auth_enabled = false` (API keys disabled); managed identity with *Cognitive Services OpenAI User* only | `infra/main.tf` |
| Secrets | Key Vault with RBAC; apps read with managed identity (*Key Vault Secrets User*); no secrets in code, images or Terraform variables committed to git | `infra/main.tf` |
| Images | ACR with admin user disabled; pulled with managed identity (*AcrPull*) | `infra/main.tf` |
| Containers | Non-root users (runtime uid 10001, `nginx-unprivileged`) | `runtime/Dockerfile`, `ui/Dockerfile` |
| Data | Synthetic only; the loader drops SSN, driver's licence and passport columns; database opened read-only | `runtime/scripts/load_synthea.py`, `app/agents/ehr.py` |
| Terraform state | Azure Storage with Entra auth (`use_azuread_auth`); `terraform.tfvars`, `backend.hcl` and state are git-ignored | `infra/backend.hcl.example`, `.gitignore` |

## Managing users and roles

Users must exist in the tenant (member or guest) **and** be assigned an app role. In `infra/terraform.tfvars`:

```hcl
deployer_role = "Researcher"                                   # the account running Terraform
demo_users = {
  "<user object id>" = "Clinician"                             # Clinician | Researcher
}
```

Then `terraform apply`. Removing a user from `demo_users` removes their assignment; they can no longer
sign in (existing tokens expire within about an hour). Find an object id with
`az ad user show --id <upn> --query id -o tsv`.

## Verifying it yourself

Automated (`cd runtime && uv run pytest`): tests sign tokens with a test RSA key and run them through
the production validator. They cover missing, forged, expired, wrong-audience and wrong-scope tokens (401),
spoofed identity headers (ignored), A2A calls without a token (401), the clinician panel filter,
researcher de-identification, and deny-by-default without a role.

Against the deployment (no sign-in needed):

```bash
U=https://<ui-url>
curl -i $U/api/me                                                 # 401 Missing bearer token
curl -i -H 'X-MS-CLIENT-PRINCIPAL-NAME: x@y.com' $U/api/me        # 401 (spoofed header ignored)
curl -i -H 'Authorization: Bearer abc.def.ghi' $U/api/me          # 401 Invalid token
curl -i $U/agents/ehr/.well-known/agent-card.json                 # 404 (A2A not exposed publicly)
curl -s $U/api/auth-config                                        # public: tenant, client id, scope (no secrets)
```

In the app: sign in as a Clinician and as a Researcher, ask "Summarize patient Ashton Crist", and compare
the **Access policy** and **Access decisions** rows in the A2A panel.

## Limitations

This is a demo. Before handling real PHI you would also need, at least:

- **Compliance:** a BAA with Microsoft, HIPAA risk assessment, and Azure OpenAI configured for your
  data-handling requirements (data residency, abuse-monitoring settings).
- **Network:** private endpoints for Azure OpenAI, Key Vault and ACR; a VNet-integrated Container Apps
  environment; WAF / Front Door in front of the UI.
- **Separate identities per agent** with the On-Behalf-Of flow, so each agent has its own audience and a
  compromised agent can't reuse a token elsewhere.
- **Real access data:** care teams from the EHR / scheduling system (not a seeded table), break-glass
  access with justification, and consent / sensitivity labels.
- **Audit:** tamper-evident, retained audit storage (Log Analytics here has 30-day retention and a
  0.1 GB/day cap) and access reports for compliance.
- **LLM-specific:** prompt-injection testing (e.g. instructions hidden in uploaded protocol PDFs or
  fetched web data), output filtering, and evaluation of answers.
- **Session hardening:** a Content-Security-Policy header, Conditional Access policies, shorter token
  lifetimes for privileged roles.
- **State:** task state and uploaded protocols are in memory (single replica); production would use a
  durable, access-controlled store.
