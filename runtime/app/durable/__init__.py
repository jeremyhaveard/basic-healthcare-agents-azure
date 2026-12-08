"""Durable state for the orchestrator and agents.

- LangGraph checkpoints: every step of the orchestrator and agent graphs is saved, so conversations
  survive restarts and scale-to-zero, and an interrupted run resumes from its last completed step.
- A2A tasks: the agents' task store.

In Azure each service writes to its own Cosmos DB container (serverless: pay per request, about $0 when
idle) with its own managed identity; locally everything stays in memory.
"""

from __future__ import annotations

import hashlib
import os
import re

from app.config import get_settings
from app.durable.checkpointer import DocStoreSaver
from app.durable.store import CosmosDocStore, DocStore, MemoryDocStore
from app.durable.tasks import DocStoreTaskStore

_store: DocStore | None = None
_saver: DocStoreSaver | None = None

CONVERSATION_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def get_store() -> DocStore:
    """This service's document store (one Cosmos DB container per service in Azure)."""
    global _store
    if _store is None:
        s = get_settings()
        if s.cosmos_endpoint and s.cosmos_container:
            _store = CosmosDocStore(s.cosmos_endpoint, s.cosmos_database, s.cosmos_container,
                                    client_id=os.environ.get("AZURE_CLIENT_ID"))
        else:
            _store = MemoryDocStore()
    return _store


def get_checkpointer() -> DocStoreSaver:
    global _saver
    if _saver is None:
        _saver = DocStoreSaver(get_store())
    return _saver


def get_task_store() -> DocStoreTaskStore:
    return DocStoreTaskStore(get_store())


def thread_id(user_oid: str, conversation_id: str, scope: str) -> str:
    """Server-side thread key. It includes the caller's Entra object id (from the validated token), so a
    user can only ever load or resume their own conversations, whatever id the client sends."""
    if not CONVERSATION_ID.match(conversation_id or ""):
        raise ValueError("invalid conversation id")
    digest = hashlib.sha256(f"{user_oid}|{conversation_id}".encode()).hexdigest()[:40]
    return f"{scope}:{digest}"


async def close() -> None:
    global _store, _saver
    if _store is not None:
        await _store.close()
    _store, _saver = None, None
