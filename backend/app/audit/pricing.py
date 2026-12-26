"""Token accounting and cost estimation for the audit ledger (audit plan §4.2).

Two jobs:

*Token usage*
    Read whatever the provider reported. The three APIs Axiom speaks disagree on
    the field names (OpenAI ``prompt_tokens``/``completion_tokens``, Anthropic
    ``input_tokens``/``output_tokens``, Gemini
    ``usageMetadata.promptTokenCount``/``candidatesTokenCount``), so
    :func:`extract_usage` normalizes all three.

*Estimation*
    Most local servers (LM Studio, Ollama, llama.cpp, Unsloth) report **no** usage
    at all. Rather than store zero — which would silently understate a run's cost
    and hide that we do not know — we estimate ``chars // 4`` and set
    ``tokens_estimated`` so a reader can tell measured from guessed.

*Cost*
    A small static price table. An unknown or local model costs 0.0 and is never
    guessed: inventing a price would be worse than reporting none. Prices are USD
    per **1,000** tokens.
"""

from __future__ import annotations

import json
from typing import Any

#: ``model_prefix -> (usd_per_1k_prompt, usd_per_1k_completion)``. Matched by
#: ``startswith`` against the configured model id (case-insensitive), longest
#: prefix first, so ``gpt-4o-mini`` wins over ``gpt-4o``.
PRICES: dict[str, tuple[float, float]] = {
    # OpenAI
    "gpt-4o-mini": (0.00015, 0.0006),
    "gpt-4o": (0.0025, 0.01),
    "gpt-4.1-mini": (0.0004, 0.0016),
    "gpt-4.1": (0.002, 0.008),
    "gpt-4-turbo": (0.01, 0.03),
    "gpt-3.5": (0.0005, 0.0015),
    "o1-mini": (0.0011, 0.0044),
    "o1": (0.015, 0.06),
    # Anthropic
    "claude-3-5-haiku": (0.0008, 0.004),
    "claude-3-5-sonnet": (0.003, 0.015),
    "claude-3-opus": (0.015, 0.075),
    "claude-sonnet-4": (0.003, 0.015),
    "claude-opus-4": (0.015, 0.075),
    "claude-3-haiku": (0.00025, 0.00125),
    # Google
    "gemini-2.0-flash": (0.0001, 0.0004),
    "gemini-1.5-flash": (0.000075, 0.0003),
    "gemini-1.5-pro": (0.00125, 0.005),
    "gemini-2.5-flash": (0.0003, 0.0025),
    "gemini-2.5-pro": (0.00125, 0.01),
}

#: Providers whose calls are free by construction (a local server) — recorded as
#: 0.0 with confidence, unlike an unknown cloud model which is 0.0 with a caveat.
LOCAL_PROVIDERS = frozenset(
    {"ollama", "lmstudio", "llamacpp", "unsloth", "custom", "mock"}
)

#: Fallback chars-per-token ratio for estimation. English prose with JSON
#: punctuation sits near 4; tool schemas push it lower, so this is a floor that
#: slightly *under*-estimates rather than over-reports.
CHARS_PER_TOKEN = 4


def _as_int(value: Any) -> int:
    """Coerce a provider token count to a non-negative int (0 when unusable)."""
    if isinstance(value, bool):
        return 0
    try:
        n = int(value)
    except (TypeError, ValueError):
        return 0
    return n if n > 0 else 0


def extract_usage(data: Any) -> dict[str, int]:
    """Normalize a provider response's token usage.

    Returns ``{prompt, completion, total, found}`` where ``found`` is 1 when the
    provider actually reported numbers. Never raises: an exotic payload yields
    ``{0,0,0,0}`` and the caller falls back to estimation.
    """
    out = {"prompt": 0, "completion": 0, "total": 0, "found": 0}
    if not isinstance(data, dict):
        return out

    # OpenAI-compatible (also most local OpenAI servers when they bother)
    usage = data.get("usage")
    if isinstance(usage, dict):
        out["prompt"] = _as_int(usage.get("prompt_tokens") or usage.get("input_tokens"))
        out["completion"] = _as_int(
            usage.get("completion_tokens") or usage.get("output_tokens")
        )
        out["total"] = _as_int(usage.get("total_tokens"))

    # Anthropic: usage is the same key name but only input/output
    if not out["prompt"] and not out["completion"]:
        for key in ("usage", "usageMetadata"):
            block = data.get(key)
            if isinstance(block, dict):
                out["prompt"] = out["prompt"] or _as_int(
                    block.get("input_tokens") or block.get("promptTokenCount")
                )
                out["completion"] = out["completion"] or _as_int(
                    block.get("output_tokens") or block.get("candidatesTokenCount")
                )
                out["total"] = out["total"] or _as_int(block.get("totalTokenCount"))

    # Gemini reports usageMetadata as a sibling of candidates
    meta = data.get("usageMetadata")
    if isinstance(meta, dict):
        out["prompt"] = out["prompt"] or _as_int(meta.get("promptTokenCount"))
        out["completion"] = out["completion"] or _as_int(meta.get("candidatesTokenCount"))
        out["total"] = out["total"] or _as_int(meta.get("totalTokenCount"))

    if out["total"] == 0 and (out["prompt"] or out["completion"]):
        out["total"] = out["prompt"] + out["completion"]
    out["found"] = 1 if (out["prompt"] or out["completion"] or out["total"]) else 0
    return out


def estimate_tokens(text: Any) -> int:
    """Estimate a token count from text length (0 for empty/unusable input)."""
    if text is None:
        return 0
    if not isinstance(text, str):
        try:
            text = json.dumps(text, default=str)
        except (TypeError, ValueError):
            text = str(text)
    return max(0, len(text) // CHARS_PER_TOKEN)


def estimate_call_tokens(request: Any, response: Any) -> tuple[int, int]:
    """``(prompt, completion)`` estimates from the raw request/response bodies."""
    return estimate_tokens(request), estimate_tokens(response)


def price_for(model: str, provider: str = "") -> tuple[float, float] | None:
    """``(prompt, completion)`` USD per 1k tokens, or None when unknown.

    Local providers are *known free* (0.0, 0.0) rather than unknown, so a local
    run reports ``cost_usd = 0.0`` honestly while a never-seen cloud model
    reports 0.0 with ``tokens_estimated`` reminding the reader we guessed.
    """
    p = (provider or "").strip().lower()
    if p in LOCAL_PROVIDERS:
        return (0.0, 0.0)
    m = (model or "").strip().lower()
    if not m:
        return None
    best: tuple[float, float] | None = None
    best_len = -1
    for prefix, price in PRICES.items():
        if m.startswith(prefix) and len(prefix) > best_len:
            best, best_len = price, len(prefix)
    return best


def cost_usd(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    provider: str = "",
) -> float:
    """Cost of one call in USD (0.0 when the model or price is unknown)."""
    price = price_for(model, provider)
    if price is None:
        return 0.0
    p_rate, c_rate = price
    try:
        total = (max(0, int(prompt_tokens)) / 1000.0) * p_rate + (
            max(0, int(completion_tokens)) / 1000.0
        ) * c_rate
    except (TypeError, ValueError):
        return 0.0
    if total != total or total in (float("inf"), float("-inf")):
        return 0.0
    return round(total, 8)
