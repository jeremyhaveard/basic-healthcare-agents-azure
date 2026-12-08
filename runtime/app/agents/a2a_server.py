"""Expose a HealthAgent as an A2A server: Agent Card + JSON-RPC endpoint (with streaming)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict

from fastapi import FastAPI
from google.protobuf.json_format import MessageToDict
from starlette.requests import Request
from starlette.responses import JSONResponse

from a2a.helpers.proto_helpers import new_data_part, new_task_from_user_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events.event_queue_v2 import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.auth.user import User as A2AUser
from a2a.server.context import ServerCallContext
from a2a.server.routes import add_a2a_routes_to_fastapi, create_agent_card_routes, create_jsonrpc_routes
from a2a.server.routes.common import DefaultServerCallContextBuilder
from a2a.server.tasks import TaskUpdater
from a2a.types import (AgentCapabilities, AgentCard, AgentInterface, AgentProvider, AgentSkill,
                       OpenIdConnectSecurityScheme, SecurityRequirement,
                       SecurityScheme, StringList, TaskState)
from a2a.utils.constants import TransportProtocol

from app.agents.base import HealthAgent
from app import protocols
from app.auth import AuthError, UserContext, audit, authenticate, current_user
from app.config import get_settings
from app.durable import get_task_store, thread_id as make_thread_id
from app.security.sanitize import sanitize_output
from app.security.schemas import validate_agent_data

log = logging.getLogger(__name__)

LLM_TRACE_TYPE = "llm_trace"  # data-part marker for LLM call traces inside status updates


def message_data(message) -> dict | None:
    """Merge all A2A data parts of a message into one dict (structured context from the caller)."""
    merged: dict = {}
    for part in message.parts if message else []:
        if part.HasField("data"):
            value = MessageToDict(part.data)
            if isinstance(value, dict):
                merged.update(value)
    return merged or None


# ------------------------------------------------------------------ auth
class EntraUser(A2AUser):
    """Adapts our validated UserContext to the A2A SDK's User interface."""

    def __init__(self, ctx: UserContext) -> None:
        self.ctx = ctx

    @property
    def is_authenticated(self) -> bool:
        return self.ctx.authenticated

    @property
    def user_name(self) -> str:
        return self.ctx.name


class EntraContextBuilder(DefaultServerCallContextBuilder):
    """Puts the identity validated by ``BearerAuthMiddleware`` into the A2A ServerCallContext."""

    def build(self, request: Request) -> ServerCallContext:
        context = super().build(request)
        # Keep headers (the SDK reads A2A-Version etc.) but drop the raw bearer token.
        context.state.get("headers", {}).pop("authorization", None)
        ctx = request.scope.get("entra_user")
        if ctx is not None:
            context.user = EntraUser(ctx)
        return context


class BearerAuthMiddleware:
    """ASGI middleware for an agent sub-app: every A2A call needs a valid Entra bearer token.

    The Agent Card stays public (discovery); it declares the security scheme callers must use.
    """

    def __init__(self, app, slug: str) -> None:
        self.app, self.slug = app, slug

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"].endswith("/.well-known/agent-card.json"):
            return await self.app(scope, receive, send)
        auth = next((v.decode() for k, v in scope["headers"] if k == b"authorization"), None)
        try:
            scope["entra_user"] = await authenticate(auth)
        except AuthError as exc:
            audit("a2a_denied", agent=self.slug, reason=str(exc).replace(" ", "_")[:80])
            response = JSONResponse({"error": "unauthorized", "detail": str(exc)}, status_code=401,
                                    headers={"WWW-Authenticate": 'Bearer realm="a2a"'})
            return await response(scope, receive, send)
        return await self.app(scope, receive, send)


def _file_parts(message) -> list:
    """Stores PDF file parts (uploaded protocols forwarded by the orchestrator) in this agent's store."""
    docs = []
    for part in message.parts if message else []:
        if part.raw and part.media_type == "application/pdf":
            doc_id = MessageToDict(part.metadata).get("doc_id") if part.HasField("metadata") else None
            try:
                docs.append(protocols.add_pdf(part.filename or "protocol.pdf", part.raw, doc_id=doc_id))
            except Exception as exc:  # malformed PDF: ignore the part, the agent reports it can't find it
                log.warning("bad PDF part: %s", exc)
    return docs


class HealthAgentExecutor(AgentExecutor):
    def __init__(self, agent: HealthAgent) -> None:
        self.agent = agent
        # One run at a time per conversation thread (the orchestrator may ask the same agent twice at once).
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()

        async def emit(text: str) -> None:
            await updater.update_status(
                TaskState.TASK_STATE_WORKING,
                message=updater.new_agent_message([new_text_part(text)]),
            )

        async def trace(event: dict) -> None:
            # LLM request/response travels back to the caller as a "working" status update
            # carrying a data part, so the orchestrator (and the UI) can show it.
            await updater.update_status(
                TaskState.TASK_STATE_WORKING,
                message=updater.new_agent_message([
                    new_text_part(f"LLM call ({event.get('step', '')})"),
                    new_data_part({"type": LLM_TRACE_TYPE, **json.loads(json.dumps(event, default=str))}),
                ]),
            )

        user = context.call_context.user if context.call_context else None
        if not isinstance(user, EntraUser):
            await updater.failed(updater.new_agent_message([new_text_part("Unauthenticated request")]))
            return
        # Identity for the tools of this run: enforced in code, never passed through the LLM.
        token = current_user.set(user.ctx)
        claims = user.ctx.public_claims()
        await updater.update_status(
            TaskState.TASK_STATE_WORKING,
            message=updater.new_agent_message([
                new_text_part(f"Authenticated {user.ctx.name} (roles: {', '.join(user.ctx.roles) or 'none'})"),
                new_data_part({"type": "auth_context", **claims,
                               "policy": self.agent.access_policy(user.ctx),
                               "validated": f"signature (Entra JWKS), issuer, audience (this agent's own app "
                                            f"registration), expiry, scope {get_settings().required_scope}"
                               if user.ctx.token else "nothing: no token (local development, REQUIRE_AUTH=false)"}),
            ]),
        )
        audit("a2a_task", agent=self.agent.slug, task=task.id)

        query = context.get_user_input()
        # Data from another agent is untrusted input: only schema-valid, known fields get through.
        data, problem = validate_agent_data(message_data(context.message))
        if problem:
            audit("a2a_data_rejected", agent=self.agent.slug, reason=problem.replace(" ", "_")[:80])
            await emit(f"🧱 incoming data part: {problem}")
        for doc in _file_parts(context.message):
            await emit(f"📎 received protocol document '{doc.filename}' ({doc.pages} pages) as an A2A file part")
        # The agent's LangGraph thread: this user's A2A context (conversation). The user part comes from the
        # validated token, so a caller can't reach another user's thread by reusing a context id.
        thread = make_thread_id(user.ctx.oid, task.context_id, self.agent.slug) if _valid_context(task.context_id)             else None
        try:
            async with self._locks[thread or task.id]:
                result = await self.agent.run(query, emit, data, trace, thread_id=thread)
        except Exception as exc:
            log.exception("%s failed", self.agent.slug)
            await updater.failed(updater.new_agent_message([new_text_part(f"Agent error: {exc}")]))
            return
        finally:
            current_user.reset(token)

        text, removed = sanitize_output(result.text)
        if removed:
            audit("output_sanitized", agent=self.agent.slug, removed=removed)
            await emit(f"🧹 removed {removed} image(s)/link(s) to non-allowlisted hosts from the answer")
        parts = [new_text_part(text, media_type="text/markdown")]
        if result.data:
            parts.append(new_data_part(json.loads(json.dumps(result.data, default=str))))
        await updater.add_artifact(parts, name=f"{self.agent.slug}-answer", last_chunk=True)
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task
        if task:
            await TaskUpdater(event_queue, task.id, task.context_id).cancel()


def _valid_context(context_id: str) -> bool:
    from app.durable import CONVERSATION_ID

    return bool(CONVERSATION_ID.match(context_id or ""))


def build_agent_card(agent: HealthAgent) -> AgentCard:
    base = get_settings().a2a_base_url.rstrip("/")
    return AgentCard(
        name=agent.name,
        description=agent.description,
        version="0.1.0",
        provider=AgentProvider(organization="Healthcare A2A Demo", url=base),
        supported_interfaces=[
            AgentInterface(
                url=f"{base}/agents/{agent.slug}/",
                protocol_binding=TransportProtocol.JSONRPC.value,
                protocol_version="1.0",
            )
        ],
        capabilities=AgentCapabilities(streaming=True, push_notifications=False),
        # Callers must send an Entra ID access token (Authorization: Bearer) with the agents.access scope.
        security_schemes=_security_schemes(),
        security_requirements=[SecurityRequirement(schemes={"entra": StringList(list=["agents.access"])})],
        default_input_modes=["text/plain", "application/json"],
        default_output_modes=["text/markdown", "application/json"],
        skills=[
            AgentSkill(id=s.id, name=s.name, description=s.description, examples=s.examples, tags=s.tags)
            for s in agent.skills
        ],
    )


def _security_schemes() -> dict[str, SecurityScheme]:
    tenant = get_settings().entra_tenant_id or "<tenant-id>"
    return {"entra": SecurityScheme(open_id_connect_security_scheme=OpenIdConnectSecurityScheme(
        description="Microsoft Entra ID. Send 'Authorization: Bearer <access token>' for this app's "
                    "agents.access scope; the token's roles claim drives data access.",
        open_id_connect_url=f"https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration",
    ))}


def build_agent_app(agent: HealthAgent) -> tuple[FastAPI, AgentCard]:
    """A FastAPI sub-app serving one agent; mount it at /agents/<slug>."""
    card = build_agent_card(agent)
    handler = DefaultRequestHandler(
        agent_executor=HealthAgentExecutor(agent),
        task_store=get_task_store(),  # Cosmos DB in Azure: tasks survive restarts and scale-to-zero
        agent_card=card,
    )
    sub = FastAPI(title=agent.name, docs_url="/docs", openapi_url="/openapi.json")
    add_a2a_routes_to_fastapi(
        sub,
        agent_card_routes=create_agent_card_routes(card),
        jsonrpc_routes=create_jsonrpc_routes(handler, rpc_url="/", context_builder=EntraContextBuilder()),
    )
    sub.add_middleware(BearerAuthMiddleware, slug=agent.slug)
    return sub, card
