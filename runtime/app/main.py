"""Agent runtime entry point.

Routes:
  /agents/<slug>/.well-known/agent-card.json   A2A Agent Card (per agent, public)
  /agents/<slug>/                               A2A JSON-RPC endpoint (per agent, Entra bearer token)
  /api/chat                                     UI chat -> orchestrator, streamed as SSE
  /api/agents, /api/me, /api/protocols          Entra bearer token required
  /api/health, /api/auth-config                 public
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
import logging
import os
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app import protocols
from app.auth import AuthError, UserContext, audit, authenticate, current_user
from app.agents.a2a_server import BearerAuthMiddleware, build_agent_app
from app.agents.ehr import EhrClaimsAgent
from app.agents.pophealth import PopulationHealthAgent
from app.agents.trials import ClinicalTrialAgent
from app.config import get_settings
from app.orchestrator import AGENT_SLUGS, current_protocol, get_orchestrator
from app.security.sanitize import sanitize_output
from app.security.shields import shield

settings = get_settings()
logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("runtime")

if os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING"):
    # Traces, requests, dependencies (incl. outbound A2A + public API calls) -> App Insights.
    from azure.monitor.opentelemetry import configure_azure_monitor

    configure_azure_monitor(logger_name="runtime")

# Azure SDK / httpx request logging is very chatty at INFO; it would eat the Log Analytics daily cap.
for noisy in ("azure", "azure.core.pipeline.policies.http_logging_policy", "azure.monitor", "httpx", "httpx2",
              "mcp.server.streamable_http_manager", "mcp.client.streamable_http"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

# ------------------------------------------------------------- topology
# One image, several roles. In Azure each role is its own container app with its own managed identity
# and Entra audience, so an agent process only contains (and can only reach) what it needs.
ROLE = settings.service_role
SERVE_API = ROLE in ("all", "orchestrator")
SERVE_MCP_EHR = ROLE in ("all", "mcp:ehr")
AGENT_CLASSES = {"ehr": EhrClaimsAgent, "trials": ClinicalTrialAgent, "pophealth": PopulationHealthAgent}
SERVED_AGENTS = list(AGENT_CLASSES) if ROLE == "all" else [ROLE.split(":", 1)[1]] if ROLE.startswith("agent:") else []


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if SERVE_MCP_EHR:
        from app.mcp_servers import ehr as mcp_ehr

        async with mcp_ehr.lifespan():
            yield
    else:
        yield


app = FastAPI(title=f"Healthcare A2A Runtime ({ROLE})", version="0.2.0", lifespan=lifespan,
              docs_url="/docs" if ROLE == "all" else None, redoc_url=None)

AGENTS = {slug: AGENT_CLASSES[slug]() for slug in SERVED_AGENTS}
for slug, agent in AGENTS.items():
    sub_app, _card = build_agent_app(agent)
    app.mount(f"/agents/{slug}", sub_app)

if SERVE_MCP_EHR:
    from app.mcp_servers import ehr as mcp_ehr

    # Streamable HTTP MCP endpoint; every call needs an Entra token for the MCP server's own audience.
    app.mount("/mcp/ehr", BearerAuthMiddleware(mcp_ehr.build_app(), slug="ehr-mcp"))

api = APIRouter()


# ---------------------------------------------------------------- identity
async def get_user(request: Request) -> UserContext:
    """Validates the Entra ID bearer token (sent by the UI via MSAL) and binds the user to this request."""
    try:
        user = await authenticate(request.headers.get("authorization"))
    except AuthError as exc:
        audit("api_denied", path=request.url.path, reason=str(exc).replace(" ", "_")[:80])
        raise HTTPException(401, str(exc), headers={"WWW-Authenticate": "Bearer"}) from exc
    current_user.set(user)
    return user


# --------------------------------------------------------------------- API
@app.get("/api/health")
async def health() -> dict[str, Any]:
    out: dict[str, Any] = {"status": "ok", "role": ROLE, "llm_provider": settings.effective_llm_provider}
    if SERVE_MCP_EHR:
        out["ehr_db"] = settings.synthea_db_path.exists()
    return out


@api.get("/api/auth-config")
async def auth_config() -> dict[str, Any]:
    """Public: what the browser needs to sign in with MSAL (no secrets)."""
    tenant, client = settings.entra_tenant_id, settings.entra_client_id
    return {"enabled": bool(tenant and client), "tenant_id": tenant, "client_id": client,
            "scopes": [f"api://{client}/{settings.required_scope}"] if client else []}


@api.get("/api/me")
async def me(user: UserContext = Depends(get_user)) -> dict[str, Any]:
    return user.public_claims()


@api.get("/api/agents")
async def list_agents(_: UserContext = Depends(get_user)) -> list[dict[str, Any]]:
    """Agent Cards as discovered over HTTP by the orchestrator."""
    agents = await get_orchestrator().agents()
    return [{"slug": a.slug, "card": a.card_json} for a in agents.values()]


@api.post("/api/protocols")
async def upload_protocol(file: UploadFile = File(...), _: UserContext = Depends(get_user)) -> dict[str, Any]:
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(400, "Only PDF files are supported")
    try:
        doc = protocols.add_pdf(file.filename, await file.read())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # pypdf raises many error types on malformed files
        raise HTTPException(400, f"Could not read PDF: {exc}") from exc
    # Uploaded documents are a classic indirect prompt-injection vector: scan before any LLM sees them.
    verdict = await shield(documents=[doc.text[i:i + 10_000] for i in range(0, min(len(doc.text), 50_000), 10_000)])
    if verdict.attack:
        protocols.remove(doc.id)
        audit("upload_blocked", reason="prompt_shield")
        raise HTTPException(400, "This PDF was blocked: Prompt Shields flagged content that looks like "
                                 "instructions aimed at the AI (possible prompt injection).")
    return {"doc_id": doc.id, "filename": doc.filename, "pages": doc.pages,
            "prompt_shield": "passed" if verdict.checked else verdict.note}


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    target: str = "auto"  # "auto" (orchestrator) or an agent slug
    protocol_doc_id: str | None = None


@api.post("/api/chat")
async def chat(req: ChatRequest, user: UserContext = Depends(get_user)) -> StreamingResponse:
    if req.target != "auto" and req.target not in AGENT_SLUGS:
        raise HTTPException(400, f"Unknown target {req.target}")
    message = req.message
    if req.protocol_doc_id:
        message += f"\n\n(Uploaded protocol document id: {req.protocol_doc_id})"
    audit("chat", target=req.target)  # never log prompt bodies

    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    async def emit(event: dict[str, Any]) -> None:
        await queue.put(event)

    async def worker() -> None:
        current_user.set(user)  # the streaming task may run outside the request's context
        current_protocol.set(req.protocol_doc_id)
        await emit({"type": "auth", "user": user.public_claims(),
                    "detail": ("Entra ID access token validated by the runtime (signature, issuer, audience, "
                               "expiry, scope) and forwarded as a bearer token on every A2A call")
                              if user.token else "Local development identity (sign-in not configured)"})
        try:
            verdict = await shield(user_prompt=req.message)
            await emit({"type": "shield", "checked": verdict.checked, "attack": verdict.attack,
                        "detail": "Prompt Shields: no jailbreak attempt detected in the question" if verdict.checked
                                  and not verdict.attack else verdict.note or "Prompt Shields: jailbreak attempt detected"})
            if verdict.attack:
                audit("chat_blocked", reason="prompt_shield")
                await emit({"type": "answer", "text": "This request was blocked: it looks like an attempt to "
                                                      "override the assistant's instructions."})
                return
            answer = await get_orchestrator().run(message, emit, target=req.target)
            answer, removed = sanitize_output(answer)
            if removed:
                audit("output_sanitized", agent="orchestrator", removed=removed)
            await emit({"type": "answer", "text": answer})
        except Exception as exc:
            log.exception("chat failed")
            await emit({"type": "error", "message": str(exc)})
        finally:
            await queue.put(None)

    async def stream():
        task = asyncio.create_task(worker())
        try:
            while (event := await queue.get()) is not None:
                yield f"data: {json.dumps(event, default=str)}\n\n"
            yield 'data: {"type": "done"}\n\n'
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


if SERVE_API:
    app.include_router(api)
