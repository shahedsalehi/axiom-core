"""Brief -> PlanSpec compiler (P1-1 Compiler Lite).

Turns a research brief into a Plan-as-Contract DAG: an LLM proposes the task
graph as JSON (load -> backtest -> sweep/walk_forward chains with explicit
columns and dependencies); the schema gate retries at most twice on invalid
JSON; a deterministic template plan covers mock/offline providers.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from . import llm
from .plan_schema import PlanSchemaError, PlanSpec

log = logging.getLogger("axiom.agent.planner")

#: Retry budget for LLM schema errors (initial try + 2 repairs).
MAX_SCHEMA_RETRIES = 2

_PLAN_SYSTEM = """You compile a trading-research brief into a Plan-as-Contract DAG.
Reply with ONLY a JSON object (no markdown, no commentary):

{
  "title": "short plan title",
  "tasks": [
    {
      "id": "load_spy",
      "name": "Load SPY bars",
      "description": "what this step computes",
      "tool": "backtest",
      "tool_args": {"symbol": "SPY", "strategy": "sma_cross"},
      "consumes": [],
      "produces": {"kind": "dataframe", "columns": [{"name": "return_pct", "dtype": "float"}], "grain": "run"},
      "checks": ["columns"],
      "cache_key": ""
    }
  ]
}

Rules:
- Typical chain: data/backtest tasks first, then parameter_sweep / walk_forward / train_test on top, then strategy_compare or portfolio_backtest to synthesize. Later tasks MUST list earlier task ids in "consumes" and may reference their outputs in tool_args with "{{taskId.field}}" refs (e.g. "{{sweep.best_params}}").
- Every {{taskId.field}} ref MUST have taskId in that task's "consumes".
- "tool" must be one of the available agent tools (backtest, parameter_sweep, walk_forward, train_test, strategy_compare, monte_carlo, portfolio_backtest, market_screen, correlation, option_analytics, ...).
- "produces.columns" names the key numeric columns the next task needs (e.g. return_pct, sharpe, max_drawdown_pct, best_params).
- "checks" is a subset of ["columns", "date_monotonic", "no_lookahead", "value_bounds"].
- Keep it small: 3 to 8 tasks. Task ids: alphanumeric, dash/underscore, max 64 chars.
- Do not invent data: every number in the final synthesis must come from a task output."""


def _extract_json(raw: str) -> dict | None:
    from .brief import _extract_json as _brief_extract

    return _brief_extract(raw)


def _template_plan(brief: dict[str, Any]) -> PlanSpec:
    """Deterministic fallback plan (mock/offline providers): load -> backtest
    -> sweep/walk_forward chain over the brief's first symbol/strategy."""
    symbols = [str(s).strip().upper() for s in (brief.get("symbols") or []) if str(s).strip()]
    strategies = [str(s).strip() for s in (brief.get("strategies") or []) if str(s).strip()]
    symbol = symbols[0] if symbols else "SPY"
    strategy = strategies[0] if strategies else "sma_cross"
    title = str(brief.get("title") or "Research")[:200]
    return PlanSpec.from_dict(
        {
            "title": f"DAG: {title}"[:200],
            "brief": {"title": title, "symbols": symbols, "strategies": strategies},
            "tasks": [
                {
                    "id": "baseline",
                    "name": f"Baseline {strategy} on {symbol}",
                    "description": f"Baseline backtest of {strategy} on {symbol}.",
                    "tool": "backtest",
                    "tool_args": {"symbol": symbol, "strategy": strategy},
                    "consumes": [],
                    "produces": {
                        "kind": "dataframe",
                        "columns": [
                            {"name": "return_pct", "dtype": "float"},
                            {"name": "sharpe", "dtype": "float"},
                            {"name": "max_drawdown_pct", "dtype": "float"},
                        ],
                        "grain": "run",
                    },
                    "checks": ["columns", "value_bounds"],
                },
                {
                    "id": "sweep",
                    "name": "Parameter sweep",
                    "description": "Sweep the strategy's main parameter around the baseline.",
                    "tool": "parameter_sweep",
                    "tool_args": {"symbol": symbol, "strategy": strategy},
                    "consumes": ["baseline"],
                    "produces": {
                        "kind": "dataframe",
                        "columns": [
                            {"name": "return_pct", "dtype": "float"},
                            {"name": "sharpe", "dtype": "float"},
                        ],
                        "grain": "param_grid",
                    },
                    "checks": ["columns"],
                },
                {
                    "id": "robustness",
                    "name": "Walk-forward robustness",
                    "description": "Walk-forward validation of the swept configuration.",
                    "tool": "walk_forward",
                    "tool_args": {"symbol": symbol, "strategy": strategy},
                    "consumes": ["sweep"],
                    "produces": {
                        "kind": "dataframe",
                        "columns": [
                            {"name": "oos_return_pct", "dtype": "float"},
                            {"name": "oos_sharpe", "dtype": "float"},
                        ],
                        "grain": "fold",
                    },
                    "checks": ["columns", "date_monotonic"],
                },
            ],
        }
    )


def plan_system() -> str:
    """The plan-compiler system prompt, from the prompt registry (feature #93)."""
    from .prompts import active_body

    return active_body("planner.system", fallback=_PLAN_SYSTEM)


def plan_from_brief(client: Any, brief: dict[str, Any]) -> tuple[PlanSpec, dict[str, Any]]:
    """Compile a brief into a PlanSpec via the LLM.

    Returns (plan, meta) where meta = {repairs: int, fallback: bool}.
    Schema errors are retried at most MAX_SCHEMA_RETRIES times with the
    validation message fed back; mock/offline providers that cannot emit
    JSON get the deterministic template plan.
    """
    brief = brief or {}
    user = (
        "Research brief:\n"
        f"Title: {brief.get('title', '')}\n"
        f"Objective: {brief.get('objective', '')}\n"
        f"Symbols: {', '.join(str(s) for s in (brief.get('symbols') or []))}\n"
        f"Strategies: {', '.join(str(s) for s in (brief.get('strategies') or []))}\n"
        f"Context: {brief.get('context', '')}\n"
        "Reply with the plan JSON only."
    )
    messages = [
        {"role": "system", "content": plan_system()},
        {"role": "user", "content": user},
    ]
    last_error = ""
    for attempt in range(MAX_SCHEMA_RETRIES + 1):
        try:
            reply = llm.call(client, messages, [], role="planner")
        except Exception as exc:  # noqa: BLE001
            last_error = f"LLM call failed: {exc}"
            break
        if reply.get("tool_calls"):
            # mock/dry-run provider: no JSON planning, use the template chain
            log.info("Planner: mock provider, using template plan.")
            return _template_plan(brief), {"repairs": attempt, "fallback": True}
        raw = reply.get("raw") or reply.get("report") or reply.get("content") or ""
        parsed = _extract_json(raw or "")
        if not parsed:
            last_error = "No JSON object found in the planner reply."
        else:
            try:
                plan = PlanSpec.from_dict(parsed)
                return plan, {"repairs": attempt, "fallback": False}
            except PlanSchemaError as exc:
                last_error = str(exc)
        if attempt < MAX_SCHEMA_RETRIES:
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Your plan JSON was rejected by the schema gate: "
                        f"{last_error} Reply with ONLY the corrected JSON object."
                    ),
                }
            )
    log.warning("Planner: schema gate failed (%s); using template plan.", last_error)
    return _template_plan(brief), {"repairs": MAX_SCHEMA_RETRIES, "fallback": True, "error": last_error}


def plan_to_jsonable(plan: PlanSpec) -> dict[str, Any]:
    """PlanSpec -> JSON-safe dict (never raises on odd brief content)."""
    try:
        return json.loads(json.dumps(plan.to_dict(), default=str))
    except (TypeError, ValueError):
        return {"title": plan.title, "tasks": []}
