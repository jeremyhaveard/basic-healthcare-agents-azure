"""Durable state: the LangGraph checkpointer, conversation memory across turns and restarts, resuming an
interrupted run, per-user isolation, the durable A2A task store and protocol ownership. In-process; the
store is the in-memory DocStore, which the Cosmos DB store mirrors document for document."""

from __future__ import annotations

import os

import httpx
import pytest

os.environ.setdefault("LLM_PROVIDER", "mock")

from app import durable  # noqa: E402
from app.auth import UserContext, current_user  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.durable.checkpointer import DocStoreSaver  # noqa: E402
from app.durable.store import MemoryDocStore  # noqa: E402
from app.main import app  # noqa: E402
from app.orchestrator import Orchestrator  # noqa: E402

needs_db = pytest.mark.skipif(not get_settings().synthea_db_path.exists(),
                              reason="run scripts/load_synthea.py first")
CONV = "conv-0001-durability"


@pytest.fixture
async def http(monkeypatch):
    import httpx2
    from asgi_lifespan import LifespanManager

    import app.agents.ehr as ehr_agent

    async with LifespanManager(app):
        monkeypatch.setattr(ehr_agent, "MCP_TRANSPORT", httpx2.ASGITransport(app=app))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8000",
                                     timeout=60) as client:
            yield client


def _orchestrator(http) -> Orchestrator:
    o = Orchestrator()
    o._http = http
    return o


def _collect():
    events: list[dict] = []

    async def emit(e):
        events.append(e)

    return events, emit


# --------------------------------------------------------------- checkpointer
async def test_checkpointer_round_trip_and_history():
    from langgraph.graph import END, START, StateGraph
    from typing_extensions import TypedDict

    class S(TypedDict):
        n: int

    g = StateGraph(S)
    g.add_node("inc", lambda s: {"n": s["n"] + 1})
    g.add_edge(START, "inc")
    g.add_edge("inc", END)
    saver = DocStoreSaver(MemoryDocStore())
    graph = g.compile(checkpointer=saver)
    cfg = {"configurable": {"thread_id": "t1"}}
    assert (await graph.ainvoke({"n": 1}, cfg))["n"] == 2
    assert (await graph.ainvoke({"n": 10}, cfg))["n"] == 11
    assert (await graph.aget_state(cfg)).values["n"] == 11
    history = [s async for s in graph.aget_state_history(cfg)]
    assert len(history) >= 4 and history[0].values["n"] == 11  # newest first
    limited = [t async for t in saver.alist(cfg, limit=2)]
    assert len(limited) == 2
    older = [t async for t in saver.alist(cfg, before=limited[0].config)]
    assert all(t.checkpoint["id"] < limited[0].checkpoint["id"] for t in older)
    await saver.adelete_thread("t1")
    assert await saver.aget_tuple(cfg) is None


async def test_pending_writes_are_first_write_wins():
    saver = DocStoreSaver(MemoryDocStore())
    from langgraph.checkpoint.base import empty_checkpoint

    cfg = await saver.aput({"configurable": {"thread_id": "t", "checkpoint_ns": ""}}, empty_checkpoint(), {}, {})
    await saver.aput_writes(cfg, [("a", 1)], task_id="task1")
    await saver.aput_writes(cfg, [("a", 2)], task_id="task1")  # retried task: must not change history
    tup = await saver.aget_tuple(cfg)
    assert tup.pending_writes == [("task1", "a", 1)]


def test_thread_ids_are_scoped_to_the_user():
    a = durable.thread_id("user-a", CONV, "orchestrator")
    assert a != durable.thread_id("user-b", CONV, "orchestrator")
    assert a != durable.thread_id("user-a", CONV, "ehr")
    with pytest.raises(ValueError):
        durable.thread_id("user-a", "../../etc", "orchestrator")


# ------------------------------------------------------- conversation memory
@needs_db
async def test_follow_up_uses_patient_context_from_earlier_turn(http):
    o = _orchestrator(http)
    await o.run("Summarize patient Ashton Crist", _collect()[1], conversation_id=CONV)
    events, emit = _collect()
    await o.run("Which clinical trials could fit?", emit, conversation_id=CONV)
    trials = next(e for e in events if e["type"] == "a2a_request" and e["agent"] == "trials")
    assert trials["context_sent"] and "Ashton" in trials["context_sent"]
    assert not any(e["type"] == "a2a_request" and e["agent"] == "ehr" for e in events)  # not asked again
    state = next(e for e in events if e["type"] == "durability")
    assert state["turns"] == 1 and not state["resumed"]
    assert any(e["type"] == "checkpoint" for e in events)


@needs_db
async def test_conversation_survives_a_restart(http):
    await _orchestrator(http).run("Summarize patient Ashton Crist", _collect()[1], conversation_id=CONV)
    restarted = _orchestrator(http)  # new process state; same store (Cosmos DB in Azure)
    saved = await restarted.conversation(CONV)
    assert [t["role"] for t in saved["turns"]] == ["user", "assistant"]
    assert saved["turns"][0]["text"] == "Summarize patient Ashton Crist" and saved["interrupted"] is None


@needs_db
async def test_other_users_cannot_see_a_conversation(http):
    await _orchestrator(http).run("Summarize patient Ashton Crist", _collect()[1], conversation_id=CONV)
    token = current_user.set(UserContext(oid="someone-else", name="Mallory", roles=("Clinician",)))
    try:
        assert (await _orchestrator(http).conversation(CONV))["turns"] == []
    finally:
        current_user.reset(token)


@needs_db
async def test_interrupted_run_resumes_without_repeating_agent_calls(http, monkeypatch):
    o = _orchestrator(http)
    calls: list[str] = []
    real_call, real_fan_out = Orchestrator.call_agent, Orchestrator._fan_out
    crash = {"armed": True}

    async def counting_call(self, slug, *args, **kwargs):
        calls.append(slug)
        return await real_call(self, slug, *args, **kwargs)

    async def crash_before_second_step(self, batch, *args, **kwargs):
        if batch[0][0] != "ehr" and crash["armed"]:
            crash["armed"] = False
            raise RuntimeError("container restarted")  # the EHR step is already checkpointed
        return await real_fan_out(self, batch, *args, **kwargs)

    monkeypatch.setattr(Orchestrator, "call_agent", counting_call)
    monkeypatch.setattr(Orchestrator, "_fan_out", crash_before_second_step)
    question = "Summarize patient Ashton Crist and find clinical trials for them"
    with pytest.raises(RuntimeError):
        await o.run(question, _collect()[1], conversation_id=CONV)
    saved = await o.conversation(CONV)
    assert saved["interrupted"]["question"] == question and saved["interrupted"]["next"] == ["call_agents"]

    events, emit = _collect()
    answer = await _orchestrator(http).run(question, emit, conversation_id=CONV)
    resumed = next(e for e in events if e["type"] == "durability")
    assert resumed["resumed"] and "ehr" in resumed["detail"]
    assert calls == ["ehr", "trials"]  # EHR was not called again
    assert "Patient record" in answer and "Clinical trials" in answer
    assert (await o.conversation(CONV))["interrupted"] is None


# ------------------------------------------------------------------- the API
@needs_db
async def test_conversation_api(http):
    from app.orchestrator import get_orchestrator

    get_orchestrator()._http, get_orchestrator()._agents = http, {}  # route the API's A2A calls in-process
    r = await http.post("/api/chat", json={"message": "Summarize patient Ashton Crist", "target": "ehr",
                                           "conversation_id": CONV})
    assert '"conversation_id": "conv-0001-durability"' in r.text
    saved = (await http.get(f"/api/conversations/{CONV}")).json()
    assert len(saved["turns"]) == 2
    assert (await http.get("/api/conversations/bad%20id")).status_code == 400
    assert (await http.delete(f"/api/conversations/{CONV}")).status_code == 204
    assert (await http.get(f"/api/conversations/{CONV}")).json()["turns"] == []


async def test_chat_rejects_malformed_conversation_id(http):
    r = await http.post("/api/chat", json={"message": "hi", "conversation_id": "x/../y"})
    assert r.status_code == 422


# ------------------------------------------------------------ A2A task store
async def test_a2a_tasks_are_stored_per_owner():
    from types import SimpleNamespace

    from a2a.types.a2a_pb2 import ListTasksRequest, Task, TaskState, TaskStatus

    from app.durable.tasks import DocStoreTaskStore

    store = DocStoreTaskStore(MemoryDocStore())
    alice = SimpleNamespace(user=SimpleNamespace(ctx=SimpleNamespace(oid="alice")))
    bob = SimpleNamespace(user=SimpleNamespace(ctx=SimpleNamespace(oid="bob")))
    task = Task(id="t1", context_id=CONV, status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED))
    await store.save(task, alice)
    assert (await store.get("t1", alice)).status.state == TaskState.TASK_STATE_COMPLETED
    assert await store.get("t1", bob) is None
    assert len((await store.list(ListTasksRequest(context_id=CONV), alice)).tasks) == 1
    assert len((await store.list(ListTasksRequest(), bob)).tasks) == 0


# ---------------------------------------------------------------- protocols
async def test_protocols_are_only_loadable_by_their_uploader():
    from app import protocols

    doc = protocols.ProtocolDoc(id="abcdef012345", filename="p.pdf", pages=1, text="x", owner="alice")
    protocols._docs[doc.id] = doc
    try:
        assert await protocols.load(doc.id, "alice") is doc
        assert await protocols.load(doc.id, "bob") is None
        assert await protocols.load("../etc/passwd", "alice") is None
    finally:
        protocols.remove(doc.id)


@needs_db
async def test_new_question_after_an_interrupted_run_starts_fresh(http, monkeypatch):
    o = _orchestrator(http)
    real_fan_out = Orchestrator._fan_out

    async def crash(self, batch, *args, **kwargs):
        if batch[0][0] != "ehr":
            raise RuntimeError("container restarted")
        return await real_fan_out(self, batch, *args, **kwargs)

    monkeypatch.setattr(Orchestrator, "_fan_out", crash)
    with pytest.raises(RuntimeError):
        await o.run("Summarize patient Ashton Crist and find clinical trials for them", _collect()[1],
                    conversation_id=CONV)
    monkeypatch.setattr(Orchestrator, "_fan_out", real_fan_out)
    events, emit = _collect()
    answer = await o.run("What did Lani Schaefer's care cost?", emit, target="ehr", conversation_id=CONV)
    assert not next(e for e in events if e["type"] == "durability")["resumed"]
    assert "Lani" in answer
    saved = await o.conversation(CONV)
    assert saved["interrupted"] is None and [t["text"] for t in saved["turns"]][0].startswith("What did Lani")
