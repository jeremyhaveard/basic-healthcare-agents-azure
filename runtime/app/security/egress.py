"""Outbound-call allowlists: each agent's HTTP client can only reach the hosts it needs.

Prompt injection usually needs a way to send data *out* (a URL the model was tricked into fetching).
Tools never take arbitrary URLs, and on top of that every tool HTTP client refuses any host that isn't
on its allowlist, so even a buggy or manipulated tool call can't exfiltrate data.
(Network-level egress control, e.g. Azure Firewall, is the production complement; it costs ~$900/month.)
"""

from __future__ import annotations

import logging

import httpx

from app.config import get_settings

log = logging.getLogger("audit")

ALLOWED_HOSTS = {
    "trials": {"clinicaltrials.gov"},
    "pophealth": {"data.cdc.gov", "api.census.gov", "api.censusreporter.org"},
}


class EgressDenied(httpx.HTTPError):
    pass


def guarded_client(owner: str, **kwargs) -> httpx.AsyncClient:
    """An httpx client that only talks to ``ALLOWED_HOSTS[owner]`` over HTTPS."""
    allowed = ALLOWED_HOSTS[owner]

    async def check(request: httpx.Request) -> None:
        host = request.url.host
        if request.url.scheme != "https" or host not in allowed:
            log.warning("audit event=egress_denied owner=%s host=%s", owner, host)
            raise EgressDenied(f"Egress to {request.url.scheme}://{host} is not allowed for {owner}")

    kwargs.setdefault("timeout", get_settings().http_timeout_seconds)
    return httpx.AsyncClient(event_hooks={"request": [check]}, follow_redirects=False, **kwargs)
