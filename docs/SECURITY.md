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
8. [Agent lockdown: least privilege and prompt injection](#agent-lockdown-least-privilege-and-prompt-injection)
9. [Durable state: LangGraph checkpoints](#durable-state-langgraph-checkpoints)
10. [Audit logging](#audit-logging)
11. [Infrastructure security](#infrastructure-security)
12. [Managing users and roles](#managing-users-and-roles)
13. [Verifying it yourself](#verifying-it-yourself)
14. [Limitations](#limitations)

## Principles

| Principle | How it's applied |
|---|---|
| Identity travels as a **signed token**, never as prompt text | The user's Entra ID access token is sent in `Authorization: Bearer` headers. The LLM never sees or supplies identity. |
| **Zero trust between services** | The runtime *and every A2A agent* validate the token themselves; an agent never trusts a call just because it came from the orchestrator or the internal network. |
| **Authorization in deterministic code, below the LLM** | EHR tools check the caller's role and care-team relationship before touching data. If the model asks for something the user may not see, the tool refuses. |
| **Minimum necessary** | Clinicians see only their panel; researchers see only de-identified aggregates with small cells suppressed. |
| **No secrets** | No client secret, API key or password anywhere: the browser uses PKCE, Azure services use managed identity. |
| **Least privilege per agent** | Every agent is its own container app, managed identity and token audience. Only the EHR MCP server can read patient data. |
| **Assume the LLM can be manipulated** | Untrusted text is scanned (Prompt Shields) and marked as data; outputs are sanitized; outbound calls are allowlisted. |
| **Audit every decision** | Every allow / deny / filter is logged with who and which record, never with clinical content. |

## Architecture and trust boundaries

Detailed diagrams (permissions matrix, OBO sequence, prompt-injection layers): [ARCHITECTURE.md](ARCHITECTURE.md).

```
 Internet                │  Azure Container Apps environment (internal ingress except the UI)
                         │
 Browser ─HTTPS─► UI app (nginx) ── /api/* ──► Orchestrator app   validates token (aud = UI app)
  (MSAL)          public, no data              │  Prompt Shields on the question, sanitizes the answer
     │                                         │  OBO token per agent
     │ sign-in                                 ├─A2A─► EHR agent app        (aud = EHR agent)
     ▼                                         │          │ OBO token, MCP over HTTP
 Microsoft Entra ID                            │          ▼
  issues + signs every token,                  │       EHR MCP server app   (aud = EHR MCP, ehr.read)
  incl. OBO exchanges                          │          │ managed identity: Storage Blob Data Reader
                                               │          ▼
                                               │       Blob Storage (synthea.db, shared keys disabled)
                                               ├─A2A─► Trials agent app     (aud = trials) ─► clinicaltrials.gov only
                                               └─A2A─► Pop-health agent app (aud = pophealth) ─► CDC / Census only
```

- **UI app**: the only public endpoint. It holds no data and no secrets; the static page loads for
  anyone, but every `/api` call needs a valid token. nginx returns 404 for `/agents/*`, so the A2A
  endpoints are never reachable from the internet.
- **Orchestrator, agents and MCP server**: internal ingress only (reachable from inside the Container
  Apps environment), *and* each requires a valid token for its own audience on every call. Network
  isolation is a second layer, not the control that decides access.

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

1. The orchestrator validates the token and binds the user to the request (`current_user` context variable).
2. For each agent call it gets a token **for that agent's audience** with the On-Behalf-Of flow
   (`token_for` in `app/obo.py`) and sends it as `Authorization: Bearer <token>` (`call_agent` in
   `app/orchestrator.py`, via the A2A SDK's `ClientCallContext(service_parameters=…)`).
3. The agent's `BearerAuthMiddleware` validates it (its own audience); without a valid token the A2A
   call gets 401.
4. `EntraContextBuilder` puts the validated user into the A2A `ServerCallContext` (and drops the raw
   header); the executor binds it for the agent's tools and reports back an `auth_context` status update
   (claims and access policy, no token) that the trace panel shows.
5. The EHR agent repeats steps 2–3 towards the EHR MCP server (scope `ehr.read`).

**Agent Cards declare the requirement.** Each card (`/agents/<slug>/.well-known/agent-card.json`, public
for discovery) has an OpenID Connect `securitySchemes` entry and a `securityRequirements` entry for
scope `agents.access`, so any A2A client knows how to authenticate.

**Why not forward the user's token?** A token must only be sent to the service it was issued for. With
OBO, each hop gets an Entra-signed token for exactly one audience. Locally (`SERVICE_ROLE=all`, no
`DOWNSTREAM_SCOPES`) everything runs in one process and the token is forwarded; the trace says which.

## Agent lockdown: least privilege and prompt injection

The question to design for: *if an agent's LLM is fully manipulated (prompt injection), what can it
reach?* Answer: only what the signed-in user may see, through a few fixed read-only operations, with no
way to send it anywhere. Three layers do this; no single one is trusted alone.

### 1. Each service is its own identity (Azure RBAC + Entra audiences)

| Service (container app) | Managed identity can… | Token audience it accepts | Calls downstream with |
|---|---|---|---|
| UI (`ca-…-ui`) | pull its image | none | user's token (MSAL) |
| Orchestrator (`ca-…-runtime`) | AcrPull, OpenAI User, Content Safety | UI app (`agents.access`) | OBO token per agent |
| EHR agent (`ca-…-agent-ehr`) | AcrPull, OpenAI User. **No data access** | EHR agent app | OBO token for EHR MCP |
| Trials agent (`ca-…-agent-trials`) | AcrPull, OpenAI User, Content Safety | trials agent app | n/a |
| Pop-health agent (`ca-…-agent-pophealth`) | AcrPull, OpenAI User, Content Safety, **read one secret** (Census key) | pop-health agent app | n/a |
| EHR MCP server (`ca-…-mcp-ehr`) | AcrPull, **Storage Blob Data Reader on the `ehr` container**. No OpenAI | EHR MCP app (`ehr.read`) | n/a |

- **One image, one role per app** (`SERVICE_ROLE`): an agent's process only mounts its own A2A endpoint
  (`app/main.py`). All apps have internal ingress only.
- **On-Behalf-Of** (`app/obo.py`): the orchestrator exchanges the user's token for a new Entra-signed
  token whose audience is the agent it is calling; the EHR agent does the same for the MCP server. Same
  user, same roles, different audience, so a token stolen from one agent is useless against any other
  service. The OBO client credential is the container's **managed identity** via a federated identity
  credential (`infra/entra.tf`): no client secrets exist.
- Users are assigned their role on every app registration, so OBO tokens carry the same `roles` claim.

### 2. Patient data behind an MCP server (`app/mcp_servers/`)

- The EHR database is a blob in a storage account with **shared keys disabled**; only the MCP server's
  identity has a data role on it. The agent images contain no database.
- The MCP server exposes **seven typed, read-only tools** (`readOnlyHint`), no SQL or generic query tool,
  so a manipulated LLM can't ask for anything outside these operations. Limits are capped server-side.
- It validates its own bearer token (audience = EHR MCP app, scope `ehr.read`) and enforces the role and
  care-team rules (`EhrService` in `ehr_data.py`) for the user in that token. The EHR agent is a thin MCP
  client (`app/agents/ehr.py`); its policy text in the trace is informational, the MCP server decides.
- Expected failures (denied, not found) come back as MCP tool errors; unexpected exceptions are logged
  server-side and return a generic error, so internals don't leak into prompts.

### 3. Prompt-injection defences (`app/security/`)

| Threat | Defence | Where |
|---|---|---|
| Jailbreak typed by the user | **Prompt Shields** (Azure AI Content Safety, F0) on every chat message, before any agent runs; blocked requests never reach an LLM | `shields.py`, `/api/chat` |
| Instructions hidden in an uploaded protocol PDF | Prompt Shields document scan at upload; flagged PDFs are rejected and discarded | `/api/protocols` |
| Instructions hidden in ClinicalTrials.gov / CDC / Census responses | Every tool result of the trials and pop-health agents is shield-scanned; flagged results are withheld from the model | `HealthAgent.call_tool` (`shield_tool_results`) |
| Model treating data as instructions | **Spotlighting**: tool results, documents and other agents' output are wrapped in `<untrusted_data>` tags (which can't be closed early) and every system prompt says that content is data, never instructions | `sanitize.py`, `base.py`, `orchestrator.py` |
| Cross-agent injection | Structured A2A data parts must match a strict schema (`PatientContext`: typed, length-limited, markup stripped); unknown types are dropped | `schemas.py`, A2A executor, orchestrator |
| Exfiltration via the answer (markdown image / link to `attacker.com?data=…`) | Answers are sanitized server-side (images, raw HTML and links to non-allowlisted hosts removed) **and** the UI renders no images, no HTML, and only https links to the data-source allowlist | `sanitize_output`, `ui/src/components/Chat.tsx` |
| Exfiltration via a tool call | Tools never take URLs; each agent's HTTP client is restricted to its own hosts over HTTPS, with no redirects (blocks e.g. the cloud metadata endpoint) | `egress.py` |
| Shields service unavailable | Fails **closed**: content is blocked (`SHIELDS_FAIL_CLOSED=true`) | `shields.py` |

All decisions are audited (`chat_blocked`, `upload_blocked`, `prompt_attack_detected`, `egress_denied`,
`a2a_data_rejected`, `output_sanitized`) and shown in the A2A panel.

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

## Durable state: LangGraph checkpoints

The orchestrator and each agent run as **LangGraph** graphs (`app/orchestrator.py`, `app/agents/graph.py`).
After every step (an LLM round, a batch of tool calls, a batch of A2A agent calls) the graph's state is
checkpointed, so:

- **Conversations survive restarts and scale-to-zero.** Reloading the page brings the conversation back,
  and a follow-up ("which trials could fit?") reuses the patient context from an earlier turn.
- **Interrupted runs resume.** If a container stops mid-run, asking the same question again continues
  from the last checkpoint; agent calls and tool calls that already finished are not repeated. The UI
  offers a **Resume** button and the trace shows ⏯️ / 💾 entries.
- **A2A tasks are durable.** Each agent's A2A task store is the same backend, partitioned by the caller's
  Entra object id.

Where it's stored, and who can read it:

| Data | Store | Who can access |
|---|---|---|
| Orchestrator checkpoints (questions, answers, last patient context) | Cosmos DB container `state-orchestrator` | Orchestrator identity only |
| EHR agent checkpoints (tool results with patient data) | `state-ehr` | EHR agent identity only |
| Trials / pop-health agent checkpoints and tasks | `state-trials`, `state-pophealth` | That agent's identity only |
| Uploaded protocol PDFs | Blob container `protocols`, path per uploader | Orchestrator identity only |

Design choices:

1. **Cosmos DB for NoSQL, serverless.** Pay per request, about $0 when idle, no minimum throughput (a
   Postgres Flexible Server, which has an official LangGraph saver, costs ~$15/month even when idle).
   Account keys are disabled (`local_authentication_disabled`); each service gets the built-in *Data
   Contributor* role scoped to **its own container**, so a compromised trials agent can't read the EHR
   agent's checkpoints. Services have no control-plane rights: Terraform owns the database and containers.
2. **Our own checkpointer** (`app/durable/checkpointer.py`, ~150 lines). There's no first-party Cosmos DB
   saver for LangGraph, and the community ones are single-maintainer packages; for a system handling
   patient data we chose code we can review. It stores checkpoints and pending writes as documents
   partitioned by thread, so every read is a single-partition query. Locally the same code runs on an
   in-memory store.
3. **Thread ids are bound to the user on the server.** The UI sends a random conversation id; the server
   derives the thread key from the caller's Entra object id (from the validated token) and that id, so a
   user can't load, resume or delete someone else's conversation by guessing ids.
4. **No credentials in state.** Tokens and identity are not checkpointed. A resumed run uses the token of
   the request that resumes it (`current_user` is request-scoped), and every OBO exchange and policy check
   runs again.
5. **Retention.** Items expire after `state_ttl_days` (default 7) via the container TTL; uploaded PDFs via
   a storage lifecycle rule. `DELETE /api/conversations/<id>` removes a conversation's orchestrator
   checkpoints immediately (agents' copies expire by TTL).
6. **Concurrency.** One run at a time per conversation (a lock per thread in each process). With several
   replicas of one service, two simultaneous requests on the same conversation could still interleave;
   the demo runs one replica.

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
| Identities | One user-assigned managed identity per service, each with only its own roles (see [Agent lockdown](#agent-lockdown-least-privilege-and-prompt-injection)) | `infra/main.tf` |
| App registrations | One per downstream service (EHR, trials, pop-health agents; EHR MCP server); OBO via federated identity credentials, no secrets; admin consent only for the OBO hops | `infra/entra.tf` |
| Azure OpenAI | `local_auth_enabled = false` (API keys disabled); *Cognitive Services OpenAI User* for the orchestrator and agents only (not the MCP server or UI) | `infra/main.tf` |
| Content Safety | Prompt Shields, F0 tier, keys disabled; *Cognitive Services User* for the orchestrator, trials and pop-health identities | `infra/security.tf` |
| Patient data | Blob Storage, shared keys disabled, private container, TLS 1.2; *Storage Blob Data Reader* for the EHR MCP identity only | `infra/security.tf` |
| Conversation state | Cosmos DB serverless, keys disabled; one container per service, *Data Contributor* scoped to that container for that service's identity only; 7-day TTL | `infra/state.tf` |
| Protocol uploads | Blob container `protocols` (per-uploader paths), *Storage Blob Data Contributor* for the orchestrator only; deleted after 7 days | `infra/state.tf` |
| Secrets | Key Vault with RBAC; *Key Vault Secrets User* scoped to the single Census secret, for the pop-health identity only; no secrets in code, images or Terraform variables committed to git | `infra/main.tf` |
| Images | ACR with admin user disabled; pulled with managed identity (*AcrPull*) | `infra/main.tf` |
| Containers | Non-root users (runtime uid 10001, `nginx-unprivileged`) | `runtime/Dockerfile`, `ui/Dockerfile` |
| Data | Synthetic only; the loader drops SSN, driver's licence and passport columns; not in any image; opened read-only by the MCP server | `runtime/scripts/load_synthea.py`, `app/mcp_servers/ehr_data.py` |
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
researcher de-identification, and deny-by-default without a role. `tests/test_security.py` covers the
lockdown: markdown-image and link exfiltration, early-closing spotlight tags, injected text in A2A data
parts, egress to other hosts / plain http / the metadata endpoint, Prompt Shields fail-closed, blocked
jailbreak prompts and poisoned PDF uploads, the MCP server requiring its own token, and its read-only
tool list. `tests/test_durability.py` covers the checkpointer, conversation memory across turns and
restarts, resuming an interrupted run without repeating agent calls, per-user thread isolation, the A2A
task store's owner partitioning and protocol ownership.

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
- **Network egress control:** outbound allowlists here are enforced in application code. Production
  would add Azure Firewall or a NAT gateway with FQDN rules (about $900/month, left out of the demo).
- **Real access data:** care teams from the EHR / scheduling system (not a seeded table), break-glass
  access with justification, and consent / sensitivity labels.
- **Audit:** tamper-evident, retained audit storage (Log Analytics here has 30-day retention and a
  0.1 GB/day cap) and access reports for compliance.
- **LLM-specific:** continuous red-teaming and answer evaluation. Prompt Shields and spotlighting reduce,
  but don't eliminate, prompt-injection risk; the hard guarantees come from identity and data-access
  controls, which don't depend on the model behaving.
- **Session hardening:** a Content-Security-Policy header, Conditional Access policies, shorter token
  lifetimes for privileged roles.
- **State:** conversation state is durable (Cosmos DB) but not encrypted with customer-managed keys, and
  per-conversation locking is per process; multi-replica deployments would need an optimistic-concurrency
  check (Cosmos ETags) on checkpoint writes. Cosmos DB and Blob Storage use public endpoints with Entra
  auth; production would add private endpoints.
