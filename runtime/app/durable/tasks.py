"""A2A task store on a ``DocStore``: tasks survive restarts and scale-to-zero.

Tasks are partitioned by owner (the caller's Entra object id, never a display name), so one user can't
read or list another user's tasks.
"""

from __future__ import annotations

from google.protobuf.json_format import MessageToDict, ParseDict

from a2a.server.context import ServerCallContext
from a2a.server.tasks.task_store import TaskStore
from a2a.types.a2a_pb2 import ListTasksRequest, ListTasksResponse, Task

from app.durable.store import DocStore


def owner_of(context: ServerCallContext | None) -> str:
    user = getattr(context, "user", None)
    ctx = getattr(user, "ctx", None)  # app.agents.a2a_server.EntraUser
    return f"owner:{ctx.oid}" if ctx is not None and ctx.oid else "owner:anonymous"


class DocStoreTaskStore(TaskStore):
    def __init__(self, store: DocStore) -> None:
        self.store = store

    async def save(self, task: Task, context: ServerCallContext) -> None:
        ts = task.status.timestamp.ToJsonString() if task.status.HasField("timestamp") else ""
        await self.store.upsert({"id": f"task|{task.id}", "pk": owner_of(context), "kind": "task",
                                 "context_id": task.context_id, "updated": ts,
                                 "state": int(task.status.state), "task": MessageToDict(task)})

    async def get(self, task_id: str, context: ServerCallContext) -> Task | None:
        doc = await self.store.read(owner_of(context), f"task|{task_id}")
        return ParseDict(doc["task"], Task(), ignore_unknown_fields=True) if doc else None

    async def list(self, params: ListTasksRequest, context: ServerCallContext) -> ListTasksResponse:
        equals = {}
        if params.context_id:
            equals["context_id"] = params.context_id
        if params.status:
            equals["state"] = int(params.status)
        page = params.page_size or 50
        docs = await self.store.query(owner_of(context), "task", equals, order_desc="updated", limit=page)
        tasks = [ParseDict(d["task"], Task(), ignore_unknown_fields=True) for d in docs]
        return ListTasksResponse(tasks=tasks, page_size=page, total_size=len(tasks))

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        await self.store.delete(owner_of(context), f"task|{task_id}")
