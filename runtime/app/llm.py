"""Thin LLM client: Azure OpenAI chat completions with tool calling.

Every agent and the orchestrator use this one interface, so swapping the model
(or provider) is a config change. When no endpoint is configured the agents run
in *mock* mode: deterministic, keyword-based routing so the whole A2A flow
can be demoed and tested without any model.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.config import get_settings

log = logging.getLogger(__name__)


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class LLMReply:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    raw_message: dict[str, Any] = field(default_factory=dict)


class LLMClient:
    def __init__(self) -> None:
        from openai import AsyncAzureOpenAI

        s = get_settings()
        kwargs: dict[str, Any] = {
            "azure_endpoint": s.azure_openai_endpoint,
            "api_version": s.azure_openai_api_version,
        }
        if s.azure_openai_api_key:
            kwargs["api_key"] = s.azure_openai_api_key
        else:
            from azure.identity import DefaultAzureCredential, get_bearer_token_provider

            kwargs["azure_ad_token_provider"] = get_bearer_token_provider(
                DefaultAzureCredential(), "https://cognitiveservices.azure.com/.default"
            )
        self._client = AsyncAzureOpenAI(**kwargs)
        self._deployment = s.azure_openai_deployment
        self._api_version = s.azure_openai_api_version
        self._reasoning_effort = s.azure_openai_reasoning_effort
        self._endpoint = s.azure_openai_endpoint.rstrip("/") + "/"

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        trace: Trace | None = None,
        step: str = "",
    ) -> LLMReply:
        """One chat-completions call. ``trace`` receives the full request and response (for the UI)."""
        # Snapshot now: callers keep appending to ``messages`` after this call.
        request = {
            "deployment": self._deployment,
            "api_version": self._api_version,
            "reasoning_effort": self._reasoning_effort or None,
            "endpoint": f"{self._endpoint}openai/deployments/{self._deployment}/chat/completions",
            "messages": _json_safe(messages),
            "tools": _json_safe(tools or []),
        }
        started = time.perf_counter()
        try:
            resp = await self._client.chat.completions.create(
                model=self._deployment,
                messages=messages,
                tools=tools or None,
                # No temperature: gpt-5 family reasoning models only accept the default.
                **({"reasoning_effort": self._reasoning_effort} if self._reasoning_effort else {}),
            )
        except Exception as exc:
            if trace:
                await _safe_trace(trace, {"step": step, "request": request, "error": f"{type(exc).__name__}: {exc}",
                                          "duration_ms": round((time.perf_counter() - started) * 1000)})
            raise
        msg = resp.choices[0].message
        calls = []
        for tc in msg.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append(ToolCall(id=tc.id, name=tc.function.name, arguments=args))
        raw = msg.model_dump(exclude_none=True)
        if trace:
            await _safe_trace(trace, {
                "step": step,
                "request": request,
                "response": {
                    "id": resp.id,
                    "model": resp.model,
                    "finish_reason": resp.choices[0].finish_reason,
                    "message": _json_safe(raw),
                },
                "usage": resp.usage.model_dump(exclude_none=True) if resp.usage else None,
                "duration_ms": round((time.perf_counter() - started) * 1000),
            })
        return LLMReply(content=msg.content, tool_calls=calls, raw_message=raw)


# Receives one dict per LLM call: request (messages, tools), response, usage, timing.
Trace = Callable[[dict[str, Any]], Awaitable[None]]


async def _safe_trace(trace: Trace, event: dict[str, Any]) -> None:
    try:
        await trace(event)
    except Exception:  # tracing must never break the agent
        log.exception("LLM trace failed")


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


_client: LLMClient | None = None


def get_llm() -> LLMClient | None:
    """Returns the shared LLM client, or None in mock mode."""
    global _client
    if get_settings().effective_llm_provider == "mock":
        return None
    if _client is None:
        _client = LLMClient()
    return _client
