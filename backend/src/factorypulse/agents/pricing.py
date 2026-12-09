"""Versioned model price table (USD per 1k tokens) for cost accounting (doc 06 §8). Free tiers and local
models cost nothing; paid prices are list prices at the table's date and are configuration, not billing."""

from __future__ import annotations

from factorypulse.agents.llm import Usage

PRICE_TABLE_VERSION = "2026-12"
PRICES: dict[str, tuple[float, float]] = {
    # model: (input per 1k tokens, output per 1k tokens)
    "gpt-4.1": (0.002, 0.008),
    "gpt-4.1-mini": (0.0004, 0.0016),
    "gpt-4o-mini": (0.00015, 0.0006),
}


FREE_PROVIDERS = ("playbook", "github", "ollama")


def cost_usd(model: str, usage: Usage, provider: str = "openai") -> float:
    """Free (GitHub Models), local (Ollama, playbook) and unknown models are 0."""
    if provider in FREE_PROVIDERS:
        return 0.0
    key = model.split("/")[-1]
    inp, out = PRICES.get(key, (0.0, 0.0))
    return round(usage.prompt_tokens / 1000 * inp + usage.completion_tokens / 1000 * out, 6)
