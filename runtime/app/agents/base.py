"""Shared agent building blocks: tools, access hooks and mock mode. The loop itself is a LangGraph graph
(app/agents/graph.py)."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.llm import Trace
from app.security.shields import shield

log = logging.getLogger(__name__)

# Called by agents to report progress; becomes an A2A "working" status update.
Emit = Callable[[str], Awaitable[None]]

MAX_TOOL_ROUNDS = 6
MAX_TOOL_RESULT_CHARS = 12_000


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    fn: Callable[..., Awaitable[Any]]

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


@dataclass
class Skill:
    id: str
    name: str
    description: str
    examples: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)


@dataclass
class AgentResult:
    text: str
    data: dict[str, Any] | None = None


@dataclass
class PlannedCall:
    """A tool call chosen by mock mode (no LLM)."""

    tool: str
    args: dict[str, Any]


class HealthAgent:
    """Base class for the three domain agents.

    Subclasses define ``tools`` and ``system_prompt``. With an LLM, the model picks
    tools in a loop. Without one (mock mode), ``mock_plan`` picks the tools and
    ``mock_answer`` formats the results.
    """

    slug: str = ""
    # Tools that return text from outside the organisation (public APIs, uploaded documents) get every
    # result scanned by Prompt Shields before the LLM reads it.
    shield_tool_results: bool = False
    name: str = ""
    description: str = ""
    system_prompt: str = ""
    skills: list[Skill] = []

    def __init__(self) -> None:
        self.tools: dict[str, Tool] = {t.name: t for t in self.build_tools()}
        self._graph = None

    # --- to override -------------------------------------------------------
    def build_tools(self) -> list[Tool]:
        raise NotImplementedError

    async def mock_plan(self, query: str, data: dict[str, Any] | None = None) -> list[PlannedCall]:
        raise NotImplementedError

    async def mock_answer(self, query: str, results: list[tuple[PlannedCall, Any]]) -> str:
        raise NotImplementedError

    def access_policy(self, user) -> str:
        """Plain-language description of what this user may see from this agent (shown in the trace)."""
        return "Public data sources: any signed-in user with a valid token; no patient data."

    def tool_route(self, name: str) -> str:
        """How a tool reaches its data (shown in the trace), e.g. 'via MCP server ehr-mcp'."""
        return ""

    def structured_output(self, results: list[tuple[str, dict[str, Any], Any]]) -> dict[str, Any] | None:
        """Optional machine-readable result, sent as an A2A data part next to the text."""
        return None

    # --- runtime -----------------------------------------------------------
    async def call_tool(
        self, name: str, args: dict[str, Any], emit: Emit, record: list | None = None
    ) -> Any:
        tool = self.tools.get(name)
        if tool is None:
            return {"error": f"unknown tool {name}"}
        route = self.tool_route(name)
        await emit(f"Calling tool `{name}`({_short(args)})" + (f" {route}" if route else ""))
        try:
            result = await tool.fn(**args)
        except PermissionError as exc:  # access policy said no: expected, already audited
            await emit(f"🔒 `{name}` denied by access policy")
            result = {"error": str(exc), "access_denied": True}
        except ValueError as exc:  # e.g. patient not found
            result = {"error": str(exc)}
        except Exception as exc:  # tools hit external APIs; report, don't crash
            log.exception("tool %s failed", name)
            result = {"error": f"{type(exc).__name__}: {exc}"}
        if isinstance(result, dict):
            if result.get("withheld_not_on_panel"):
                await emit(f"🔎 `{name}`: {result['withheld_not_on_panel']} matching patient(s) withheld "
                           f"(not on care-team panel '{result.get('care_team_panel')}')")
            if result.get("deidentified"):
                await emit(f"🛡️ `{name}`: returned de-identified aggregates only (small cells suppressed)")
        if self.shield_tool_results and not (isinstance(result, dict) and "error" in result):
            verdict = await shield(documents=[json.dumps(result, default=str)])
            if verdict.attack:
                await emit(f"🛡️ `{name}`: result blocked by Prompt Shields (possible prompt injection)")
                result = {"error": "Result withheld: the content was flagged as a possible prompt-injection "
                                   "attack and was not shown to the model.", "blocked_by_shield": True}
        if record is not None:
            record.append((name, args, result))
        return result

    # --- LangGraph -----------------------------------------------------------
    @property
    def graph(self):
        """The agent loop as a LangGraph graph, checkpointed after every step (see app/agents/graph.py)."""
        from app.agents.graph import build_agent_graph
        from app.durable import get_checkpointer

        saver = get_checkpointer()
        if self._graph is None or self._graph.checkpointer is not saver:
            self._graph = build_agent_graph(self, saver)
        return self._graph

    async def run(self, query: str, emit: Emit, data: dict[str, Any] | None = None,
                  trace: Trace | None = None, thread_id: str | None = None) -> AgentResult:
        """Runs the agent. ``data`` is optional structured context (A2A data parts); ``trace`` receives
        every LLM request/response; ``thread_id`` (per user + A2A context) keeps conversation memory and
        lets an interrupted run resume. Without one, the run gets a throwaway thread."""
        from app.agents.graph import run_agent_graph

        return await run_agent_graph(self, query, emit, data, trace, thread_id)


def _short(args: dict[str, Any]) -> str:
    text = ", ".join(f"{k}={v!r}" for k, v in args.items())
    return text if len(text) < 120 else text[:117] + "..."


def md_table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join("" if v is None else str(v).replace("|", "/") for v in row) + " |"
              for row in rows]
    return "\n".join(lines)
