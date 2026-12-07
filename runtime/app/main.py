"""Agent runtime entry point.

Routes:
  /agents/<slug>/.well-known/agent-card.json   A2A Agent Card (per agent)
  /agents/<slug>/                               A2A JSON-RPC endpoint (per agent)
  /api/chat                                     UI chat -> orchestrator, streamed as SSE
  /api/agents, /api/me, /api/protocols, /api/health
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from typing import Any

from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app import protocols
from app.agents.a2a_server import build_agent_app
from app.agents.ehr import EhrClaimsAgent
from app.agents.pophealth import PopulationHealthAgent
from app.agents.trials import ClinicalTrialAgent
from app.config import get_settings
from app.orchestrator import AGENT_SLUGS, get_orchestrator

settings = get_settings()
logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("runtime")

if os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING"):
    # Traces, requests, dependencies (incl. outbound A2A + public API calls) -> App Insights.
    from azure.monitor.opentelemetry import configure_azure_monitor

    configure_azure_monitor(logger_name="runtime")

# Azure SDK / httpx request logging is very chatty at INFO; it would eat the Log Analytics daily cap.
for noisy in ("azure", "azure.core.pipeline.policies.http_logging_policy", "azure.monitor", "httpx"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

app = FastAPI(title="Healthcare A2A Agent Runtime", version="0.1.0")

AGENTS = {a.slug: a for a in (EhrClaimsAgent(), ClinicalTrialAgent(), PopulationHealthAgent())}
for slug, agent in AGENTS.items():
    sub_app, _card = build_agent_app(agent)
    app.mount(f"/agents/{slug}", sub_app)


# ---------------------------------------------------------------- identity
class User(BaseModel):
    name: str
    id: str | None = None
    authenticated: bool


def current_user(request: Request) -> User:
    """Identity from Azure Container Apps built-in auth (Easy Auth), forwarded by the UI's nginx.

    Easy Auth validates the Entra ID sign-in on the UI app and injects these headers. The runtime
    has internal-only ingress, so only the UI container can reach it.
    """
    name = request.headers.get("x-ms-client-principal-name")
    if name:
        return User(name=name, id=request.headers.get("x-ms-client-principal-id"), authenticated=True)
    principal = request.headers.get("x-ms-client-principal")
    if principal:
        try:
            claims = json.loads(base64.b64decode(principal))
            name = next((c["val"] for c in claims.get("claims", []) if c["typ"] in ("name", "preferred_username")), None)
            if name:
                return User(name=name, authenticated=True)
        except (ValueError, KeyError):
            pass
    if settings.require_auth:
        raise HTTPException(401, "Not signed in")
    return User(name="local developer", authenticated=False)


# --------------------------------------------------------------------- API
@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "llm_provider": settings.effective_llm_provider,
            "ehr_db": settings.synthea_db_path.exists()}


@app.get("/api/me")
async def me(user: User = Depends(current_user)) -> User:
    return user


@app.get("/api/agents")
async def list_agents(_: User = Depends(current_user)) -> list[dict[str, Any]]:
    """Agent Cards as discovered over HTTP by the orchestrator."""
    agents = await get_orchestrator().agents()
    return [{"slug": a.slug, "card": a.card_json} for a in agents.values()]


@app.post("/api/protocols")
async def upload_protocol(file: UploadFile = File(...), _: User = Depends(current_user)) -> dict[str, Any]:
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(400, "Only PDF files are supported")
    try:
        doc = protocols.add_pdf(file.filename, await file.read())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # pypdf raises many error types on malformed files
        raise HTTPException(400, f"Could not read PDF: {exc}") from exc
    return {"doc_id": doc.id, "filename": doc.filename, "pages": doc.pages}


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    target: str = "auto"  # "auto" (orchestrator) or an agent slug
    protocol_doc_id: str | None = None


@app.post("/api/chat")
async def chat(req: ChatRequest, user: User = Depends(current_user)) -> StreamingResponse:
    if req.target != "auto" and req.target not in AGENT_SLUGS:
        raise HTTPException(400, f"Unknown target {req.target}")
    message = req.message
    if req.protocol_doc_id:
        message += f"\n\n(Uploaded protocol document id: {req.protocol_doc_id})"
    log.info("chat user=%s target=%s", user.name, req.target)  # never log prompt bodies

    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    async def emit(event: dict[str, Any]) -> None:
        await queue.put(event)

    async def worker() -> None:
        try:
            answer = await get_orchestrator().run(message, emit, target=req.target)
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
