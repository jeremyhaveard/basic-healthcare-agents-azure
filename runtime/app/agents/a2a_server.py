"""Expose a HealthAgent as an A2A server: Agent Card + JSON-RPC endpoint (with streaming)."""

from __future__ import annotations

import json
import logging

from fastapi import FastAPI
from google.protobuf.json_format import MessageToDict

from a2a.helpers.proto_helpers import new_data_part, new_task_from_user_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events.event_queue_v2 import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import add_a2a_routes_to_fastapi, create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentProvider, AgentSkill, TaskState
from a2a.utils.constants import TransportProtocol

from app.agents.base import HealthAgent
from app.config import get_settings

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


class HealthAgentExecutor(AgentExecutor):
    def __init__(self, agent: HealthAgent) -> None:
        self.agent = agent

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

        query = context.get_user_input()
        data = message_data(context.message)
        try:
            result = await self.agent.run(query, emit, data, trace)
        except Exception as exc:
            log.exception("%s failed", self.agent.slug)
            await updater.failed(updater.new_agent_message([new_text_part(f"Agent error: {exc}")]))
            return

        parts = [new_text_part(result.text, media_type="text/markdown")]
        if result.data:
            parts.append(new_data_part(json.loads(json.dumps(result.data, default=str))))
        await updater.add_artifact(parts, name=f"{self.agent.slug}-answer", last_chunk=True)
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task
        if task:
            await TaskUpdater(event_queue, task.id, task.context_id).cancel()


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
        default_input_modes=["text/plain", "application/json"],
        default_output_modes=["text/markdown", "application/json"],
        skills=[
            AgentSkill(id=s.id, name=s.name, description=s.description, examples=s.examples, tags=s.tags)
            for s in agent.skills
        ],
    )


def build_agent_app(agent: HealthAgent) -> tuple[FastAPI, AgentCard]:
    """A FastAPI sub-app serving one agent; mount it at /agents/<slug>."""
    card = build_agent_card(agent)
    handler = DefaultRequestHandler(
        agent_executor=HealthAgentExecutor(agent),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )
    sub = FastAPI(title=agent.name, docs_url="/docs", openapi_url="/openapi.json")
    add_a2a_routes_to_fastapi(
        sub,
        agent_card_routes=create_agent_card_routes(card),
        jsonrpc_routes=create_jsonrpc_routes(handler, rpc_url="/"),
    )
    return sub, card
