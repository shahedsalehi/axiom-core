"""Task-tiered LLM routing, budget enforcement, and transient failover (v0.4)."""

from __future__ import annotations

import logging
from typing import Any, Callable

log = logging.getLogger("axiom.agent.router_llm")

TASK_TIERS: dict[str, str] = {
    "extract": "tier1_fast",
    "summarize": "tier1_fast",
    "parse_brief": "tier1_fast",
    "tag": "tier1_fast",
    "research_loop": "tier2_analyst",
    "critic": "tier2_analyst",
    "claim_verify": "tier2_analyst",
    "editorial_prose": "tier3_frontier",
    "debate_moderator": "tier3_frontier",
    "stock_dossier": "tier3_frontier",
    "macro_narrative": "tier3_frontier",
}


def _cfg_dict(cfg: Any) -> dict[str, Any]:
    if cfg is None:
        from .config import AgentConfig

        cfg = AgentConfig()
    return cfg.as_dict() if hasattr(cfg, "as_dict") else dict(cfg or {})


def _quick_cfg_dict(cfg: Any) -> dict[str, Any]:
    if cfg is None:
        from .config import AgentConfig

        cfg = AgentConfig()
    if hasattr(cfg, "quick_config"):
        return cfg.quick_config() or {}
    return {}


def route_model(
    task: str,
    *,
    cfg: Any = None,
    monthly_spend_usd: float | None = None,
) -> dict[str, Any]:
    """Select the appropriate LLM tier for ``task`` and enforce monthly budget."""
    tier = TASK_TIERS.get(str(task or "").strip().lower(), "tier2_analyst")
    base = _cfg_dict(cfg)
    quick = _quick_cfg_dict(cfg)

    budget_usd = 0.0
    if hasattr(cfg, "llm_monthly_budget_usd"):
        budget_usd = float(cfg.llm_monthly_budget_usd() or 0.0)
    elif base.get("llm_monthly_budget_usd") is not None:
        budget_usd = float(base.get("llm_monthly_budget_usd") or 0.0)

    spend = float(monthly_spend_usd) if monthly_spend_usd is not None else 0.0
    budget_status = "ok"
    if budget_usd > 0:
        ratio = spend / budget_usd
        if ratio >= 1.0:
            budget_status = "hard_capped"
        elif ratio >= 0.8:
            budget_status = "soft_warning"

    primary_candidate = {
        "provider": str(base.get("provider") or "mock"),
        "model": str(base.get("model") or ""),
        "base_url": str(base.get("base_url") or ""),
    }
    quick_candidate = (
        {
            "provider": str(quick.get("provider") or primary_candidate["provider"]),
            "model": str(quick.get("model") or primary_candidate["model"]),
            "base_url": str(quick.get("base_url") or primary_candidate["base_url"]),
        }
        if quick
        else dict(primary_candidate)
    )
    local_fallback = {
        "provider": str(base.get("local_provider") or quick_candidate["provider"]),
        "model": str(base.get("local_model") or quick_candidate["model"]),
        "base_url": str(base.get("local_base_url") or quick_candidate["base_url"]),
    }

    if budget_status == "hard_capped":
        chosen = local_fallback
        failover_chain = [local_fallback]
    elif tier == "tier1_fast":
        chosen = quick_candidate
        failover_chain = [quick_candidate, primary_candidate]
    elif tier == "tier2_analyst":
        chosen = quick_candidate if quick else primary_candidate
        failover_chain = [chosen, primary_candidate]
    else:
        chosen = primary_candidate
        failover_chain = [primary_candidate, quick_candidate]

    return {
        "task": task,
        "tier": tier,
        "provider": chosen["provider"],
        "model": chosen["model"],
        "base_url": chosen["base_url"],
        "prompt_cache_enabled": chosen["provider"] in ("anthropic", "openai", "gemini"),
        "budget_status": budget_status,
        "failover_chain": failover_chain,
    }


def _is_transient(exc: Exception) -> bool:
    msg = f"{type(exc).__name__}: {exc}".lower()
    return any(
        needle in msg
        for needle in ("timeout", "timed out", "connection", "429", "rate limit", "500", "502", "503", "504")
    )


def with_failover(
    call_fn: Callable[[dict[str, Any]], Any],
    candidates: list[dict[str, Any]],
) -> tuple[Any, dict[str, Any]]:
    """Invoke ``call_fn(candidate)`` with transient failover across ``candidates``."""
    last_exc: Exception | None = None
    for idx, candidate in enumerate(candidates):
        try:
            return call_fn(candidate), candidate
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            has_next = idx + 1 < len(candidates)
            if has_next and _is_transient(exc):
                log.warning("LLM failover from %s/%s: %s", candidate.get("provider"), candidate.get("model"), exc)
                continue
            raise
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("No LLM candidates provided")
