"""Orchestrator: discovers agents via their Agent Cards and calls them over A2A (a LangGraph graph).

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
import operator
import re
import time
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from typing import Annotated, Any, TypedDict

import httpx
from google.protobuf.json_format import MessageToDict

from a2a.client import ClientCallContext, ClientConfig, ClientFactory
from a2a.client.card_resolver import parse_agent_card
from a2a.helpers.proto_helpers import new_data_part, new_raw_part, new_text_part
from a2a.types import AgentCard, Message, Role, SendMessageRequest
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Overwrite

from app.agents.a2a_server import LLM_TRACE_TYPE
from app.agents.graph import append_capped
from app import protocols
from app.auth import audit, current_user
from app.obo import token_for
from app.security.sanitize import UNTRUSTED_RULE, sanitize_output, spotlight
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
        self._graph = None
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)  # one run per conversation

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
    # The orchestrator is a LangGraph graph, checkpointed after every step to the orchestrator's own
    # store (Cosmos DB in Azure), keyed by user + conversation:
    #
    #   START -> direct ----------------------------> call_agents -> finish
    #         -> mock_route --------> call_agents (EHR first, then the others) -> compose -> finish
    #         -> llm <-> call_agents ... -> (no more tool calls) -> finish   (summarize after 4 rounds)
    #
    # The conversation (questions, answers, last patient context) carries over between turns, and a run
    # interrupted by a restart resumes from its last completed step without calling agents again.

    @property
    def graph(self):
        from app.durable import get_checkpointer

        saver = get_checkpointer()
        if self._graph is None or self._graph.checkpointer is not saver:
            self._graph = self._build_graph(saver)
        return self._graph

    def _build_graph(self, checkpointer):
        async def direct(state: OrchState, runtime: Runtime[OrchContext]) -> dict[str, Any]:
            await runtime.context.emit({"type": "plan", "agents": [state["target"]],
                                        "reason": "Direct call selected in UI"})
            return {"mode": "direct", "pending": [{"slug": state["target"], "question": state["question"]}]}

        async def mock_route(state: OrchState, runtime: Runtime[OrchContext]) -> dict[str, Any]:
            q = state["question"]
            ql = q.lower()
            wants = {
                "ehr": bool(re.search(r"patient|claim|cost|medication|condition|lab|encounter|history|"
                                      r"[0-9a-f]{8}-[0-9a-f]{4}", ql)) or _looks_like_name(q),
                "trials": bool(re.search(r"trial|study|studies|protocol|nct\d|eligib|enrol|recruit", ql)),
                "pophealth": bool(re.search(r"county|prevalence|census|cdc|demograph|population|fips|"
                                            r"state average|compare|social|income|poverty", ql)),
            }
            if not any(wants.values()):
                wants["pophealth"] = True
            selected = [s for s in AGENT_SLUGS if wants[s]]
            reason = "Keyword routing (mock mode: no LLM configured)"
            if not wants["ehr"] and state.get("patient_context") and len(selected) > 0:
                reason += "; patient context from earlier in this conversation is attached"
            await runtime.context.emit({"type": "plan", "agents": selected, "reason": reason})
            others = [{"slug": s, "question": q} for s in ("trials", "pophealth") if wants[s]]
            if wants["ehr"]:
                return {"mode": "mock", "pending": [{"slug": "ehr", "question": q}], "followups": others}
            return {"mode": "mock", "pending": others, "followups": []}

        async def llm_round(state: OrchState, runtime: Runtime[OrchContext]) -> dict[str, Any]:
            tools = await self._agent_tools()
            messages = [{"role": "system", "content": f"{ORCHESTRATOR_PROMPT}\n\n{UNTRUSTED_RULE}"},
                        *_history(state.get("transcript", [])),
                        {"role": "user", "content": state["question"]},
                        *state.get("messages", [])]
            rounds = state.get("rounds", 0) + 1
            reply = await get_llm().chat(messages, tools, trace=runtime.context.trace, step=f"round {rounds}")
            update: dict[str, Any] = {"mode": "llm", "rounds": rounds, "messages": [reply.raw_message]}
            if not reply.tool_calls:
                update["answer"] = reply.content or ""
                return update
            pending = [{"slug": tc.name.removeprefix("ask_"), "question": tc.arguments.get("question") or
                        state["question"], "tool_call_id": tc.id} for tc in reply.tool_calls]
            if not state.get("planned"):
                await runtime.context.emit({"type": "plan", "agents": [p["slug"] for p in pending],
                                            "reason": "LLM routing"})
            return {**update, "pending": pending, "planned": True}

        async def call_agents(state: OrchState, runtime: Runtime[OrchContext]) -> dict[str, Any]:
            emit = runtime.context.emit
            pending = [p for p in state.get("pending", []) if p["slug"] in AGENT_SLUGS]
            context = state.get("patient_context")
            results = await self._fan_out([(p["slug"], p["question"]) for p in pending],
                                          context, emit, state.get("conversation_id"))
            update: dict[str, Any] = {"pending": [], "results": [asdict(r) for r in results]}
            for r in results:
                if r.slug == "ehr" and r.data and r.data.get("type") == "patient_context":
                    update["patient_context"] = await self._safe_context(r.data, emit)
            if state.get("mode") == "llm":
                update["messages"] = [{"role": "tool", "tool_call_id": p["tool_call_id"],
                                       "content": spotlight(f"agent:{r.slug}", r.text[:12000])}
                                      for p, r in zip(pending, results)]
            if state.get("mode") == "mock" and state.get("followups"):
                update["pending"], update["followups"] = state["followups"], []
            if state.get("mode") == "direct":
                update["answer"] = results[0].text if results else ""
            return update

        async def compose(state: OrchState) -> dict[str, Any]:
            titles = {"ehr": "🩺 Patient record & claims", "trials": "🧪 Clinical trials",
                      "pophealth": "📊 Population health"}
            sections = [f"## {titles[r['slug']]}\n\n{r['text']}" for r in state.get("results", [])]
            sections.append("---\n_Synthetic data for demonstration only — not medical advice._")
            return {"answer": "\n\n".join(sections)}

        async def summarize(state: OrchState, runtime: Runtime[OrchContext]) -> dict[str, Any]:
            messages = [{"role": "system", "content": f"{ORCHESTRATOR_PROMPT}\n\n{UNTRUSTED_RULE}"},
                        {"role": "user", "content": state["question"]}, *state.get("messages", [])]
            reply = await get_llm().chat(messages, trace=runtime.context.trace, step="summarize")
            return {"answer": reply.content or ""}

        async def finish(state: OrchState) -> dict[str, Any]:
            answer, removed = sanitize_output(state.get("answer") or "")
            if removed:
                audit("output_sanitized", agent="orchestrator", removed=removed)
            return {"answer": answer, "transcript": [{"role": "user", "text": state["question"]},
                                                     {"role": "assistant", "text": answer}]}

        def start(state: OrchState) -> str:
            if state.get("target") in AGENT_SLUGS:
                return "direct"
            return "mock_route" if get_llm() is None else "llm"

        def after_llm(state: OrchState) -> str:
            return "call_agents" if state.get("pending") else "finish"

        def after_calls(state: OrchState) -> str:
            if state.get("pending"):
                return "call_agents"
            mode = state.get("mode")
            if mode == "llm":
                return "summarize" if state.get("rounds", 0) >= MAX_ORCHESTRATOR_ROUNDS else "llm"
            return "compose" if mode == "mock" else "finish"

        g = StateGraph(OrchState, context_schema=OrchContext)
        for name, fn in [("direct", direct), ("mock_route", mock_route), ("llm", llm_round),
                         ("call_agents", call_agents), ("compose", compose), ("summarize", summarize),
                         ("finish", finish)]:
            g.add_node(name, fn)
        g.add_conditional_edges(START, start, ["direct", "mock_route", "llm"])
        g.add_edge("direct", "call_agents")
        g.add_edge("mock_route", "call_agents")
        g.add_conditional_edges("llm", after_llm, ["call_agents", "finish"])
        g.add_conditional_edges("call_agents", after_calls, ["call_agents", "llm", "summarize", "compose", "finish"])
        g.add_edge("compose", "finish")
        g.add_edge("summarize", "finish")
        g.add_edge("finish", END)
        return g.compile(checkpointer=checkpointer, name="orchestrator")

    async def _agent_tools(self) -> list[dict[str, Any]]:
        tools = []
        for slug, a in (await self.agents()).items():
            skills = "; ".join(f"{s.name}: {s.description}" for s in a.card.skills)
            tools.append({"type": "function", "function": {
                "name": f"ask_{slug}",
                "description": f"{a.card.name}. {a.card.description} Skills: {skills}",
                "parameters": {"type": "object", "properties": {"question": {"type": "string"}},
                               "required": ["question"]}}})
        return tools

    def _config(self, conversation_id: str) -> dict[str, Any]:
        from app.durable import thread_id

        user = current_user.get()
        return {"configurable": {"thread_id": thread_id(user.oid if user else "anonymous", conversation_id,
                                                        "orchestrator")}}

    async def run(self, query: str, emit: Emit, target: str = "auto", conversation_id: str | None = None) -> str:
        """Answers one question in a conversation (a new one if no id is given)."""
        from app.durable import get_checkpointer

        await self.agents()
        conversation_id = conversation_id or uuid.uuid4().hex
        config = self._config(conversation_id)
        store = get_checkpointer().description
        async with self._locks[config["configurable"]["thread_id"]]:
            snapshot = await self.graph.aget_state(config)
            values = snapshot.values if snapshot else {}
            if snapshot and snapshot.next and values.get("question") == query and values.get("target") == target:
                done = [r["slug"] for r in values.get("results", [])]
                await emit({"type": "durability", "resumed": True, "store": store,
                            "detail": f"Resuming an interrupted run from its last checkpoint (next step: "
                                      f"{', '.join(snapshot.next)}). Agent calls already completed are reused"
                                      + (f": {', '.join(done)}" if done else ": none yet")})
                run_input = None
            else:
                turns = len(values.get("transcript", [])) // 2
                await emit({"type": "durability", "resumed": False, "store": store, "turns": turns,
                            "detail": f"Conversation state from {store}: {turns} earlier turn(s)"
                                      + (", plus the last patient context" if values.get("patient_context") else "")})
                run_input = {"question": query, "target": target, "conversation_id": conversation_id,
                             "messages": Overwrite([]), "results": Overwrite([]), "pending": [], "followups": [],
                             "rounds": 0, "planned": False, "answer": None, "mode": ""}
            trace_fn = _orchestrator_trace(emit)
            async for chunk in self.graph.astream(run_input, config, context=OrchContext(emit=emit, trace=trace_fn),
                                                  stream_mode="checkpoints", durability="sync"):
                meta = chunk.get("metadata") or {}
                await emit({"type": "checkpoint", "agent": "orchestrator", "step": meta.get("step"),
                            "source": meta.get("source"), "next": list(chunk.get("next") or []), "store": store})
            final = (await self.graph.aget_state(config)).values
        return final.get("answer") or ""

    async def conversation(self, conversation_id: str) -> dict[str, Any]:
        """Saved turns of one of the current user's conversations, and any run that didn't finish."""
        snapshot = await self.graph.aget_state(self._config(conversation_id))
        values = snapshot.values if snapshot else {}
        interrupted = None
        if snapshot and snapshot.next and values.get("question"):
            interrupted = {"question": values["question"], "target": values.get("target", "auto"),
                           "next": list(snapshot.next)}
        return {"conversation_id": conversation_id, "turns": values.get("transcript", []),
                "interrupted": interrupted}

    async def forget(self, conversation_id: str) -> None:
        from app.durable import get_checkpointer

        await get_checkpointer().adelete_thread(self._config(conversation_id)["configurable"]["thread_id"])

    async def _fan_out(self, calls: list[tuple[str, str]], data, emit: Emit,
                       context_id: str | None = None) -> list[AgentCallResult]:
        results = await asyncio.gather(
            *(self.call_agent(slug, q, None if slug == "ehr" else data, emit, context_id) for slug, q in calls),
            return_exceptions=True)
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


MAX_ORCHESTRATOR_ROUNDS = 4
HISTORY_TURNS = 3


class OrchState(TypedDict, total=False):
    question: str
    target: str
    conversation_id: str
    mode: str  # direct | mock | llm
    transcript: Annotated[list[dict[str, str]], append_capped]  # finished turns: {"role", "text"}
    messages: Annotated[list[dict[str, Any]], operator.add]  # this run's LLM messages
    pending: list[dict[str, Any]]  # agent calls for the next call_agents step
    followups: list[dict[str, Any]]  # mock mode: calls that wait for the EHR patient context
    results: Annotated[list[dict[str, Any]], operator.add]  # this run's agent results
    patient_context: dict[str, Any] | None  # last validated patient context in this conversation
    rounds: int
    planned: bool
    answer: str | None


@dataclass
class OrchContext:
    emit: Emit
    trace: Any = None


def _history(transcript: list[dict[str, str]]) -> list[dict[str, str]]:
    return [{"role": t["role"], "content": t["text"]} for t in transcript[-2 * HISTORY_TURNS:]]


def _orchestrator_trace(emit: Emit):
    async def trace(event: dict[str, Any]) -> None:
        await emit({"type": "llm_call", "agent": "orchestrator", **event})
    return trace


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
