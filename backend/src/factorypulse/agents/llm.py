"""The ``ChatModel`` adapter (ADR-0007): one interface over GitHub Models, Ollama, OpenAI and Azure OpenAI, plus a
scripted fake for tests and a deterministic offline playbook (``agents/playbook.py``) for zero-cost demos.

Messages use the OpenAI chat format, which all supported providers accept.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from factorypulse.core.config import Settings

log = logging.getLogger(__name__)

Message = dict[str, Any]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0


@dataclass(frozen=True)
class ChatResponse:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    model: str = ""


@dataclass(frozen=True)
class ToolSchema:
    name: str
    description: str
    parameters: dict[str, Any]


class ModelError(Exception):
    def __init__(self, message: str, *, retryable: bool = False, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after


class ChatModel(Protocol):
    name: str

    async def complete(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSchema],
        *,
        response_schema: dict[str, Any] | None = None,
        max_tokens: int = 2000,
    ) -> ChatResponse: ...


def assistant_message(response: ChatResponse) -> Message:
    """The assistant turn to append to the transcript after ``response``."""
    msg: Message = {"role": "assistant", "content": response.content}
    if response.tool_calls:
        msg["tool_calls"] = [
            {
                "id": c.id,
                "type": "function",
                "function": {"name": c.name, "arguments": json.dumps(c.arguments, separators=(",", ":"))},
            }
            for c in response.tool_calls
        ]
    return msg


# ------------------------------------------------------------------ OpenAI-compatible providers

DEFAULTS: dict[str, tuple[str, str]] = {
    # provider: (base url, model)
    "github": ("https://models.github.ai/inference", "openai/gpt-4.1-mini"),
    "ollama": ("http://localhost:11434/v1", "llama3.1:8b"),
    "openai": ("https://api.openai.com/v1", "gpt-4.1-mini"),
}


class OpenAICompatibleChatModel:
    """Chat Completions over HTTP with tool calling and JSON-schema output. Retries 429/5xx with exponential
    backoff and jitter, honouring ``Retry-After`` (doc 06 §4)."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str | None,
        azure_api_version: str | None = None,
        timeout_s: float = 60.0,
        max_retries: int = 4,
        transport: httpx.AsyncBaseTransport | None = None,
        token_provider: Callable[[], Awaitable[str]] | None = None,
    ) -> None:
        # token_provider: keyless Azure OpenAI (Entra bearer token per request, refreshed by the provider).
        self.token_provider = token_provider
        self.model = model
        self.name = model
        self.max_retries = max_retries
        headers = {"Content-Type": "application/json"}
        if azure_api_version:
            self.url = f"{base_url.rstrip('/')}/openai/deployments/{model}/chat/completions"
            self.params = {"api-version": azure_api_version}
            if api_key:
                headers["api-key"] = api_key
        else:
            self.url = f"{base_url.rstrip('/')}/chat/completions"
            self.params = {}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
        self.client = httpx.AsyncClient(headers=headers, timeout=timeout_s, transport=transport)

    async def aclose(self) -> None:
        await self.client.aclose()

    async def complete(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSchema],
        *,
        response_schema: dict[str, Any] | None = None,
        max_tokens: int = 2000,
    ) -> ChatResponse:
        body: dict[str, Any] = {"model": self.model, "messages": list(messages), "max_tokens": max_tokens}
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {"name": t.name, "description": t.description, "parameters": t.parameters},
                }
                for t in tools
            ]
        if response_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "findings", "schema": response_schema, "strict": False},
            }
        data = await self._post(body)
        try:
            choice = data["choices"][0]["message"]
            calls = [
                ToolCall(
                    id=c["id"],
                    name=c["function"]["name"],
                    arguments=_parse_arguments(c["function"].get("arguments")),
                )
                for c in choice.get("tool_calls") or []
            ]
            usage = data.get("usage") or {}
            return ChatResponse(
                content=choice.get("content"),
                tool_calls=calls,
                usage=Usage(int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))),
                model=str(data.get("model") or self.model),
            )
        except (KeyError, IndexError, TypeError) as exc:
            raise ModelError(f"malformed model response: {exc}") from exc

    async def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(self.max_retries + 1):
            try:
                headers = {"Authorization": f"Bearer {await self.token_provider()}"} if self.token_provider else None
                resp = await self.client.post(self.url, params=self.params, json=body, headers=headers)
            except httpx.TransportError as exc:
                error = ModelError(f"transport error: {exc}", retryable=True)
            else:
                if resp.status_code < 400:
                    result: dict[str, Any] = resp.json()
                    return result
                retryable = resp.status_code == 429 or resp.status_code >= 500
                retry_after = _retry_after(resp)
                error = ModelError(
                    f"model endpoint returned {resp.status_code}: {resp.text[:300]}",
                    retryable=retryable,
                    retry_after=retry_after,
                )
            if not error.retryable or attempt == self.max_retries:
                raise error
            delay = error.retry_after or min(30.0, 2**attempt) * (0.5 + random.random())  # noqa: S311
            log.warning("model call retry", extra={"attempt": attempt + 1, "delay_s": round(delay, 2)})
            await asyncio.sleep(delay)
        raise AssertionError("unreachable")


def _parse_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {"__unparseable__": str(raw)[:500]}
    return parsed if isinstance(parsed, dict) else {"__unparseable__": str(raw)[:500]}


def _retry_after(resp: httpx.Response) -> float | None:
    value = resp.headers.get("retry-after")
    try:
        return min(60.0, float(value)) if value else None
    except ValueError:
        return None


# ------------------------------------------------------------------ test double

Script = ChatResponse | Callable[[Sequence[Message], Sequence[ToolSchema]], ChatResponse]


class ScriptedChatModel:
    """Returns pre-programmed responses in order (callables receive the transcript). Records every call."""

    def __init__(self, script: Sequence[Script], name: str = "scripted") -> None:
        self.script = list(script)
        self.name = name
        self.calls: list[tuple[list[Message], list[ToolSchema]]] = []

    async def complete(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSchema],
        *,
        response_schema: dict[str, Any] | None = None,
        max_tokens: int = 2000,
    ) -> ChatResponse:
        self.calls.append((list(messages), list(tools)))
        if not self.script:
            raise ModelError("script exhausted")
        step = self.script.pop(0)
        return step(messages, tools) if callable(step) else step


def build_model(settings: Settings) -> ChatModel:
    """The configured provider. ``playbook`` needs no network or key."""
    provider = settings.llm_provider
    if provider == "playbook":
        from factorypulse.agents.playbook import PlaybookChatModel

        return PlaybookChatModel()
    key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else None
    if provider == "azure_openai":
        if not settings.llm_base_url or not settings.llm_model:
            raise ValueError("azure_openai needs FP_LLM_BASE_URL and FP_LLM_MODEL (the deployment name)")
        token_provider = None
        if settings.llm_auth == "entra":
            # Local authentication is disabled on the account (infra/modules/ai): the managed identity holds
            # "Cognitive Services OpenAI User" instead of a key.
            from factorypulse.core.azure import COGNITIVE_SCOPE, TokenCache

            token_provider, key = TokenCache(COGNITIVE_SCOPE).aget, None
        return OpenAICompatibleChatModel(
            base_url=settings.llm_base_url,
            model=settings.llm_model,
            api_key=key,
            azure_api_version=settings.llm_api_version,
            timeout_s=settings.llm_timeout_s,
            token_provider=token_provider,
        )
    base, model = DEFAULTS[provider]
    if provider in ("github", "openai") and not key:
        raise ValueError(f"{provider} needs FP_LLM_API_KEY")
    return OpenAICompatibleChatModel(
        base_url=settings.llm_base_url or base,
        model=settings.llm_model or model,
        api_key=key,
        timeout_s=settings.llm_timeout_s,
    )
