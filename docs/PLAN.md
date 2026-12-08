# Healthcare A2A Agent Demo on Azure â€” Build Plan

**Goals:** a real demo (Entra sign-in), standard Azure architecture, as cheap as possible, deployed with Terraform.

## 1. Architecture

```
 User â”€â”€â–º Entra ID sign-in (MSAL in the SPA; bearer token validated by runtime and every A2A agent)
            â”‚
 â”Œâ”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â–¼â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”  /api (proxy)  â”Œâ”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”
 â”‚ ca-ui  (external)       â”œâ”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â–ºâ”‚ ca-runtime  (INTERNAL ingress only)       â”‚
 â”‚ React+Vite â†’ nginx      â”‚   SSE stream   â”‚ FastAPI + a2a-sdk                         â”‚
 â”‚ chat Â· agents Â· trace   â”‚                â”‚  Orchestrator (A2A client + LLM router)   â”‚
 â””â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”˜                â”‚   â”œâ”€A2Aâ”€â–º /agents/trials     Clinical Trialâ”‚
                                            â”‚   â”œâ”€A2Aâ”€â–º /agents/pophealth  Census + CDC  â”‚
                                            â”‚   â””â”€A2Aâ”€â–º /agents/ehr        EHR + Claims  â”‚
                                            â”‚  Synthea SQLite baked into the image      â”‚
                                            â””â”€â”€â”€â”€â”€â”€â”¬â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”¬â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”˜
                                   managed identityâ”‚                      â”‚ HTTPS
                          Azure OpenAI Â· Key Vault â”‚       ClinicalTrials.gov Â· Census API Â· data.cdc.gov
                          Log Analytics / App Insights
```

- Each agent is a **separate A2A server** with its own Agent Card at
  `/agents/<name>/.well-known/agent-card.json`. The orchestrator talks to them over real A2A HTTP,
  so any agent can later move to its own Container App by changing a URL.
- Only the UI is exposed to the internet. The runtime has internal ingress, and nginx forwards the
  `X-MS-CLIENT-PRINCIPAL` header so the runtime knows who the user is (for audit logs).

## 2. Agents

| Agent | Skills | Data | Tools |
|---|---|---|---|
| **Clinical Trial Protocol** | find trials, summarize protocol, explain eligibility, patient-to-trial match | ClinicalTrials.gov API v2 (public, no key) + uploaded protocol PDFs | `search_trials`, `get_trial`, `parse_protocol`, `extract_eligibility` |
| **Census & CDC** | demographics, disease prevalence, social determinants of health by county/state | Census ACS 5-yr API (requires a free key; falls back to keyless Census Reporter) + CDC PLACES (data.cdc.gov Socrata, no key) | `get_demographics(fips)`, `get_cdc_places(fips, measure)`, `compare_regions` |
| **EHR & Claims** | patient summary, conditions/meds/encounters, claims and costs | **Synthea synthetic data** (see below), SQLite, read-only | `find_patients`, `get_patient`, `list_conditions`, `list_medications`, `list_encounters`, `get_claims`, `summarize_costs` |

### EHR demo data (verified)
- CSV (used): `https://synthetichealth.github.io/synthea-sample-data/downloads/latest/synthea_sample_data_csv_latest.zip`
  (about 9 MB; **112 patients**, 14k claims; includes `patients`, `conditions`, `medications`, `encounters`,
  `observations`, `procedures`, `claims`, `claims_transactions`, `payers`, `payer_transitions`, `providers`, `organizations`)
- FHIR R4 (optional, for later): `.../synthea_sample_data_fhir_latest.zip` (about 39 MB)
- The patients are in **Massachusetts counties with FIPS codes**. That gives a natural join key for the
  Census & CDC agent: an EHR patient leads to their county, and the county leads to its population health data.
- The Docker build downloads the CSVs and loads them into SQLite. `claims_transactions` (63 MB) is
  trimmed or aggregated at load time to keep the image small. Nothing is committed to git.

### Demo scenario
> "Summarize patient *X*'s diabetes history and costs, find recruiting trials they might qualify for,
> and compare diabetes prevalence in their county to the Massachusetts average."

The flow is EHR, then Trials and Census & CDC in parallel, then the orchestrator combines the results.
The UI trace panel shows every A2A call.

## 3. Cheap but standard Azure

| Resource | SKU / setting | Approx. cost |
|---|---|---|
| Resource group, Container Apps Environment | Consumption (workload profile), no VNet | $0 |
| `ca-ui`, `ca-runtime` | 0.25 vCPU / 0.5 Gi, **min replicas 0** (scale to zero) | about $0 within the monthly free grant |
| Azure Container Registry | Basic | about $5/mo |
| Azure OpenAI | `gpt-5-nano` (cheapest current GA tool-calling model), reasoning effort `low`, GlobalStandard pay-per-token; model is a variable | well under $0.01 per question |
| Key Vault | Standard (Census API key) | about $0 |
| Log Analytics + App Insights | pay-as-you-go, 30-day retention, daily cap 0.5 GB | about $0â€“2 |
| User-assigned managed identity | AcrPull, Key Vault Secrets User, Cognitive Services OpenAI User | $0 |
| Entra app registration | `azuread` provider; "assignment required" so only invited users can sign in | $0 |
| Terraform state | Storage account (LRS) + blob container | cents |

**Total: about $5â€“10/month idle.** Scale-to-zero means a cold start of about 10â€“20 s. Before a live
demo, set `min_replicas = 1` with `terraform apply -var demo_mode=true`.

## 4. Repo layout

```
ui/                 React 18 + Vite + TS + Tailwind, nginx.conf.template, Dockerfile
runtime/
  app/main.py       FastAPI: mounts A2A apps + /api/chat (SSE) + /api/agents
  app/orchestrator/ agent discovery (Agent Cards), LLM router, A2A client, synthesis
  app/agents/common LLM client (Azure OpenAI via managed identity), tool loop, base executor
  app/agents/{trials,pophealth,ehr}/  agent_card.py, executor.py, tools.py
  scripts/load_synthea.py
  Dockerfile, pyproject.toml
infra/              Terraform: providers, backend, rg, acr, law/appi, kv, openai, identity,
                    entra app reg, cae, container apps, outputs, variables, terraform.tfvars.example
docker-compose.yml  local dev (no sign-in locally; developer identity with DEV_USER_ROLES)
.github/workflows/  build â†’ push ACR â†’ terraform apply (OIDC federated credential, no secrets)
```

## 5. Phases

| # | Phase | Deliverable | Est. |
|---|---|---|---|
| 0 | Scaffolding | monorepo, compose, health checks, `.env.example` | 0.5 d |
| 1 | Runtime core + Trials agent | base executor, LLM tool loop, A2A server, ClinicalTrials.gov tools, test client | 1.5 d |
| 2 | EHR & Claims + Census & CDC agents | Synthea loader â†’ SQLite, query tools; ACS + PLACES tools | 2 d |
| 3 | Orchestrator | Agent Card discovery, routing, parallel calls, SSE event stream of A2A task states | 1.5 d |
| 4 | React UI | streaming chat, agent picker (Auto/direct), Agent Card directory, A2A trace panel, PDF upload, disclaimer banner | 2 d |
| 5 | Terraform + Azure | all resources above, Entra auth, managed identity, first deploy | 1.5 d |
| 6 | CI/CD + polish | GitHub Actions (OIDC), eval prompts, demo script, README | 1 d |

## 6. Guardrails
- Synthetic data only. The EHR agent never calls the internet, and its database is read-only.
- A banner on every page: "Synthetic data â€” not medical advice."
- No API keys in code. Azure OpenAI uses managed identity. The Census key lives in Key Vault and is
  referenced as a Container App secret.
- App Insights logs the signed-in user's name and the agents called, never prompt bodies.
