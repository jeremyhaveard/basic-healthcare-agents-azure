"""Orchestrator: discovers agents via their Agent Cards and calls them over A2A.

It plans which agents to call (LLM tool-calling, or keyword rules in mock
mode), runs EHR first when patient context is needed, fans out to the other
agents in parallel with that context attached as an A2A data part, and
synthesizes the final answer. Every A2A request and streamed event is
reported through ``emit`` so the UI can show a live protocol trace.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import httpx
from google.protobuf.json_format import MessageToDict

from a2a.client import ClientCallContext, ClientConfig, ClientFactory
from a2a.client.card_resolver import parse_agent_card
from a2a.helpers.proto_helpers import new_data_part, new_raw_part, new_text_part
from a2a.types import AgentCard, Message, Role, SendMessageRequest
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH

from app.agents.a2a_server import LLM_TRACE_TYPE
from app import protocols
from app.auth import current_user
from app.obo import token_for
from app.security.sanitize import UNTRUSTED_RULE, spotlight
from app.security.schemas import validate_agent_data
from app.config import get_settings
from app.llm import get_llm

log = logging.getLogger(__name__)

AGENT_SLUGS = ["ehr", "trials", "pophealth"]
Emit = Callable[[dict[str, Any]], Awaitable[None]]
# Uploaded protocol document id for the current chat request (sent to the trials agent as a file part).
current_protocol: ContextVar[str | None] = ContextVar("current_protocol", default=None)

ORCHESTRATOR_PROMPT = """You are the orchestrator of a healthcare multi-agent demo. You do not answer
from your own knowledge: you delegate to specialist agents (tools) and then synthesize their answers.

Guidelines:
- If the question is about a specific patient, call the EHR agent FIRST, then pass the relevant facts
  (age, sex, conditions, county, FIPS) in your questions to the other agents.
- Call independent agents in parallel (multiple tool calls in one turn).
- Ask each agent a focused, self-contained question.
- Final answer: concise markdown with a short section per topic, keeping key numbers, tables and
  NCT links from the agents. Note that patient data is synthetic and this is not medical advice."""


@dataclass
class AgentCallResult:
    slug: str
    text: str = ""
    data: dict[str, Any] | None = None
    state: str = ""
    task_id: str = ""


@dataclass
class RegisteredAgent:
    slug: str
    card: AgentCard
    card_json: dict[str, Any]
    client: Any = field(default=None, repr=False)


class Orchestrator:
    def __init__(self) -> None:
        self._agents: dict[str, RegisteredAgent] = {}
        self._lock = asyncio.Lock()
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(120, connect=10))

    # ----------------------------------------------------------- discovery
    async def agents(self) -> dict[str, RegisteredAgent]:
        """Lazily fetch each agent's Agent Card over HTTP and build an A2A client from it."""
        async with self._lock:
            if len(self._agents) == len(AGENT_SLUGS):
                return self._agents
            s = get_settings()
            factory = ClientFactory(ClientConfig(streaming=True, httpx_client=self._http))
            for slug in AGENT_SLUGS:
                if slug in self._agents:
                    continue
                # Each agent is its own container app in Azure; locally they share one process.
                base = s.agent_urls.get(slug, s.a2a_base_url).rstrip("/")
                url = f"{base}/agents/{slug}{AGENT_CARD_WELL_KNOWN_PATH}"
                resp = await self._http.get(url)
                resp.raise_for_status()
                card_json = resp.json()
                card = parse_agent_card(card_json)
                self._agents[slug] = RegisteredAgent(slug, card, card_json, factory.create(card))
                log.info("Discovered agent %s at %s", card.name, url)
            return self._agents

    # ------------------------------------------------------------ A2A call
    async def call_agent(self, slug: str, text: str, data: dict[str, Any] | None, emit: Emit,
                         context_id: str | None = None) -> AgentCallResult:
        agent = (await self.agents())[slug]
        parts = [new_text_part(text)]
        if data:
            parts.append(new_data_part(json.loads(json.dumps(data, default=str))))
        doc = protocols.get(current_protocol.get() or "") if slug == "trials" else None
        if doc is not None:
            # The trials agent runs in its own container: send the uploaded PDF as an A2A file part.
            file_part = new_raw_part(doc.content, media_type="application/pdf", filename=doc.filename)
            file_part.metadata.update({"doc_id": doc.id})
            parts.append(file_part)
        message = Message(role=Role.ROLE_USER, message_id=uuid.uuid4().hex, parts=parts,
                          context_id=context_id or "")
        request = SendMessageRequest(message=message)
        # A token for THIS agent's audience (On-Behalf-Of in Azure): the agent validates it itself.
        user = current_user.get()
        token, how = await token_for(user, slug)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        started = time.perf_counter()
        payload = MessageToDict(request)
        for p in payload.get("message", {}).get("parts", []):
            if "raw" in p:  # don't stream the whole PDF into the trace
                p["raw"] = f"<{len(doc.content) if doc else 0:,} bytes of application/pdf>"
        await emit({"type": "a2a_request", "agent": slug, "agent_name": agent.card.name,
                    "method": "SendStreamingMessage", "payload": payload,
                    "file_sent": f"{doc.filename} ({doc.pages} pages, A2A file part)" if doc else None,
                    "url": agent.card.supported_interfaces[0].url,
                    "question": text,
                    "context_sent": _describe_context(data),
                    "auth": f"Authorization: Bearer <{how}>" if headers else "none (local dev identity)",
                    "as_user": {"name": user.name, "roles": list(user.roles)} if user else None})

        result = AgentCallResult(slug=slug)
        call_context = ClientCallContext(service_parameters=headers) if headers else None
        async for event in agent.client.send_message(request, context=call_context):
            kind = event.WhichOneof("payload")
            raw = MessageToDict(event)
            summary: dict[str, Any] = {"type": "a2a_event", "agent": slug, "kind": kind, "payload": raw}
            if kind == "task":
                result.task_id = event.task.id
                result.state = _state(event.task.status.state)
                for artifact in event.task.artifacts:
                    _collect_parts(result, artifact.parts)
            elif kind == "status_update":
                result.task_id = event.status_update.task_id
                result.state = _state(event.status_update.status.state)
                auth_ctx = _data_part(event.status_update.status.message.parts, "auth_context")
                if auth_ctx is not None:
                    await emit({"type": "agent_auth", "agent": slug, "task_id": result.task_id, **auth_ctx})
                    continue
                llm_trace = _llm_trace(event.status_update.status.message.parts)
                if llm_trace is not None:
                    # Shown as a dedicated LLM entry; the A2A envelope is still visible on it.
                    await emit({"type": "llm_call", "agent": slug, "via": "a2a status-update data part",
                                **llm_trace})
                    continue
                summary["state"] = result.state
                summary["text"] = " ".join(p.text for p in event.status_update.status.message.parts if p.text)
            elif kind == "artifact_update":
                _collect_parts(result, event.artifact_update.artifact.parts)
                summary["text"] = f"artifact '{event.artifact_update.artifact.name}'"
            elif kind == "message":
                _collect_parts(result, event.message.parts)
            await emit(summary)
        await emit({"type": "agent_result", "agent": slug, "agent_name": agent.card.name,
                    "state": result.state, "text": result.text, "data": result.data,
                    "task_id": result.task_id,
                    "duration_ms": round((time.perf_counter() - started) * 1000)})
        return result

    # ------------------------------------------------------------ routing
    async def run(self, query: str, emit: Emit, target: str = "auto") -> str:
        await self.agents()
        if target in AGENT_SLUGS:
            await emit({"type": "plan", "agents": [target], "reason": "Direct call selected in UI"})
            res = await self.call_agent(target, query, None, emit)
            return res.text
        llm = get_llm()
        if llm is None:
            return await self._run_mock(query, emit)
        return await self._run_llm(llm, query, emit)

    async def _fan_out(self, calls: list[tuple[str, str]], data, emit: Emit) -> list[AgentCallResult]:
        results = await asyncio.gather(
            *(self.call_agent(slug, q, data, emit) for slug, q in calls), return_exceptions=True)
        out = []
        for (slug, _q), r in zip(calls, results):
            if isinstance(r, Exception):
                log.exception("A2A call to %s failed", slug, exc_info=r)
                await emit({"type": "error", "agent": slug, "message": str(r)})
                out.append(AgentCallResult(slug=slug, text=f"_{slug} agent failed: {r}_", state="failed"))
            else:
                out.append(r)
        return out

    @staticmethod
    async def _safe_context(data: dict[str, Any] | None, emit: Emit) -> dict[str, Any] | None:
        """Only schema-valid patient context is passed on to other agents (cross-agent injection guard)."""
        if not data or data.get("type") != "patient_context":
            return None
        safe, problem = validate_agent_data(data)
        if problem:
            await emit({"type": "error", "agent": "ehr", "message": f"Not forwarded: {problem}"})
        return safe

    async def _run_mock(self, query: str, emit: Emit) -> str:
        q = query.lower()
        wants = {
            "ehr": bool(re.search(r"patient|claim|cost|medication|condition|lab|encounter|history|"
                                  r"[0-9a-f]{8}-[0-9a-f]{4}", q)) or _looks_like_name(query),
            "trials": bool(re.search(r"trial|study|studies|protocol|nct\d|eligib|enrol|recruit", q)),
            "pophealth": bool(re.search(r"county|prevalence|census|cdc|demograph|population|fips|"
                                        r"state average|compare|social|income|poverty", q)),
        }
        if not any(wants.values()):
            wants["pophealth"] = True
        selected = [s for s in AGENT_SLUGS if wants[s]]
        await emit({"type": "plan", "agents": selected,
                    "reason": "Keyword routing (mock mode: no LLM configured)"})

        results: list[AgentCallResult] = []
        context = None
        if wants["ehr"]:
            ehr = (await self._fan_out([("ehr", query)], None, emit))[0]
            results.append(ehr)
            context = await self._safe_context(ehr.data, emit)
        others = [(s, query) for s in ("trials", "pophealth") if wants[s]]
        if others:
            results += await self._fan_out(others, context, emit)

        titles = {"ehr": "🩺 Patient record & claims", "trials": "🧪 Clinical trials",
                  "pophealth": "📊 Population health"}
        sections = [f"## {titles[r.slug]}\n\n{r.text}" for r in results]
        sections.append("---\n_Synthetic data for demonstration only — not medical advice._")
        return "\n\n".join(sections)

    async def _run_llm(self, llm, query: str, emit: Emit) -> str:
        agents = await self.agents()
        tools = []
        for slug, a in agents.items():
            skills = "; ".join(f"{s.name}: {s.description}" for s in a.card.skills)
            tools.append({"type": "function", "function": {
                "name": f"ask_{slug}",
                "description": f"{a.card.name}. {a.card.description} Skills: {skills}",
                "parameters": {"type": "object", "properties": {"question": {"type": "string"}},
                               "required": ["question"]}}})
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": f"{ORCHESTRATOR_PROMPT}\n\n{UNTRUSTED_RULE}"},
            {"role": "user", "content": query},
        ]
        async def trace(event: dict[str, Any]) -> None:
            await emit({"type": "llm_call", "agent": "orchestrator", **event})

        patient_context = None
        planned = False
        for i in range(4):
            reply = await llm.chat(messages, tools, trace=trace, step=f"round {i + 1}")
            if not reply.tool_calls:
                return reply.content or ""
            calls = [(tc, tc.name.removeprefix("ask_")) for tc in reply.tool_calls]
            if not planned:
                await emit({"type": "plan", "agents": [s for _, s in calls], "reason": "LLM routing"})
                planned = True
            messages.append(reply.raw_message)
            results = await self._fan_out(
                [(slug, tc.arguments.get("question", query)) for tc, slug in calls],
                patient_context, emit)
            for (tc, _slug), res in zip(calls, results):
                if res.data and res.data.get("type") == "patient_context":
                    patient_context = await self._safe_context(res.data, emit)
                messages.append({"role": "tool", "tool_call_id": tc.id,
                                 "content": spotlight(f"agent:{res.slug}", res.text[:12000])})
        reply = await llm.chat(messages, trace=trace, step="summarize")
        return reply.content or ""


def _data_part(parts, kind: str) -> dict[str, Any] | None:
    for p in parts:
        if p.HasField("data"):
            value = MessageToDict(p.data)
            if isinstance(value, dict) and value.get("type") == kind:
                value.pop("type")
                return value
    return None


def _describe_context(data: dict[str, Any] | None) -> str | None:
    """One line describing the structured context (A2A data part) sent along with the question."""
    if not data:
        return None
    if data.get("type") == "patient_context":
        age = data.get("age")
        age = int(age) if isinstance(age, (int, float)) else age  # A2A data parts carry numbers as floats
        return (f"patient_context data part: {data.get('name')}, {age} y/o {data.get('gender')}, "
                f"{data.get('county')} (FIPS {data.get('fips')}), "
                f"{len(data.get('active_conditions') or [])} active conditions")
    return f"data part with keys: {', '.join(sorted(data))}"


def _llm_trace(parts) -> dict[str, Any] | None:
    for p in parts:
        if p.HasField("data"):
            value = MessageToDict(p.data)
            if isinstance(value, dict) and value.get("type") == LLM_TRACE_TYPE:
                value.pop("type")
                return value
    return None


def _collect_parts(result: AgentCallResult, parts) -> None:
    for p in parts:
        if p.text:
            result.text = p.text
        elif p.HasField("data"):
            value = MessageToDict(p.data)
            if isinstance(value, dict):
                result.data = value


def _state(value: int) -> str:
    from a2a.types import TaskState

    return TaskState.Name(value).removeprefix("TASK_STATE_").lower()


def _looks_like_name(text: str) -> bool:
    """Two consecutive capitalised words that aren't sentence boilerplate (mock routing only)."""
    stop = {"What", "Which", "How", "Find", "Show", "Compare", "Summarize", "The", "County", "Massachusetts"}
    for a, b in re.findall(r"\b([A-Z][a-z]+)\s+([A-Z][a-z]+)\b", text):
        if a not in stop and b not in stop:
            return True
    return False


_orchestrator: Orchestrator | None = None


def get_orchestrator() -> Orchestrator:
    global _orchestrator
    if _orchestrator is None:
        _orchestrator = Orchestrator()
    return _orchestrator
