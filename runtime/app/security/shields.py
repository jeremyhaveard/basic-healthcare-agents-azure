"""Azure AI Content Safety Prompt Shields: detect prompt-injection in untrusted text before an LLM reads it.

Two checks, one API call (``text:shieldPrompt``):
  - userPrompt: direct jailbreak attempts in what the user typed
  - documents:  indirect attacks hidden in content the model will read (uploaded protocol PDFs,
                ClinicalTrials.gov / CDC / Census responses)

Authenticated with the caller's managed identity (Cognitive Services User role); no keys.
Without an endpoint (local dev) shields are skipped and say so.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

from app.config import get_settings

log = logging.getLogger("audit")

API_VERSION = "2024-09-01"
MAX_CHARS = 10_000  # per-field service limit
MAX_DOCS = 5


@dataclass
class ShieldResult:
    checked: bool
    user_attack: bool = False
    document_attack: bool = False
    note: str = ""

    @property
    def attack(self) -> bool:
        return self.user_attack or self.document_attack


_credential = None


def _token() -> str:
    global _credential
    if _credential is None:
        from azure.identity import DefaultAzureCredential

        _credential = DefaultAzureCredential()
    return _credential.get_token("https://cognitiveservices.azure.com/.default").token


async def shield(user_prompt: str = "", documents: list[str] | None = None) -> ShieldResult:
    s = get_settings()
    if not s.content_safety_endpoint:
        return ShieldResult(checked=False, note="Prompt Shields not configured (local development)")
    docs = [d[:MAX_CHARS] for d in (documents or []) if d][:MAX_DOCS]
    body = {"userPrompt": user_prompt[:MAX_CHARS], "documents": docs}
    url = f"{s.content_safety_endpoint.rstrip('/')}/contentsafety/text:shieldPrompt?api-version={API_VERSION}"
    try:
        import asyncio

        token = await asyncio.to_thread(_token)
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(url, json=body, headers={"Authorization": f"Bearer {token}"})
            resp.raise_for_status()
            data = resp.json()
    except Exception as exc:
        log.warning("audit event=shield_error error=%s", type(exc).__name__)
        if s.shields_fail_closed:
            return ShieldResult(checked=True, document_attack=bool(docs), user_attack=bool(user_prompt and not docs),
                                note=f"Prompt Shields unavailable ({type(exc).__name__}); content blocked (fail closed)")
        return ShieldResult(checked=False, note=f"Prompt Shields unavailable ({type(exc).__name__})")
    user = bool(data.get("userPromptAnalysis", {}).get("attackDetected"))
    doc = any(d.get("attackDetected") for d in data.get("documentsAnalysis", []))
    if user or doc:
        log.warning("audit event=prompt_attack_detected user_prompt=%s document=%s", user, doc)
    return ShieldResult(checked=True, user_attack=user, document_attack=doc)
