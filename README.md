# Healthcare A2A Agent Demo (Azure)

A small but real **Agent-to-Agent (A2A)** demo: a React UI and a Python agent runtime, deployed to
Azure Container Apps with Terraform and Entra ID sign-in.

```
Browser ──MSAL sign-in, Bearer token──► UI container (React + nginx) ──/api──► Runtime container (internal only)
                                                                               Orchestrator ──A2A JSON-RPC──► EHR & Claims agent
                                                                                                         ├──► Clinical Trial Protocol agent
                                                                                                         └──► Census & CDC agent
```

| Agent | Data | Example |
|---|---|---|
| **EHR & Claims** | [Synthea](https://synthea.mitre.org) synthetic patients (112 patients, 14k claims) in SQLite | "What did Lani Schaefer's care cost over the last 5 years?" |
| **Clinical Trial Protocol** | ClinicalTrials.gov API v2 + uploaded protocol PDFs | "Find recruiting type 2 diabetes trials in Massachusetts" |
| **Census & CDC** | Census ACS 5-year + CDC PLACES | "What social needs are most common in Hampden County, MA?" |

Every agent is its own A2A server with an Agent Card (`/agents/<slug>/.well-known/agent-card.json`).
The orchestrator discovers them by fetching their cards and calls them with streaming `SendMessage`
(a2a-sdk 1.4, A2A protocol 1.0). For patient questions it calls the EHR agent first, then passes the
patient context (age, sex, conditions, county FIPS) to the other agents as an **A2A data part**, in parallel.
The UI's right-hand panel shows every A2A request and task event live.

> All patient data is synthetic. Nothing in this demo is medical advice.

## Identity and access (who can see what)

1. **Sign-in:** the UI signs in with MSAL (Entra ID, auth code + PKCE, no secrets in the browser) and gets
   an access token for this app's API scope `agents.access`. Only users assigned to the Entra app can sign in.
2. **Every hop validates the token:** the runtime checks signature (Entra JWKS), issuer, audience, expiry and
   scope on every `/api` call. The orchestrator forwards the token as `Authorization: Bearer` on every A2A
   call, and **each agent validates it again**. A2A calls without a valid token get 401. Agent Cards
   declare this as an OpenID Connect `securitySchemes` entry.
3. **Authorization in code, not in the prompt:** the validated identity is bound to the request
   (`app/auth.py`), and the EHR tools enforce it. The LLM never supplies or sees the identity.
   - **Clinician** role: only patients on their care-team panel (`care_team` table). Other patients don't
     exist for them; searches report how many results were withheld.
   - **Researcher** role: no patient-level records; cohort searches return de-identified aggregates with
     small cells (<5) suppressed.
   - No role: denied.
4. **Audit:** every allow/deny/filter decision is logged (`audit event=... user=<oid> roles=... patient=...`),
   without clinical content.

Roles are Entra **app roles** assigned in Terraform (`demo_users` = object id => role, `deployer_role`).
All agents share one audience (one app registration), so the token is forwarded as-is; with separate
app registrations per agent you'd use the On-Behalf-Of flow to get a token per agent instead.

Full details (token flow, claims, validation, audit, infrastructure controls, limitations):
**[docs/SECURITY.md](docs/SECURITY.md)**.

## Run locally (no Azure needed)

Prereqs: Python + [uv](https://docs.astral.sh/uv/), Node 20+.

```bash
# 1. Runtime
cd runtime
uv sync
uv run python scripts/load_synthea.py          # downloads Synthea sample (~9 MB) -> data/synthea.db
uv run uvicorn app.main:app --port 8000

# 2. UI (second terminal)
cd ui
npm install
npm run dev                                    # http://localhost:5173 (proxies /api to :8000)
```

Without an Azure OpenAI endpoint the runtime runs in **mock mode**: deterministic keyword routing
and templated answers, but the A2A traffic, tools and live public data are all real. To use a model,
copy `runtime/.env.example` to `runtime/.env` and set `AZURE_OPENAI_ENDPOINT` (auth uses your
`az login` identity, or set `AZURE_OPENAI_API_KEY`).

Or with Docker: `docker compose up --build` → http://localhost:8080.

### Tests

```bash
cd runtime
uv run pytest                       # offline: A2A round trips run in-process
RUN_NETWORK_TESTS=1 uv run pytest   # + full 3-agent scenario against live public APIs
```

## Deploy to Azure

Cheap by design (about $5–10/month while idle): Container Apps consumption plan with scale-to-zero,
ACR Basic, a pay-per-token mini model, and a Log Analytics daily cap. See [docs/PLAN.md](docs/PLAN.md).

Prereqs: Azure CLI (`az login`), Terraform ≥ 1.9, permission to create app registrations in Entra ID.

```bash
infra/scripts/bootstrap-state.sh           # once: storage account for Terraform state
cd infra
cp terraform.tfvars.example terraform.tfvars   # set subscription_id, demo users
terraform init -backend-config=backend.hcl
cd .. && infra/scripts/deploy.sh               # builds images with ACR Tasks, then terraform apply
```

What gets created: resource group, Log Analytics + App Insights, user-assigned managed identity,
ACR, Key Vault (RBAC), Azure OpenAI (keyless, managed identity only), Container Apps environment,
`ca-<prefix>-runtime` (**internal ingress**), `ca-<prefix>-ui` (external; static files only, every API
call needs a token), and an Entra app registration (SPA + API, app roles) that only assigned users can sign in to.

Before a live demo: `terraform apply -var image_tag=<tag> -var demo_mode=true` keeps one replica
warm (no cold starts). Set it back to `false` afterwards.

## Repo layout

```
runtime/   FastAPI + a2a-sdk agent runtime (app/agents/*, app/orchestrator.py), Synthea loader, tests
ui/        React 19 + Vite + Tailwind; nginx config that proxies /api with SSE
infra/     Terraform (azurerm, azuread, azapi) + bootstrap/deploy scripts
docs/      PLAN.md, SECURITY.md
```
