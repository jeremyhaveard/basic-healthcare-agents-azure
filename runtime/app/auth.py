"""Identity for the runtime and every A2A agent: Entra ID access tokens (OAuth 2.0 bearer JWTs).

Flow (Azure):
  browser (MSAL) --token aud=UI app--> orchestrator --OBO token aud=agent--> A2A agent
                                                     EHR agent --OBO token aud=EHR MCP--> EHR MCP server

Every service validates the token itself (signature via Entra's JWKS, issuer, its *own* audience,
expiry and its required scope), so nothing is trusted just because it's on the internal network. The
validated identity is held in a context variable for the duration of a request, so code below the LLM
enforces data access. The LLM never supplies or sees the identity as a tool argument.
See ``app/obo.py`` for the On-Behalf-Of exchange.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import jwt

from app.config import get_settings

log = logging.getLogger("audit")

REQUIRED_SCOPE = "agents.access"  # default; each service's own scope comes from settings.required_scope
ROLE_CLINICIAN = "Clinician"
ROLE_RESEARCHER = "Researcher"


class AuthError(Exception):
    """Missing or invalid credentials (-> HTTP 401)."""


@dataclass(frozen=True)
class UserContext:
    oid: str
    name: str
    username: str = ""
    roles: tuple[str, ...] = ()
    scopes: tuple[str, ...] = ()
    authenticated: bool = True
    token: str | None = field(default=None, repr=False)  # forwarded to agents; never logged or shown
    expires_at: int | None = None

    def has_role(self, role: str) -> bool:
        return role in self.roles

    def public_claims(self) -> dict[str, Any]:
        """What the UI and trace may show: identity claims only, never the raw token."""
        return {"oid": self.oid, "name": self.name, "username": self.username, "roles": list(self.roles),
                "scopes": list(self.scopes), "authenticated": self.authenticated,
                "expires_at": self.expires_at}


# The identity of the request being served (set by the API dependency or the A2A middleware).
current_user: ContextVar[UserContext | None] = ContextVar("current_user", default=None)


def require_user() -> UserContext:
    user = current_user.get()
    if user is None:
        raise PermissionError("No authenticated user in context")
    return user


class TokenValidator:
    def __init__(self, tenant_id: str, client_id: str) -> None:
        self.issuer = f"https://login.microsoftonline.com/{tenant_id}/v2.0"
        self.audiences = [client_id, f"api://{client_id}"]
        self._jwks = jwt.PyJWKClient(
            f"https://login.microsoftonline.com/{tenant_id}/discovery/v2.0/keys",
            cache_keys=True, lifespan=3600)

    def validate(self, token: str) -> UserContext:
        try:
            key = self._jwks.get_signing_key_from_jwt(token).key
            claims = jwt.decode(token, key, algorithms=["RS256"], audience=self.audiences, issuer=self.issuer,
                                options={"require": ["exp", "iat", "aud", "iss", "oid"]}, leeway=60)
        except jwt.PyJWTError as exc:
            raise AuthError(f"Invalid token: {exc}") from exc
        scopes = tuple((claims.get("scp") or "").split())
        required = get_settings().required_scope
        if required not in scopes:
            raise AuthError(f"Token lacks the '{required}' scope")
        return UserContext(
            oid=claims["oid"],
            name=claims.get("name") or claims.get("preferred_username") or claims["oid"],
            username=claims.get("preferred_username", ""),
            roles=tuple(claims.get("roles", [])),
            scopes=scopes,
            token=token,
            expires_at=claims.get("exp"),
        )


_validator: TokenValidator | None = None


def get_validator() -> TokenValidator | None:
    global _validator
    s = get_settings()
    if not (s.entra_tenant_id and s.entra_client_id):
        return None
    if _validator is None:
        _validator = TokenValidator(s.entra_tenant_id, s.entra_client_id)
    return _validator


async def authenticate(authorization: str | None) -> UserContext:
    """Validates ``Authorization: Bearer <jwt>``. Raises AuthError when it's missing or invalid."""
    s = get_settings()
    if authorization and authorization.lower().startswith("bearer "):
        validator = get_validator()
        if validator is None:
            raise AuthError("Bearer token sent but Entra ID is not configured")
        # PyJWKClient fetches keys with blocking I/O the first time; keep it off the event loop.
        return await asyncio.to_thread(validator.validate, authorization.split(" ", 1)[1].strip())
    if s.require_auth:
        raise AuthError("Missing bearer token")
    # Local development only (REQUIRE_AUTH=false): a fixed developer identity with configurable roles.
    return UserContext(oid="local-dev", name="local developer", username="dev@localhost",
                       roles=tuple(s.dev_user_roles), scopes=(s.required_scope,), authenticated=False)


def audit(event: str, **fields: Any) -> None:
    """Access audit trail: who, what, which record, decision. Never includes clinical content."""
    user = current_user.get()
    who = f"user={user.oid} roles={','.join(user.roles) or '-'}" if user else "user=-"
    detail = " ".join(f"{k}={v}" for k, v in fields.items())
    log.info("audit event=%s %s %s ts=%d", event, who, detail, int(time.time()))
