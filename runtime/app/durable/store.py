"""Minimal partitioned document store behind the LangGraph checkpointer and the A2A task store.

Two backends with the same interface:
- ``MemoryDocStore``: process memory (local development and tests).
- ``CosmosDocStore``: Azure Cosmos DB for NoSQL (serverless), authenticated with the container's managed
  identity. Account keys are disabled, and each service's identity can only reach its own container.

Every document has ``id``, ``pk`` (partition key: a thread id or task owner) and ``kind``. Field names in
queries are code constants; values are always passed as query parameters.
"""

from __future__ import annotations

import copy
from typing import Any, Protocol


class DocStore(Protocol):
    description: str

    async def upsert(self, doc: dict[str, Any]) -> None: ...

    async def create(self, doc: dict[str, Any]) -> bool:
        """Insert; returns False (and changes nothing) if a document with this pk + id exists."""

    async def read(self, pk: str, doc_id: str) -> dict[str, Any] | None: ...

    async def query(self, pk: str | None, kind: str, equals: dict[str, Any] | None = None,
                    less_than: tuple[str, str] | None = None, order_desc: str | None = None,
                    limit: int | None = None) -> list[dict[str, Any]]:
        """Documents of one kind in one partition (``pk=None``: all partitions) matching the filters."""

    async def delete(self, pk: str, doc_id: str) -> None: ...

    async def delete_partition(self, pk: str) -> None: ...

    async def close(self) -> None: ...


class MemoryDocStore:
    description = "in-memory (lost on restart)"

    def __init__(self) -> None:
        self._docs: dict[tuple[str, str], dict[str, Any]] = {}

    async def upsert(self, doc: dict[str, Any]) -> None:
        self._docs[(doc["pk"], doc["id"])] = copy.deepcopy(doc)

    async def create(self, doc: dict[str, Any]) -> bool:
        if (doc["pk"], doc["id"]) in self._docs:
            return False
        await self.upsert(doc)
        return True

    async def read(self, pk: str, doc_id: str) -> dict[str, Any] | None:
        doc = self._docs.get((pk, doc_id))
        return copy.deepcopy(doc) if doc else None

    async def query(self, pk, kind, equals=None, less_than=None, order_desc=None, limit=None):
        out = [d for (p, _), d in self._docs.items()
               if (pk is None or p == pk) and d.get("kind") == kind
               and all(d.get(k) == v for k, v in (equals or {}).items())
               and (less_than is None or d.get(less_than[0], "") < less_than[1])]
        if order_desc:
            out.sort(key=lambda d: d.get(order_desc, ""), reverse=True)
        return copy.deepcopy(out[:limit] if limit is not None else out)

    async def delete(self, pk: str, doc_id: str) -> None:
        self._docs.pop((pk, doc_id), None)

    async def delete_partition(self, pk: str) -> None:
        for key in [k for k in self._docs if k[0] == pk]:
            del self._docs[key]

    async def close(self) -> None:
        return None


class CosmosDocStore:
    """One Cosmos DB container (partition key path ``/pk``) accessed with Entra ID only."""

    def __init__(self, endpoint: str, database: str, container: str, client_id: str | None = None) -> None:
        from azure.cosmos.aio import CosmosClient
        from azure.identity.aio import ManagedIdentityCredential

        self._credential = ManagedIdentityCredential(client_id=client_id or None)
        self._client = CosmosClient(endpoint, credential=self._credential)
        # Data-plane calls only: this identity has no control-plane rights, so it can't create or
        # change databases or containers (Terraform owns those).
        self._container = self._client.get_database_client(database).get_container_client(container)
        self.description = f"Azure Cosmos DB {database}/{container}"

    async def upsert(self, doc: dict[str, Any]) -> None:
        await self._container.upsert_item(doc)

    async def create(self, doc: dict[str, Any]) -> bool:
        from azure.cosmos.exceptions import CosmosResourceExistsError

        try:
            await self._container.create_item(doc)
            return True
        except CosmosResourceExistsError:
            return False

    async def read(self, pk: str, doc_id: str) -> dict[str, Any] | None:
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        try:
            return _strip(await self._container.read_item(doc_id, partition_key=pk))
        except CosmosResourceNotFoundError:
            return None

    async def query(self, pk, kind, equals=None, less_than=None, order_desc=None, limit=None):
        clauses, params = ["c.kind = @kind"], [{"name": "@kind", "value": kind}]
        for i, (field, value) in enumerate((equals or {}).items()):
            clauses.append(f"c.{field} = @e{i}")
            params.append({"name": f"@e{i}", "value": value})
        if less_than:
            clauses.append(f"c.{less_than[0]} < @lt")
            params.append({"name": "@lt", "value": less_than[1]})
        top = f"TOP {int(limit)} " if limit is not None else ""
        sql = f"SELECT {top}* FROM c WHERE {' AND '.join(clauses)}"
        if order_desc:
            sql += f" ORDER BY c.{order_desc} DESC"
        kwargs: dict[str, Any] = {"parameters": params}
        if pk is not None:
            kwargs["partition_key"] = pk
        return [_strip(d) async for d in self._container.query_items(sql, **kwargs)]

    async def delete(self, pk: str, doc_id: str) -> None:
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        try:
            await self._container.delete_item(doc_id, partition_key=pk)
        except CosmosResourceNotFoundError:
            pass

    async def delete_partition(self, pk: str) -> None:
        ids = [d["id"] async for d in self._container.query_items(
            "SELECT c.id FROM c", partition_key=pk)]
        for doc_id in ids:
            await self.delete(pk, doc_id)

    async def close(self) -> None:
        await self._client.close()
        await self._credential.close()


def _strip(doc: dict[str, Any]) -> dict[str, Any]:
    """Drop Cosmos system properties (_rid, _etag, _ts, ...)."""
    return {k: v for k, v in doc.items() if not k.startswith("_")}
