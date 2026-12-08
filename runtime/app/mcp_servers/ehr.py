"""EHR MCP server: the data boundary for patient records and claims.

- Runs as its own container app with its own managed identity. That identity is the only one with
  read access (Azure RBAC: Storage Blob Data Reader) to the database blob; no agent has it.
- Exposes a small set of read-only, typed tools. There is no query language and no generic data tool,
  so a manipulated LLM can't ask for anything beyond these operations.
- Requires an Entra bearer token for *its own* audience on every call (the EHR agent gets one with
  On-Behalf-Of) and enforces role + care-team rules for that user in ``EhrService``.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from app.auth import current_user
from app.config import get_settings
from app.mcp_servers.ehr_data import EhrService

log = logging.getLogger(__name__)

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)

server = MCPServer(
    name="ehr-mcp",
    title="EHR & Claims data (synthetic)",
    instructions="Read-only access to synthetic patient records and claims. Access is limited by the "
                 "caller's Entra ID roles and care-team panel.",
)
service = EhrService()


def _bind_user(ctx: Context) -> None:
    """Bind the user validated by the bearer-token middleware to this tool call."""
    request = ctx.request_context.request
    user = request.scope.get("entra_user") if request is not None else None
    if user is None:
        raise PermissionError("Unauthenticated MCP call")
    current_user.set(user)


async def _guarded(ctx: Context, call) -> Any:
    """Runs one tool as the caller. Expected outcomes (denied, not found) go back to the client as tool
    errors with their message; anything unexpected is logged here and returned as a generic error."""
    try:
        _bind_user(ctx)
        return await call()
    except PermissionError as exc:
        raise ToolError(f"Access denied: {exc}") from None
    except ValueError as exc:
        raise ToolError(str(exc)) from None


@server.tool(annotations=READ_ONLY, description="Search patients by name, condition text and/or county. "
             "Clinicians get patients on their care-team panel; Researchers get de-identified cohort counts.")
async def find_patients(ctx: Context, name: str = "", condition: str = "", county: str = "",
                        limit: int = 10) -> dict[str, Any]:
    return await _guarded(ctx, lambda: service.find_patients(name=name, condition=condition, county=county, limit=min(limit, 25)))


@server.tool(annotations=READ_ONLY, description="Demographics (incl. county + FIPS), active conditions, "
             "active medications, recent encounters, latest key labs and current payer.")
async def get_patient_summary(ctx: Context, patient: str) -> dict[str, Any]:
    return await _guarded(ctx, lambda: service.get_patient_summary(patient))


@server.tool(annotations=READ_ONLY, description="All conditions for a patient.")
async def list_conditions(ctx: Context, patient: str, active_only: bool = False) -> dict[str, Any]:
    return await _guarded(ctx, lambda: service.list_conditions(patient, active_only))


@server.tool(annotations=READ_ONLY, description="Medications for a patient.")
async def list_medications(ctx: Context, patient: str, active_only: bool = True) -> dict[str, Any]:
    return await _guarded(ctx, lambda: service.list_medications(patient, active_only))


@server.tool(annotations=READ_ONLY, description="Most recent claims with cost, payer paid and patient responsibility.")
async def get_claims(ctx: Context, patient: str, limit: int = 15) -> dict[str, Any]:
    return await _guarded(ctx, lambda: service.get_claims(patient, min(limit, 50)))


@server.tool(annotations=READ_ONLY, description="Cost of care by year and encounter class, plus medication spend.")
async def summarize_costs(ctx: Context, patient: str, years: int = 5) -> dict[str, Any]:
    return await _guarded(ctx, lambda: service.summarize_costs(patient, min(years, 20)))


@server.tool(annotations=READ_ONLY, description="The caller's EHR access policy (role and care-team panel).")
async def describe_access(ctx: Context) -> dict[str, Any]:
    async def describe() -> dict[str, Any]:
        user = current_user.get()
        return {"user": user.name, "roles": list(user.roles), "policy": service.access_policy(user)}

    return await _guarded(ctx, describe)


class _McpEndpoint:
    """Streamable HTTP endpoint (stateless, JSON responses) whose session manager is created per
    application lifespan, so the app can be started more than once (tests, reloads)."""

    def __init__(self) -> None:
        self.manager: StreamableHTTPSessionManager | None = None

    def new_manager(self) -> StreamableHTTPSessionManager:
        self.manager = StreamableHTTPSessionManager(
            app=server._lowlevel_server,
            stateless=True,
            json_response=True,
            # DNS-rebinding protection guards browser-reachable localhost servers. This endpoint is internal
            # and every request needs an Entra bearer token, which a browser can't attach cross-origin.
            security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        return self.manager

    async def __call__(self, scope, receive, send):
        if self.manager is None:
            raise RuntimeError("EHR MCP endpoint used outside the application lifespan")
        await self.manager.handle_request(scope, receive, send)


endpoint = _McpEndpoint()


def build_app():
    """ASGI app for the MCP endpoint (mounted at /mcp/ehr behind the bearer-token middleware)."""
    return endpoint


async def download_database() -> None:
    """Fetch the database blob with this container's managed identity (the only identity allowed to)."""
    s = get_settings()
    if not s.synthea_db_blob_url:
        return
    import asyncio
    import os
    from pathlib import Path

    from azure.identity import ManagedIdentityCredential
    from azure.storage.blob import BlobClient

    target = Path("/tmp/synthea.db")

    def fetch() -> None:
        cred = ManagedIdentityCredential(client_id=os.environ.get("AZURE_CLIENT_ID") or None)
        blob = BlobClient.from_blob_url(s.synthea_db_blob_url, credential=cred)
        with open(target, "wb") as fh:
            blob.download_blob().readinto(fh)

    await asyncio.to_thread(fetch)
    s.synthea_db_path = target
    log.info("EHR database downloaded from blob storage (%d bytes)", target.stat().st_size)


@asynccontextmanager
async def lifespan():
    await download_database()
    async with endpoint.new_manager().run():
        yield
