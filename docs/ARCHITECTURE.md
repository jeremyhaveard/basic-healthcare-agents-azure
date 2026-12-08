# Architecture diagrams

Diagrams for the three views of the system. They are [Mermaid](https://mermaid.js.org) and render on
GitHub and in VS Code. The reasoning behind each control is in [SECURITY.md](SECURITY.md); costs and the
build plan are in [PLAN.md](PLAN.md).

1. [Infrastructure](#1-infrastructure): every Azure resource and what connects to what
2. [Security](#2-security)
   - [2a. Trust boundaries and permissions](#2a-trust-boundaries-and-permissions): which identity can reach what
   - [2b. Identity flow: sign-in and On-Behalf-Of](#2b-identity-flow-sign-in-and-on-behalf-of)
   - [2c. Prompt-injection defences along a request](#2c-prompt-injection-defences-along-a-request)
3. [Agent orchestration](#3-agent-orchestration)
   - [3a. One patient question, end to end](#3a-one-patient-question-end-to-end)
   - [3b. The orchestrator's LangGraph graph](#3b-the-orchestrators-langgraph-graph)
   - [3c. The agents' LangGraph graph](#3c-the-agents-langgraph-graph)
   - [3d. Durable state: checkpoints, restart and resume](#3d-durable-state-checkpoints-restart-and-resume)

Names use the Terraform prefix, for example `ca-<prefix>-runtime`.

---

## 1. Infrastructure

Everything is created by Terraform in `infra/` in one resource group. Only the UI app is reachable from
the internet.

```mermaid
flowchart TB
  user(["👤 Clinician / Researcher (browser)"])

  subgraph entra["Microsoft Entra ID"]
    direction LR
    appUi["App reg: UI + API<br/>scope agents.access<br/>roles Clinician / Researcher"]
    appAgents["App regs: EHR, trials,<br/>pop-health agents"]
    appMcp["App reg: EHR MCP<br/>scope ehr.read"]
    fic["Federated credentials<br/>(no client secrets)"]
  end

  subgraph rg["Resource group rg-&lt;prefix&gt;"]
    subgraph cae["Container Apps environment · Consumption plan · scale to zero"]
      direction LR
      ui["ca-…-ui<br/>React + nginx<br/>🌐 EXTERNAL ingress"]
      orch["ca-…-runtime<br/>Orchestrator + /api<br/>LangGraph"]
      ehr["ca-…-agent-ehr"]
      trials["ca-…-agent-trials"]
      pop["ca-…-agent-pophealth"]
      mcp["ca-…-mcp-ehr<br/>EHR MCP server"]
      ui -- "/api/*" --> orch
      orch -- "A2A" --> ehr
      orch -- "A2A" --> trials
      orch -- "A2A" --> pop
      ehr -- "MCP" --> mcp
    end

    subgraph ai["AI services · keys disabled"]
      direction LR
      oai["Azure OpenAI S0<br/>gpt-5-nano"]
      cs["AI Content Safety F0<br/>Prompt Shields"]
    end

    subgraph data["Data · Entra auth only"]
      direction LR
      st[("Storage account<br/>ehr/synthea.db<br/>protocols/ (7-day lifecycle)")]
      cosmos[("Cosmos DB serverless<br/>agent-state: one container<br/>per service (7-day TTL)")]
      kv["Key Vault (RBAC)<br/>census-api-key"]
    end

    subgraph ops["Platform"]
      direction LR
      acr["Container Registry Basic<br/>images built by ACR Tasks"]
      logs["Log Analytics + App Insights<br/>0.1 GB/day cap"]
      ids["6 user-assigned<br/>managed identities"]
    end
  end

  subgraph ext["Public data APIs · HTTPS allowlist in code"]
    direction LR
    ctg["clinicaltrials.gov"]
    cdc["data.cdc.gov"]
    census["api.census.gov<br/>api.censusreporter.org"]
  end

  tfstate[("Terraform state<br/>(separate storage account)")]

  user -- "MSAL sign-in" --> entra
  user -- "HTTPS + Bearer token" --> ui
  cae -. "token validation, OBO" .-> entra
  cae -- "managed identity<br/>(per-service roles, see 2a)" --> ai
  cae -- "managed identity<br/>(per-service roles, see 2a)" --> data
  cae -. "AcrPull, telemetry" .-> ops
  trials --> ctg
  pop --> cdc
  pop --> census
```

| Resource | SKU / mode | Why this choice | Idle cost |
|---|---|---|---|
| Container Apps (6 apps) | Consumption, min replicas 0 | Pay per request; `demo_mode=true` keeps one replica warm | ~$0 |
| Azure OpenAI | S0, `gpt-5-nano`, low reasoning effort | Cheapest model that handles tool calling | pay per token |
| AI Content Safety | F0 | Free tier, 5,000 records/month | $0 |
| Cosmos DB | NoSQL, serverless | LangGraph checkpoints and A2A tasks; pay per request | ~$0 |
| Storage account | Standard LRS | EHR database blob and protocol uploads | cents |
| Key Vault | Standard, RBAC | One secret (Census API key) | cents |
| Container Registry | Basic | Images built in the cloud with ACR Tasks | ~$5/month |
| Log Analytics + App Insights | 30-day retention, 0.1 GB/day cap | Bounded logging cost | capped |

---

## 2. Security

### 2a. Trust boundaries and permissions

**Trust boundaries.** Only the UI is on the internet. Everything behind it has internal ingress *and*
checks a token issued for itself, so network position alone never grants access.

```mermaid
flowchart LR
  subgraph z0["Internet · untrusted"]
    b(["Browser<br/>user's token only"])
  end
  subgraph z1["Public edge"]
    ui["UI app"]
  end
  subgraph z2["Internal ingress · token for THIS audience required"]
    orch["Orchestrator<br/>aud UI/API"]
    ehr["EHR agent<br/>aud EHR"]
    trials["Trials agent<br/>aud trials"]
    pop["Pop-health agent<br/>aud pop-health"]
    mcp["EHR MCP<br/>aud MCP · ehr.read"]
  end
  subgraph z3["Patient data"]
    db[("synthea.db")]
  end
  b -- "Bearer (aud UI/API)" --> ui --> orch
  orch -- "OBO (aud EHR)" --> ehr
  orch -- "OBO (aud trials)" --> trials
  orch -- "OBO (aud pop-health)" --> pop
  ehr -- "OBO (aud MCP)" --> mcp
  mcp -- "managed identity<br/>Blob Data Reader" --> db
  classDef phi fill:#fde2e2,stroke:#c0392b,color:#000
  class db phi
```

**Permissions per service.** Each container app has its own managed identity (for Azure resources)
and its own app registration (the token audience it accepts). This is everything each one can reach;
anything not listed is denied. 🔴 marks stores holding patient data.

| Service (container app) | Accepts tokens for | Azure OpenAI | Content Safety | Cosmos DB (own container) | Blob Storage | Key Vault | Calls out to |
|---|---|---|---|---|---|---|---|
| UI (`ca-…-ui`) | n/a (static files + `/api` proxy) | ✗ | ✗ | ✗ | ✗ | ✗ | orchestrator only; `/agents/*` → 404 |
| Orchestrator (`ca-…-runtime`) | UI/API app, `agents.access` | OpenAI User | Cognitive Services User | `state-orchestrator` | `protocols/` (Data Contributor) | ✗ | 3 agents, OBO token per agent |
| EHR agent (`ca-…-agent-ehr`) | EHR agent app | OpenAI User | ✗ | `state-ehr` 🔴 | ✗ **cannot open the database** | ✗ | EHR MCP server, OBO token (`ehr.read`) |
| EHR MCP server (`ca-…-mcp-ehr`) | EHR MCP app, `ehr.read` | ✗ **no LLM** | ✗ | ✗ | `ehr/synthea.db` 🔴 (Data **Reader**) | ✗ | nothing (no outbound HTTP client in its code path) |
| Trials agent (`ca-…-agent-trials`) | trials agent app | OpenAI User | Cognitive Services User | `state-trials` | ✗ | ✗ | clinicaltrials.gov only |
| Pop-health agent (`ca-…-agent-pophealth`) | pop-health agent app | OpenAI User | Cognitive Services User | `state-pophealth` | ✗ | `census-api-key` only (Secrets User) | data.cdc.gov, api.census.gov, api.censusreporter.org only |

All apps also have AcrPull on the registry. Cosmos DB roles are the built-in *Data Contributor* scoped to
one container; no service has control-plane rights on Cosmos DB, storage or Key Vault.

What a fully manipulated agent **cannot** do:

| If this is compromised… | It cannot… |
|---|---|
| Trials agent | read patient data, the Census key, other agents' state, or call any host but clinicaltrials.gov |
| Pop-health agent | read patient data or other agents' state; call any host but CDC / Census |
| EHR agent | open the database (it has no storage role) or read other agents' state; its only outbound calls are the MCP server and Azure OpenAI, and it only gets what the MCP server's typed tools return **for the signed-in user** |
| EHR MCP server | call the LLM, the internet or other agents; write to the database (read-only tools, read-only role) |
| Any agent's token | be replayed against another service (wrong audience → 401) |

### 2b. Identity flow: sign-in and On-Behalf-Of

The user's identity travels only as Entra-signed tokens in the `Authorization` header, never in prompts
or A2A message content. Each hop validates its own token and exchanges it for one scoped to the next
service. Credentials for the exchange are the container's managed identity (federated credential), so no
secrets exist.

```mermaid
sequenceDiagram
  autonumber
  actor U as User (browser, MSAL)
  participant E as Microsoft Entra ID
  participant UI as UI app (nginx)
  participant O as Orchestrator
  participant A as EHR agent
  participant M as EHR MCP server

  U->>E: Sign in (auth code + PKCE, MFA per tenant policy)
  E-->>U: Access token · aud = UI/API app · scp agents.access · roles [Clinician]
  U->>UI: POST /api/chat · Authorization: Bearer token₁
  UI->>O: proxy /api (internal)
  Note over O: Validate token₁: signature (JWKS), issuer, audience, expiry, scope.<br/>Bind user to the request (current_user). Never put it in the prompt.
  O->>E: OBO: assertion = token₁, client = MI federated credential, scope = api://ehr-agent/agents.access
  E-->>O: token₂ · aud = EHR agent · same user, same roles
  O->>A: A2A SendStreamingMessage · Bearer token₂
  Note over A: Validate token₂ (own audience). Return auth_context (claims + policy) to the trace.
  A->>E: OBO: assertion = token₂, scope = api://ehr-mcp/ehr.read
  E-->>A: token₃ · aud = EHR MCP · scp ehr.read
  A->>M: MCP tools/call get_patient_summary · Bearer token₃
  Note over M: Validate token₃. Apply rules from the token's claims:<br/>Clinician → own care-team panel only · Researcher → de-identified counts<br/>no role → denied. Audit every decision.
  M-->>A: Allowed data only
  A-->>O: A2A artifact (answer + patient_context data part)
  O-->>UI: SSE events + final answer
  UI-->>U: Answer + live trace
```

Rejected alternatives: putting the user in the prompt (spoofable by injection), unsigned headers such as
`X-User-Id` (forgeable on the network), forwarding the original token everywhere (one audience, so a
leaked token works everywhere), and service identity only (no per-user rules, "confused deputy").

### 2c. Prompt-injection defences along a request

Layers are independent: the identity and data-access controls in 2a hold even if every LLM is fooled.

```mermaid
flowchart LR
  q["User question"] --> s1{"Prompt Shields<br/>user prompt"}
  s1 -- attack --> blocked1["Blocked<br/>no agent runs"]
  s1 -- ok --> o["Orchestrator LLM<br/>system prompt + UNTRUSTED_RULE"]
  pdfu["PDF upload"] --> s2{"Prompt Shields<br/>document"}
  s2 -- attack --> blocked2["Upload rejected"]
  s2 -- ok --> o
  o -- "question + data part" --> v{"Schema check<br/>patient_context only,<br/>known fields, cleaned"}
  v -- invalid --> drop["Dropped + audited 🧱"]
  v -- valid --> ag["Agent LLM"]
  ag -- "tool call" --> t["Tool / public API<br/>egress allowlist"]
  t -- "result" --> s3{"Prompt Shields<br/>tool result<br/>(trials, pop-health)"}
  s3 -- attack --> withheld["Result withheld 🛡️"]
  s3 -- ok --> spot["Spotlighting<br/>&lt;untrusted_data source=…&gt;"]
  spot --> ag
  ag -- "answer" --> san1["Sanitize output 🧹<br/>no images, no raw HTML,<br/>links to allowlisted hosts only"]
  san1 --> o
  o --> san2["Sanitize final answer"] --> uiR["UI renderer<br/>skipHtml, no &lt;img&gt;, safe URLs"]
```

Prompt Shields **fails closed**: if the check itself errors, the content is treated as an attack.

---

## 3. Agent orchestration

### 3a. One patient question, end to end

Example: *"Summarize patient Ashton Crist and find clinical trials and county health data for them."*
The EHR agent runs first; its structured patient context is validated and passed to the other two
agents, which run in parallel.

```mermaid
sequenceDiagram
  autonumber
  participant UI as UI
  participant O as Orchestrator (LangGraph)
  participant DB as Cosmos state-orchestrator
  participant L as Azure OpenAI
  participant E as EHR agent
  participant M as EHR MCP
  participant T as Trials agent
  participant P as Pop-health agent

  UI->>O: /api/chat {message, conversation_id}
  O->>DB: Load conversation thread (user oid + conversation id)
  O-->>UI: durability: N earlier turns
  O->>L: Round 1: which agents? (tools ask_ehr, ask_trials, ask_pophealth)
  L-->>O: ask_ehr("Summarize patient Ashton Crist")
  O->>DB: 💾 checkpoint
  O->>E: A2A message (context_id = conversation)
  E->>L: Choose tools
  E->>M: get_patient_summary (MCP)
  M-->>E: demographics, FIPS, conditions, meds, labs
  E-->>O: answer + data part {type: patient_context, fips, age, conditions…}
  O->>DB: 💾 checkpoint (EHR result saved)
  O->>L: Round 2 (with spotlighted EHR answer)
  L-->>O: ask_trials(…) + ask_pophealth(…)
  par in parallel, both receive the validated patient_context
    O->>T: A2A (+ PDF file part if uploaded)
    T-->>O: matching trials (clinicaltrials.gov)
  and
    O->>P: A2A
    P-->>O: county indicators (CDC PLACES, Census ACS)
  end
  O->>DB: 💾 checkpoint
  O->>L: Round 3: synthesize
  L-->>O: final answer
  O->>DB: 💾 checkpoint (turn added to transcript)
  O-->>UI: answer (sanitized) + trace events
```

What the UI's trace panel shows for each A2A call: the user it ran as, the token used (which OBO
audience), the agent's own token check and access policy, context sent, tools called (and whether via
MCP), access decisions (🔒 denied, 🔎 withheld, 🛡️ de-identified or blocked), state (💾 / ⏯️), and LLM
token usage with the full prompts.

### 3b. The orchestrator's LangGraph graph

`app/orchestrator.py`. Three entry paths: a direct call when the user picks an agent in the UI, keyword
routing when no LLM is configured (mock mode), and LLM tool-calling otherwise.

```mermaid
stateDiagram-v2
  direction LR
  [*] --> direct: target = one agent
  [*] --> mock_route: no LLM (mock)
  [*] --> llm: LLM configured

  direct --> call_agents
  mock_route --> call_agents: EHR first,<br/>others as follow-ups

  llm --> call_agents: tool calls (ask_*)
  llm --> finish: no tool calls → answer

  call_agents --> call_agents: mock follow-ups<br/>(with patient context)
  call_agents --> llm: llm mode, rounds < 4
  call_agents --> summarize: llm mode, 4 rounds used
  call_agents --> compose: mock mode
  call_agents --> finish: direct mode

  compose --> finish
  summarize --> finish
  finish --> [*]: sanitize answer,<br/>append to transcript
```

State (checkpointed after every node): `question`, `target`, `conversation_id`, `mode`, `transcript`
(finished turns), `messages` (this run's LLM messages), `pending` / `followups` (agent calls to make),
`results`, `patient_context` (kept across turns), `rounds`, `answer`.

### 3c. The agents' LangGraph graph

`app/agents/graph.py`, shared by all three agents. Tools run through `HealthAgent.call_tool`, which
applies the access-policy messages, Prompt Shields on tool results and result spotlighting.

```mermaid
stateDiagram-v2
  direction LR
  [*] --> llm: LLM configured
  [*] --> mock_plan: no LLM

  llm --> tools: tool calls
  llm --> finish: answer
  tools --> llm: rounds < 6
  tools --> summarize: 6 rounds used
  summarize --> finish

  mock_plan --> mock_tools
  mock_tools --> mock_answer
  mock_answer --> finish

  finish --> [*]: append Q/A to transcript
```

The A2A executor (`app/agents/a2a_server.py`) wraps each run: it validates the caller's token,
schema-checks incoming data parts, stores PDF file parts, binds the user for the tools, runs the graph on
thread `<agent>:<hash(user oid, A2A context id)>`, sanitizes the answer and returns it as an artifact
(text plus an optional data part). A2A tasks go to the same store, partitioned by the caller's object id.

### 3d. Durable state: checkpoints, restart and resume

```mermaid
sequenceDiagram
  autonumber
  participant UI as UI (conversation id in localStorage)
  participant O as Orchestrator container
  participant C as Cosmos DB state-orchestrator

  UI->>O: Q1 "Summarize patient Ashton Crist and find trials"
  O->>C: 💾 after llm · 💾 after call_agents (EHR done)
  Note over O: Container stops (scale-in, deploy, crash)<br/>before the trials call finishes
  UI->>O: (reload) GET /api/conversations/{id}
  O->>C: Load latest checkpoint for (user, conversation)
  O-->>UI: turns + interrupted {question, next: call_agents}
  Note over UI: Shows ⏯️ Resume button
  UI->>O: Resume (same question)
  O->>C: Continue from last checkpoint (input = None)
  Note over O: EHR result reused, not called again.<br/>Only the trials call runs.
  O->>C: 💾 … 💾 finish
  O-->>UI: Answer · trace: "Resumed from checkpoint"
  UI->>O: Q2 "Which of those trials is closest?"
  Note over O: Follow-up sees earlier turns<br/>and the saved patient context
```

Checkpoint documents (`app/durable/checkpointer.py`), one Cosmos partition per thread:

```mermaid
erDiagram
  THREAD ||--o{ CHECKPOINT : "pk = thread id"
  CHECKPOINT ||--o{ PENDING_WRITE : "writes of the next step"
  CHECKPOINT {
    string id "cp|ns|checkpoint_id"
    string partition_key "orchestrator:hash(oid, conversation)"
    string checkpoint_id "uuid6, time-ordered"
    string parent_id "previous checkpoint"
    blob checkpoint "serialized state (msgpack, base64)"
    blob metadata "step, source"
  }
  PENDING_WRITE {
    string id "w|ns|checkpoint_id|task|idx"
    string task_id
    string channel
    blob value
  }
  TASK {
    string id "task|task_id"
    string partition_key "owner:oid"
    string context_id
    string state
    json task "A2A Task"
  }
```

Rules: tokens are never stored; the thread key includes the user's object id from the validated token;
each service writes only to its own container; items expire after `state_ttl_days` (default 7);
`DELETE /api/conversations/{id}` removes the orchestrator's copy immediately.
