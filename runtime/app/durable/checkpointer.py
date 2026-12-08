"""LangGraph checkpointer on a ``DocStore`` (Azure Cosmos DB in Azure, memory locally).

Why our own saver: there is no first-party Cosmos DB checkpointer, and the community packages are
single-maintainer projects. This one is small enough to review, async end to end, and authenticates with
managed identity only.

Layout (one partition per thread, so every read is a single-partition query):
  checkpoint  id "cp|<ns>|<checkpoint_id>"                checkpoint + metadata (serialized), parent id
  write       id "w|<ns>|<checkpoint_id>|<task>|<idx>"    one pending write of a task
Channel values are stored inline with each checkpoint (no per-version blob de-duplication): simple,
and our states are small. Containers have a TTL, so old threads expire on their own.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator, Sequence
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    get_checkpoint_id,
    get_checkpoint_metadata,
    writes_sort_key,
)

from app.durable.store import DocStore


def _enc(typed: tuple[str, bytes]) -> dict[str, str]:
    return {"type": typed[0], "data": base64.b64encode(typed[1]).decode()}


def _dec(value: dict[str, str]) -> tuple[str, bytes]:
    return value["type"], base64.b64decode(value["data"])


class DocStoreSaver(BaseCheckpointSaver[str]):
    """Async-only checkpointer (the runtime only uses ``ainvoke``/``astream``)."""

    def __init__(self, store: DocStore, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.store = store

    @property
    def description(self) -> str:
        return self.store.description

    # ------------------------------------------------------------------ helpers
    def _config(self, thread_id: str, ns: str, checkpoint_id: str) -> RunnableConfig:
        return {"configurable": {"thread_id": thread_id, "checkpoint_ns": ns, "checkpoint_id": checkpoint_id}}

    async def _tuple(self, doc: dict[str, Any]) -> CheckpointTuple:
        thread_id, ns, cp_id = doc["pk"], doc["ns"], doc["checkpoint_id"]
        writes = await self.store.query(thread_id, "write", {"ns": ns, "checkpoint_id": cp_id})
        writes.sort(key=lambda w: writes_sort_key(w.get("task_path", ""), w["task_id"], w["idx"]))
        return CheckpointTuple(
            config=self._config(thread_id, ns, cp_id),
            checkpoint=self.serde.loads_typed(_dec(doc["checkpoint"])),
            metadata=self.serde.loads_typed(_dec(doc["metadata"])),
            parent_config=self._config(thread_id, ns, doc["parent_id"]) if doc.get("parent_id") else None,
            pending_writes=[(w["task_id"], w["channel"], self.serde.loads_typed(_dec(w["value"])))
                            for w in writes],
        )

    # ------------------------------------------------------------- async API
    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        thread_id = config["configurable"]["thread_id"]
        ns = config["configurable"].get("checkpoint_ns", "")
        if checkpoint_id := get_checkpoint_id(config):
            doc = await self.store.read(thread_id, f"cp|{ns}|{checkpoint_id}")
        else:  # latest: checkpoint ids are time-ordered (uuid6), so the largest is the newest
            docs = await self.store.query(thread_id, "checkpoint", {"ns": ns},
                                          order_desc="checkpoint_id", limit=1)
            doc = docs[0] if docs else None
        return await self._tuple(doc) if doc else None

    async def alist(self, config: RunnableConfig | None, *, filter: dict[str, Any] | None = None,
                    before: RunnableConfig | None = None, limit: int | None = None
                    ) -> AsyncIterator[CheckpointTuple]:
        thread_id = config["configurable"]["thread_id"] if config else None
        equals: dict[str, Any] = {}
        if config and (ns := config["configurable"].get("checkpoint_ns")) is not None:
            equals["ns"] = ns
        if config and (cp_id := get_checkpoint_id(config)):
            equals["checkpoint_id"] = cp_id
        before_id = get_checkpoint_id(before) if before else None
        docs = await self.store.query(thread_id, "checkpoint", equals,
                                      less_than=("checkpoint_id", before_id) if before_id else None,
                                      order_desc="checkpoint_id",
                                      limit=None if filter else limit)
        count = 0
        for doc in docs:
            tup = await self._tuple(doc)
            if filter and not all(tup.metadata.get(k) == v for k, v in filter.items()):
                continue
            if limit is not None and count >= limit:
                break
            count += 1
            yield tup

    async def aput(self, config: RunnableConfig, checkpoint: Checkpoint, metadata: CheckpointMetadata,
                   new_versions: ChannelVersions) -> RunnableConfig:
        thread_id = config["configurable"]["thread_id"]
        ns = config["configurable"].get("checkpoint_ns", "")
        await self.store.upsert({
            "id": f"cp|{ns}|{checkpoint['id']}", "pk": thread_id, "kind": "checkpoint",
            "ns": ns, "checkpoint_id": checkpoint["id"],
            "parent_id": config["configurable"].get("checkpoint_id"),
            "checkpoint": _enc(self.serde.dumps_typed(checkpoint)),
            "metadata": _enc(self.serde.dumps_typed(get_checkpoint_metadata(config, metadata))),
        })
        return self._config(thread_id, ns, checkpoint["id"])

    async def aput_writes(self, config: RunnableConfig, writes: Sequence[tuple[str, Any]], task_id: str,
                          task_path: str = "") -> None:
        thread_id = config["configurable"]["thread_id"]
        ns = config["configurable"].get("checkpoint_ns", "")
        cp_id = config["configurable"]["checkpoint_id"]
        for i, (channel, value) in enumerate(writes):
            idx = WRITES_IDX_MAP.get(channel, i)
            doc = {"id": f"w|{ns}|{cp_id}|{task_id}|{idx}", "pk": thread_id, "kind": "write", "ns": ns,
                   "checkpoint_id": cp_id, "task_id": task_id, "task_path": task_path, "idx": idx,
                   "channel": channel, "value": _enc(self.serde.dumps_typed(value))}
            # Regular writes are first-write-wins (a retried task must not change history); special
            # channels (errors, interrupts) are overwritten.
            if idx >= 0:
                await self.store.create(doc)
            else:
                await self.store.upsert(doc)

    async def adelete_thread(self, thread_id: str) -> None:
        await self.store.delete_partition(thread_id)

    # --------------------------------------------------- sync API: not used
    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        raise NotImplementedError("DocStoreSaver is async-only: use ainvoke/astream")

    def list(self, config, *, filter=None, before=None, limit=None):
        raise NotImplementedError("DocStoreSaver is async-only: use ainvoke/astream")

    def put(self, config, checkpoint, metadata, new_versions):
        raise NotImplementedError("DocStoreSaver is async-only: use ainvoke/astream")

    def put_writes(self, config, writes, task_id, task_path=""):
        raise NotImplementedError("DocStoreSaver is async-only: use ainvoke/astream")

    def get_next_version(self, current: str | None, channel: None) -> str:
        # Same scheme as LangGraph's own savers: zero-padded counter + random suffix.
        import random

        current_v = 0 if current is None else int(str(current).split(".")[0])
        return f"{current_v + 1:032}.{random.random():016}"
