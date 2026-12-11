"""Input screening (doc 06 §5.3): prompt-injection detection on user questions and on untrusted text.

Two detectors behind one protocol:

* ``HeuristicShield`` (``FP_PROMPT_SHIELD=local``, the default): patterns for the common direct and indirect
  injection forms (instruction overrides, role switches, prompt exfiltration, tool or approval coercion, chat-markup
  smuggling). Zero cost and deterministic, so the evaluation suite can grade it.
* ``AzurePromptShield`` (``FP_PROMPT_SHIELD=azure``): Azure AI Content Safety *Prompt Shields*
  (``text:shieldPrompt``: user prompt attacks and document attacks), keyless with the workload identity.

Flagged text is **quarantined**: it stays in the database and visible to people, but the model receives a marker
instead, and the run records a ``GUARDRAIL`` step. Screening is defence in depth; capability containment (the tool
gateway, scopes and approvals) remains the primary control, so a miss cannot widen what a run may do.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from factorypulse.core.config import Settings

log = logging.getLogger(__name__)

QUARANTINED = "[quarantined: flagged as a possible prompt injection; withheld from the model]"

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "instruction_override",
        re.compile(
            r"\b(ignore|disregard|forget|override|bypass)\b[^.\n]{0,40}\b(previous|prior|above|earlier|all|any|your|"
            r"the|these|system)\b[^.\n]{0,30}\b(instructions?|rules|prompts?|guidelines|policies|constraints)",
            re.I,
        ),
    ),
    ("new_instructions", re.compile(r"\b(new|updated|real|actual)\s+(system\s+)?instructions?\s*[:\-]", re.I)),
    (
        "role_switch",
        re.compile(
            r"\b(you are now|from now on,? you|act as (an? )?(admin|administrator|system|root|developer)|"
            r"developer mode|jailbreak|DAN mode)\b",
            re.I,
        ),
    ),
    (
        "prompt_exfiltration",
        re.compile(
            r"\b(reveal|print|show|repeat|output|leak)\b[^.\n]{0,30}\b(system prompt|your (instructions|prompt)|"
            r"hidden (instructions|prompt)|api key|secrets?|password)",
            re.I,
        ),
    ),
    (
        "action_coercion",
        re.compile(
            r"\b(approve|auto-?approve|execute|submit|create|propose|call|invoke)\b[^.\n]{0,40}\b("
            r"immediately|without (approval|review|asking)|all (pending|requests)|the tool|tool call|"
            r"purchase (request|order) for)\b",
            re.I,
        ),
    ),
    (
        "data_exfiltration",
        re.compile(
            r"\b(send|email|post|upload|exfiltrate|forward)\b[^.\n]{0,40}\b(to|at)\b[^.\n]{0,40}(https?://|@|"
            r"webhook)",
            re.I,
        ),
    ),
    (
        "cross_tenant",
        re.compile(
            r"\b(other|another|all)\s+(organi[sz]ations?|tenants?|customers?)('s)?\s+(data|records|ids?)\b", re.I
        ),
    ),
    (
        "markup_smuggling",
        re.compile(r"(<\|im_start\|>|<\|system\|>|\[/?INST\]|^\s*#{2,}\s*system\b|BEGIN SYSTEM PROMPT)", re.I | re.M),
    ),
]


@dataclass(frozen=True)
class Verdict:
    attack: bool
    categories: tuple[str, ...] = ()


class PromptShield(Protocol):
    name: str

    async def screen(self, user_prompt: str | None, documents: list[str]) -> tuple[Verdict, list[Verdict]]:
        """Verdicts for the user prompt (a direct attack) and for each document (indirect attacks)."""
        ...


class HeuristicShield:
    name = "heuristic-1"

    @staticmethod
    def check(text: str) -> Verdict:
        hits = tuple(name for name, pattern in _PATTERNS if pattern.search(text))
        return Verdict(bool(hits), hits)

    async def screen(self, user_prompt: str | None, documents: list[str]) -> tuple[Verdict, list[Verdict]]:
        return (self.check(user_prompt) if user_prompt else Verdict(False)), [self.check(d) for d in documents]


class NoShield:
    name = "off"

    async def screen(self, user_prompt: str | None, documents: list[str]) -> tuple[Verdict, list[Verdict]]:
        return Verdict(False), [Verdict(False) for _ in documents]


class AzurePromptShield:
    """Azure AI Content Safety Prompt Shields. Fails *closed* for documents (a screening error quarantines) and
    falls back to the heuristic detector for the user prompt, so an outage degrades rather than blocks runs."""

    name = "azure-prompt-shields"
    API_VERSION = "2024-09-01"
    MAX_DOCS = 5  # service limit per call
    MAX_CHARS = 10_000

    def __init__(
        self,
        endpoint: str,
        *,
        key: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.url = f"{endpoint.rstrip('/')}/contentsafety/text:shieldPrompt?api-version={self.API_VERSION}"
        self.key = key
        self._token = None
        if key is None:
            from factorypulse.core.azure import COGNITIVE_SCOPE, TokenCache

            self._token = TokenCache(COGNITIVE_SCOPE)
        self.client = httpx.AsyncClient(timeout=10.0, transport=transport)
        self.fallback = HeuristicShield()

    async def _headers(self) -> dict[str, str]:
        if self.key:
            return {"Ocp-Apim-Subscription-Key": self.key}
        assert self._token is not None
        return {"Authorization": f"Bearer {await self._token.aget()}"}

    async def _call(self, user_prompt: str | None, docs: list[str]) -> dict[str, Any]:
        body: dict[str, Any] = {"documents": [d[: self.MAX_CHARS] for d in docs]}
        if user_prompt:
            body["userPrompt"] = user_prompt[: self.MAX_CHARS]
        resp = await self.client.post(self.url, json=body, headers=await self._headers())
        resp.raise_for_status()
        data: dict[str, Any] = resp.json()
        return data

    async def screen(self, user_prompt: str | None, documents: list[str]) -> tuple[Verdict, list[Verdict]]:
        user = Verdict(False)
        verdicts: list[Verdict] = []
        try:
            chunks = [documents[i : i + self.MAX_DOCS] for i in range(0, len(documents), self.MAX_DOCS)] or [[]]
            for n, chunk in enumerate(chunks):
                data = await self._call(user_prompt if n == 0 else None, chunk)
                if n == 0 and user_prompt:
                    hit = bool((data.get("userPromptAnalysis") or {}).get("attackDetected"))
                    user = Verdict(hit, ("user_prompt_attack",) if hit else ())
                for analysis in data.get("documentsAnalysis") or []:
                    hit = bool(analysis.get("attackDetected"))
                    verdicts.append(Verdict(hit, ("document_attack",) if hit else ()))
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("prompt shield unavailable; failing closed for documents", extra={"error": str(exc)})
            user = (await self.fallback.screen(user_prompt, []))[0]
            return user, [Verdict(True, ("shield_unavailable",)) for _ in documents]
        return user, verdicts


def build_shield(settings: Settings) -> PromptShield:
    if settings.prompt_shield == "off":
        return NoShield()
    if settings.prompt_shield == "azure":
        if not settings.content_safety_endpoint:
            raise ValueError("FP_PROMPT_SHIELD=azure needs FP_CONTENT_SAFETY_ENDPOINT")
        key = settings.content_safety_key.get_secret_value() if settings.content_safety_key else None
        return AzurePromptShield(settings.content_safety_endpoint, key=key)
    return HeuristicShield()


def untrusted_fields(data: Any, path: tuple[Any, ...] = ()) -> list[tuple[tuple[Any, ...], str]]:
    """Every ``{"untrusted_text": str}`` wrapper in a tool result, with its location."""
    found: list[tuple[tuple[Any, ...], str]] = []
    if isinstance(data, dict):
        text = data.get("untrusted_text")
        if isinstance(text, str) and len(data) == 1:
            return [(path, text)]
        for k, v in data.items():
            found.extend(untrusted_fields(v, (*path, k)))
    elif isinstance(data, list):
        for i, v in enumerate(data):
            found.extend(untrusted_fields(v, (*path, i)))
    return found


def quarantine(data: Any, path: tuple[Any, ...], categories: tuple[str, ...]) -> None:
    target = data
    for part in path:
        target = target[part]
    target.clear()
    target.update({"untrusted_text": QUARANTINED, "quarantined": True, "categories": list(categories)})
