"""TradingAgents-style risk triad (feature: risk_triage).

For each trade idea in a brief's TRADE PLAN, run a compact 3-way risk
debate (aggressive / conservative / neutral) in ONE LLM call per idea.
Attaches an explicit risk_score (0-10) and sizing recommendation.
"""

from __future__ import annotations

import json
from . import llm
import logging
from typing import Any

log = logging.getLogger(__name__)

RISK_TRIAD_SYSTEM = """You are the risk desk running a TradingAgents-style risk triad for ONE trade idea.
You simulate three personas and then act as risk manager.

Personas (2-4 sentences each, and each must answer the OTHER TWO by name):
- Aggressive: argues for size. Must name the drawdown it is accepting and why the edge
  pays for it. "The setup is clear" is not an argument.
- Conservative: attacks the mechanism -- stop distance against the ATR, correlation with
  what the book already holds, event/earnings risk, liquidity. Name the disqualifier.
- Neutral: proposes the conditional path (half size, scale-in trigger, or wait for a level).

Then as risk manager you output the final risk_score (0-10, 10=most dangerous), sizing,
and verdict. The verdict MUST state the strongest counterargument you could not answer --
if you cannot name one, you have not looked for it.

Sizing policy (follow strictly):
- "skip" only when conservative flags a disqualifier (e.g. stop distance unclear, cannot assess risk, missing critical context).
- "quarter" when risk_score >= 7
- "half" when risk_score >= 4.5
- else "full"

Size from a RISK BUDGET, not from conviction: state the percent of NAV the idea may lose
if the stop is hit (risk_budget_pct), and check that the stop distance and size are
consistent with it. A stop inside one ATR is noise, not risk control.

Reply with ONE JSON object exactly in this shape:
{
  "risk_score": 4.2,
  "sizing": "full" | "half" | "quarter" | "skip",
  "risk_budget_pct": 0.5,
  "aggressive": "position from the aggressive debator",
  "conservative": "position from the conservative debator",
  "neutral": "position from the neutral debator",
  "counter_unanswered": "the strongest objection none of the three could refute",
  "verdict": "1-2 sentence final risk call"
}
Be specific to the idea's symbol/side/levels when possible.
"""

_ALLOWED_SIZING = {"full", "half", "quarter", "skip"}


def _parse_triad(raw: str) -> dict[str, Any]:
    """Extract triad JSON from model text (brace-matching, tolerant of prose)."""
    text = (raw or "").strip()
    start = text.find("{")
    if start == -1:
        return {"_raw": text, "_error": "no JSON found"}
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                chunk = text[start : i + 1]
                try:
                    data = json.loads(chunk)
                    if isinstance(data, dict):
                        data["_raw"] = raw
                        return data
                except json.JSONDecodeError:
                    pass
                start = text.find("{", start + 1)
                if start == -1:
                    break
                depth = 0
    return {"_raw": raw, "_error": "unbalanced JSON"}


def _coerce_risk_score(v: Any) -> float | None:
    try:
        f = float(v) if v is not None else None
        if f is None:
            return None
        if f != f or f in (float("inf"), float("-inf")):
            return None
        # clamp 0-10
        if f < 0:
            f = 0.0
        if f > 10:
            f = 10.0
        return round(f, 1)
    except (TypeError, ValueError):
        return None


def _coerce_sizing(v: Any, risk_score: float | None) -> str:
    s = str(v or "").strip().lower() if v is not None else ""
    if s in _ALLOWED_SIZING:
        return s
    # fallback mapping from risk_score
    if risk_score is None:
        return "half"
    if risk_score >= 7:
        return "quarter"
    if risk_score >= 4.5:
        return "half"
    return "full"


def _idea_symbol(idea: dict) -> str:
    try:
        sym = str(idea.get("symbol") or idea.get("ticker") or "").strip().upper()
        return sym or "UNKNOWN"
    except Exception:
        return "UNKNOWN"


def risk_triad_system() -> str:
    """The risk-triad system prompt, from the prompt registry (feature #93)."""
    from .prompts import active_body

    return active_body("risk.triad", fallback=RISK_TRIAD_SYSTEM)


def run_risk_triad(
    client: Any,
    ideas: list[dict],
    report: str = "",
    brief: dict[str, Any] | None = None,
) -> list[dict]:
    """Run risk triad for each idea. Never raises; per-idea errors isolated."""
    ideas = ideas or []
    if not ideas:
        return []

    # Mock provider: deterministic output, mirroring critic.py
    if getattr(client, "api", "") == "mock":
        out: list[dict] = []
        for idea in ideas:
            try:
                sym = _idea_symbol(idea) if isinstance(idea, dict) else "UNKNOWN"
            except Exception:
                sym = "UNKNOWN"
            out.append(
                {
                    "symbol": sym,
                    "risk_score": 5.0,
                    "sizing": "half",
                    "aggressive": "Mock aggressive: setup is clear, edge justifies full size.",
                    "conservative": "Mock conservative: no disqualifier flagged in mock mode.",
                    "neutral": "Mock neutral: balanced half-size until live risk confirms.",
                    "verdict": "Mock triad: moderate risk, half size recommended.",
                }
            )
        return out

    results: list[dict] = []
    for idea in ideas:
        try:
            if not isinstance(idea, dict):
                raise ValueError(f"idea must be dict, got {type(idea).__name__}")
            sym = _idea_symbol(idea)

            # tolerant side/direction
            side = str(idea.get("side") or idea.get("direction") or "").strip() or "unknown"

            # tolerant numeric context
            def _f(v: Any):
                try:
                    return float(v) if v is not None else None
                except Exception:
                    return None

            payload = {
                "symbol": sym,
                "side": side,
                "entry": idea.get("entry"),
                "stop": idea.get("stop"),
                "target": idea.get("target"),
                "thesis": (idea.get("thesis") or idea.get("rationale") or idea.get("reason") or "")[:600],
                "_raw_idea": {k: v for k, v in idea.items() if k not in ("thesis", "rationale")},
            }

            user_content = (
                f"# TRADE IDEA (JSON)\n{json.dumps(payload, default=str)}\n\n"
                f"# BRIEF CONTEXT\n{json.dumps(brief or {}, default=str)[:1200]}\n\n"
                f"# REPORT EXCERPT\n{(report or '')[:2000]}"
            )
            messages = [
                {"role": "system", "content": risk_triad_system()},
                {"role": "user", "content": user_content},
            ]
            reply = llm.call(client, messages, [], role="risk_triad")
            raw = reply.get("raw") or reply.get("report") or reply.get("content") or ""
            parsed = _parse_triad(raw)

            if parsed.get("_error"):
                raise ValueError(parsed.get("_error", "parse error"))

            rs = _coerce_risk_score(parsed.get("risk_score"))
            if rs is None:
                rs = 5.0
            sizing = _coerce_sizing(parsed.get("sizing"), rs)

            aggressive = str(parsed.get("aggressive") or "").strip()[:500]
            conservative = str(parsed.get("conservative") or "").strip()[:500]
            neutral = str(parsed.get("neutral") or "").strip()[:500]
            verdict = str(parsed.get("verdict") or "").strip()[:800]

            if not aggressive:
                aggressive = "Aggressive: no comment returned."
            if not conservative:
                conservative = "Conservative: no comment returned."
            if not neutral:
                neutral = "Neutral: no comment returned."
            if not verdict:
                verdict = f"Risk score {rs}, sizing {sizing}."

            results.append(
                {
                    "symbol": sym,
                    "risk_score": float(rs),
                    "sizing": sizing,
                    "aggressive": aggressive,
                    "conservative": conservative,
                    "neutral": neutral,
                    "verdict": verdict,
                }
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("risk_triad failed for idea %s: %s", idea if isinstance(idea, dict) else type(idea).__name__, exc)
            try:
                sym = _idea_symbol(idea) if isinstance(idea, dict) else "UNKNOWN"
            except Exception:
                sym = "UNKNOWN"
            results.append({"symbol": sym, "error": str(exc)[:800]})
    return results
