"""The specialist agents' tool-calling loop as a LangGraph graph.

    START -> (LLM)  llm -> tools -> llm -> ... -> finish -> END
                         \\-> summarize (after MAX_TOOL_ROUNDS) -> finish
          -> (mock) mock_plan -> mock_tools -> mock_answer -> finish -> END

Each step is checkpointed (``durability="sync"``) to this agent's own store, keyed by user + A2A context,
so: a follow-up question in the same conversation sees earlier turns, and a run interrupted by a restart
resumes from its last completed step instead of calling tools again.

What is NOT in the state: the user's token or identity (``current_user`` stays a request-scoped context
variable set from the validated token), and the emit/trace callbacks (LangGraph runtime context).
"""

from __future__ import annotations

import json
import operator
import uuid
from dataclasses import dataclass
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Overwrite

from app.agents.base import MAX_TOOL_RESULT_CHARS, MAX_TOOL_ROUNDS, AgentResult, Emit, PlannedCall
from app.llm import Trace, get_llm
from app.security.sanitize import UNTRUSTED_RULE, spotlight

HISTORY_TURNS = 3  # earlier question/answer pairs sent to the LLM
TRANSCRIPT_CAP = 40


def append_capped(left: list | None, right: list | None) -> list:
    return ((left or []) + (right or []))[-TRANSCRIPT_CAP:]


class AgentState(TypedDict, total=False):
    question: str
    data: dict[str, Any] | None
    transcript: Annotated[list[dict[str, str]], append_capped]  # earlier turns: {"role", "text"}
    messages: Annotated[list[dict[str, Any]], operator.add]  # this run's LLM messages (no system prompt)
    records: Annotated[list[list[Any]], operator.add]  # this run's tool calls: [name, args, result]
    plan: list[dict[str, Any]]
    rounds: int
    answer: str


@dataclass
class RunContext:
    emit: Emit
    trace: Trace | None = None


def _history(transcript: list[dict[str, str]]) -> list[dict[str, str]]:
    return [{"role": t["role"], "content": t["text"]} for t in transcript[-2 * HISTORY_TURNS:]]


def build_agent_graph(agent, checkpointer):
    async def llm_step(state: AgentState, runtime: Runtime[RunContext]) -> dict[str, Any]:
        query = state["question"]
        if state.get("data"):  # already schema-validated by the A2A executor
            query += f"\n\nStructured context from another agent:\n{spotlight('a2a data part', state['data'])}"
        messages = [{"role": "system", "content": f"{agent.system_prompt}\n\n{UNTRUSTED_RULE}"},
                    *_history(state.get("transcript", [])),
                    {"role": "user", "content": query},
                    *state.get("messages", [])]
        rounds = state.get("rounds", 0) + 1
        reply = await get_llm().chat(messages, [t.schema() for t in agent.tools.values()],
                                     trace=runtime.context.trace, step=f"round {rounds}")
        update: dict[str, Any] = {"rounds": rounds, "messages": [reply.raw_message]}
        if not reply.tool_calls:
            update["answer"] = reply.content or ""
        return update

    async def tools_step(state: AgentState, runtime: Runtime[RunContext]) -> dict[str, Any]:
        calls = state["messages"][-1].get("tool_calls") or []
        records: list = []
        out = []
        for call in calls:
            try:
                args = json.loads(call["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            result = await agent.call_tool(call["function"]["name"], args, runtime.context.emit, records)
            out.append({"role": "tool", "tool_call_id": call["id"],
                        "content": spotlight(f"tool:{call['function']['name']}",
                                             json.dumps(result, default=str)[:MAX_TOOL_RESULT_CHARS])})
        return {"messages": out, "records": [list(r) for r in records]}

    async def summarize_step(state: AgentState, runtime: Runtime[RunContext]) -> dict[str, Any]:
        messages = [{"role": "system", "content": f"{agent.system_prompt}\n\n{UNTRUSTED_RULE}"},
                    {"role": "user", "content": state["question"]},
                    *state.get("messages", []),
                    {"role": "user", "content": "Summarize what you found so far."}]
        reply = await get_llm().chat(messages, trace=runtime.context.trace, step="summarize")
        return {"answer": reply.content or ""}

    async def mock_plan_step(state: AgentState) -> dict[str, Any]:
        plan = await agent.mock_plan(state["question"], state.get("data"))
        return {"plan": [{"tool": c.tool, "args": c.args} for c in plan]}

    async def mock_tools_step(state: AgentState, runtime: Runtime[RunContext]) -> dict[str, Any]:
        records: list = []
        for call in state.get("plan", []):
            await agent.call_tool(call["tool"], call["args"], runtime.context.emit, records)
        return {"records": [list(r) for r in records]}

    async def mock_answer_step(state: AgentState) -> dict[str, Any]:
        results = [(PlannedCall(tool=name, args=args), result) for name, args, result in state.get("records", [])]
        return {"answer": await agent.mock_answer(state["question"], results)}

    async def finish_step(state: AgentState) -> dict[str, Any]:
        return {"transcript": [{"role": "user", "text": state["question"]},
                               {"role": "assistant", "text": state.get("answer", "")}]}

    def start_route(_state: AgentState) -> str:
        return "mock_plan" if get_llm() is None else "llm"

    def after_llm(state: AgentState) -> str:
        return "tools" if state["messages"][-1].get("tool_calls") else "finish"

    def after_tools(state: AgentState) -> str:
        return "summarize" if state.get("rounds", 0) >= MAX_TOOL_ROUNDS else "llm"

    g = StateGraph(AgentState, context_schema=RunContext)
    g.add_node("llm", llm_step)
    g.add_node("tools", tools_step)
    g.add_node("summarize", summarize_step)
    g.add_node("mock_plan", mock_plan_step)
    g.add_node("mock_tools", mock_tools_step)
    g.add_node("mock_answer", mock_answer_step)
    g.add_node("finish", finish_step)
    g.add_conditional_edges(START, start_route, ["llm", "mock_plan"])
    g.add_conditional_edges("llm", after_llm, ["tools", "finish"])
    g.add_conditional_edges("tools", after_tools, ["llm", "summarize"])
    g.add_edge("summarize", "finish")
    g.add_edge("mock_plan", "mock_tools")
    g.add_edge("mock_tools", "mock_answer")
    g.add_edge("mock_answer", "finish")
    g.add_edge("finish", END)
    return g.compile(checkpointer=checkpointer, name=f"{agent.slug}-agent")


async def run_agent_graph(agent, query: str, emit: Emit, data: dict[str, Any] | None, trace: Trace | None,
                          thread_id: str | None) -> AgentResult:
    graph = agent.graph
    config = {"configurable": {"thread_id": thread_id or f"{agent.slug}:once:{uuid.uuid4().hex}"}}
    snapshot = await graph.aget_state(config)
    pending = snapshot.next if snapshot else ()
    if pending and snapshot.values.get("question") == query:
        # Same question on a thread whose last run never finished (e.g. the container restarted):
        # continue from the last checkpoint; completed steps (tool calls, LLM rounds) aren't repeated.
        await emit(f"⏯️ resuming an interrupted run from its last checkpoint (next step: {', '.join(pending)})")
        run_input = None
    else:
        run_input = {"question": query, "data": data, "messages": Overwrite([]), "records": Overwrite([]),
                     "plan": [], "rounds": 0, "answer": None}
    final = await graph.ainvoke(run_input, config, context=RunContext(emit=emit, trace=trace),
                                durability="sync")
    if thread_id:
        turns = len(final.get("transcript", [])) // 2
        await emit(f"💾 state checkpointed to {_store_description()} (conversation turn {turns})")
    records = [tuple(r) for r in final.get("records", [])]
    return AgentResult(text=final.get("answer") or "", data=agent.structured_output(records))


def _store_description() -> str:
    from app.durable import get_checkpointer

    return get_checkpointer().description
