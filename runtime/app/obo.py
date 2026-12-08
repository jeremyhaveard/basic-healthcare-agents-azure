"""On-Behalf-Of (OBO) token exchange: get a token for the *next* service, scoped to the same user.

    user token (aud = this service)  --OBO-->  new token (aud = downstream service, same user + roles)

Each service has its own Entra app registration, so a token is only valid for the one service it was
issued to. A compromised agent can't replay its incoming token against another service.

The confidential-client credential is this container's **managed identity**, via a federated identity
credential on the app registration (issuer = Entra, subject = the managed identity). No client secret
or certificate exists anywhere.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.auth import AuthError, UserContext
from app.config import get_settings

log = logging.getLogger(__name__)

FIC_AUDIENCE = "api://AzureADTokenExchange/.default"


class OboClient:
    def __init__(self, tenant_id: str, client_id: str) -> None:
        import msal
        from azure.identity import ManagedIdentityCredential

        # AZURE_CLIENT_ID selects this container's user-assigned managed identity.
        self._mi = ManagedIdentityCredential(client_id=_mi_client_id())
        self._app = msal.ConfidentialClientApplication(
            client_id,
            authority=f"https://login.microsoftonline.com/{tenant_id}",
            client_credential={"client_assertion": self._assertion},
        )

    def _assertion(self) -> str:
        return self._mi.get_token(FIC_AUDIENCE).token

    async def exchange(self, user_token: str, scope: str) -> str:
        result: dict[str, Any] = await asyncio.to_thread(
            self._app.acquire_token_on_behalf_of, user_token, [scope])
        if "access_token" not in result:
            raise AuthError(f"On-Behalf-Of exchange failed: {result.get('error')}: "
                            f"{(result.get('error_description') or '')[:200]}")
        return result["access_token"]


def _mi_client_id() -> str | None:
    import os

    return os.environ.get("AZURE_CLIENT_ID") or None


_client: OboClient | None = None


async def token_for(user: UserContext | None, downstream: str) -> tuple[str | None, str]:
    """Bearer token to send to ``downstream`` and a description of it (for the trace)."""
    if user is None or not user.token:
        return None, "none (local development identity)"
    scope = get_settings().downstream_scopes.get(downstream)
    if not scope:
        return user.token, "caller's token forwarded (single audience)"
    global _client
    if _client is None:
        s = get_settings()
        _client = OboClient(s.entra_tenant_id, s.entra_client_id)
    token = await _client.exchange(user.token, scope)
    return token, f"On-Behalf-Of token for {scope.rsplit('/', 1)[0]} (same user, new audience)"
