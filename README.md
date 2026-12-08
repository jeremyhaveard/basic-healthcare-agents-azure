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

The orchestrator and agents are **LangGraph** graphs with every step checkpointed to Azure Cosmos DB
(serverless), so conversations survive reloads, restarts and scale-to-zero, follow-up questions keep their
context, and an interrupted run resumes where it stopped. See
[Durable state](docs/SECURITY.md#durable-state-langgraph-checkpoints).

**Diagrams:** [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) has detailed infrastructure, security
(trust boundaries, permissions, On-Behalf-Of token flow, prompt-injection layers) and agent orchestration
(end-to-end sequence, LangGraph graphs, checkpoint/resume) diagrams.

> All patient data is synthetic. Nothing in this demo is medical advice.

## Identity and access (who can see what)

1. **Sign-in:** the UI signs in with MSAL (Entra ID, auth code + PKCE, no secrets in the browser) and gets
   an access token for this app's API scope `agents.access`. Only users assigned to the Entra app can sign in.
2. **Every hop validates its own token:** the orchestrator checks signature (Entra JWKS), issuer, audience,
   expiry and scope on every `/api` call. For each A2A call it gets an **On-Behalf-Of** token for that
   agent's own audience, and **each agent validates it again**. A2A calls without a valid token get 401. Agent Cards
   declare this as an OpenID Connect `securitySchemes` entry.
3. **Authorization in code, not in the prompt:** the validated identity is bound to the request
   (`app/auth.py`), and the **EHR MCP server** enforces it: it is the only component that can read
   patient data. The LLM never supplies or sees the identity.
   - **Clinician** role: only patients on their care-team panel (`care_team` table). Other patients don't
     exist for them; searches report how many results were withheld.
   - **Researcher** role: no patient-level records; cohort searches return de-identified aggregates with
     small cells (<5) suppressed.
   - No role: denied.
4. **Audit:** every allow/deny/filter decision is logged (`audit event=... user=<oid> roles=... patient=...`),
   without clinical content.

5. **Agent lockdown:** every agent is its own container app with its own managed identity (least-privilege
   Azure RBAC) and Entra audience. Prompt Shields scan questions, uploads and public-API results;
   untrusted content is spotlighted as data; answers are stripped of images and non-allowlisted links;
   each agent can only call its own public data hosts.

Roles are Entra **app roles** assigned in Terraform (`demo_users` = object id => role, `deployer_role`),
on the UI app and every agent / MCP app registration, so On-Behalf-Of tokens carry the same roles.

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

What gets created: resource group, Log Analytics + App Insights, one user-assigned managed identity per
service, ACR, Key Vault (RBAC), Azure OpenAI (keyless), Azure AI Content Safety (F0, Prompt Shields),
a storage account holding the EHR database (keys disabled; readable only by the MCP server) and uploaded
protocols (orchestrator only), Cosmos DB serverless for LangGraph checkpoints and A2A tasks (one container
per service, keys disabled), a Container
Apps environment with `ca-<prefix>-ui` (external; static files only, every API call needs a token) and five
**internal** apps from one image: `ca-<prefix>-runtime` (orchestrator + API), `ca-<prefix>-agent-ehr`,
`-agent-trials`, `-agent-pophealth` and `ca-<prefix>-mcp-ehr`; plus Entra app registrations (the SPA/API
and one per agent / MCP server, linked by On-Behalf-Of with federated credentials, no secrets).

The EHR database is uploaded from `runtime/data/synthea.db`: run `uv run python scripts/load_synthea.py`
in `runtime/` before the first `terraform apply`.

Before a live demo: `terraform apply -var image_tag=<tag> -var demo_mode=true` keeps one replica
warm (no cold starts). Set it back to `false` afterwards.

## Repo layout

```
runtime/   FastAPI + a2a-sdk + LangGraph runtime (app/agents/*, app/orchestrator.py, app/durable/), Synthea loader, tests
ui/        React 19 + Vite + Tailwind; nginx config that proxies /api with SSE
infra/     Terraform (azurerm, azuread, azapi) + bootstrap/deploy scripts
docs/      ARCHITECTURE.md (diagrams), PLAN.md, SECURITY.md
```
