"""Critic cycle (feature #20): a second LLM pass that challenges a research
report's claims and produces a Risk / Caveats addendum.

The critic receives the brief, the final report and a compact digest of the
tool steps, and returns structured JSON:

    {
      "risks": ["...", "..."],
      "caveats": ["...", "..."],
      "strengths": ["...", "..."],
      "score": 0-10,
      "verdict": "short overall assessment"
    }
"""

from __future__ import annotations

import json
import logging
from . import llm
import time
from typing import Any

log = logging.getLogger(__name__)

CRITIC_SYSTEM = """You are the head of research risk at a systematic trading desk.
Your ONLY job: challenge the analyst's report. Find every weak claim, every
metric that could be curve-fitted, every missing cost, and every overstated
conclusion. You do not have new tools - you judge from the evidence shown.

Check these five things explicitly:
1. NUMBERS: does every figure trace to a tool result in the evidence? List any you
   cannot source under "unsupported_claims" -- do not silently pass them.
2. LEVELS: are entry/stop/target absolute prices, or percentages dressed as prices?
   A percentage where a price belongs is a defect.
3. DATA GAPS: is a source missing, stale, or "withheld"? Name it. An idea built on a
   gap is weaker, not neutral.
4. DECISION: does the report commit to a direction, or is it "Hold" because the
   evidence conflicts? Conflict alone is not a reason to Hold; the stronger case wins.
5. MECHANISM: stop distance vs ATR, position size vs risk budget, costs.

Reply with ONE JSON object exactly in this shape:
{
  "risks": ["specific risk 1", "specific risk 2", ...],
  "caveats": ["caveat 1", ...],
  "strengths": ["defensible claim 1", ...],
  "unsupported_claims": ["figure with no tool result behind it", ...],
  "data_gaps": ["source that was missing, stale or withheld", ...],
  "score": 7.5,
  "verdict": "one or two sentences of overall assessment"
}
Be specific and refer to actual numbers/symbols from the report when possible.
Never invent metrics. If you cannot find any risks, say so explicitly."""


def _digest_steps(steps: list[dict], limit: int = 14) -> str:
    out = []
    for s in (steps or [])[-limit:]:
        name = s.get("tool", "?")
        args = s.get("args") or {}
        arg_str = json.dumps(args, default=str)[:240]
        ok = "OK" if s.get("ok") else "ERR"
        out.append(f"- {name}({arg_str}) -> {ok} in {s.get('duration_s', 0):.1f}s")
    return "\n".join(out)


def _parse_critique(raw: str) -> dict[str, Any]:
    """Extract the critique JSON from the model text (tolerant of prose)."""
    text = (raw or "").strip()
    pos = text.find("{")
    if pos == -1:
        return {"_raw": text, "_error": "no JSON found"}
    while pos != -1:
        depth = 0
        in_str = False
        esc = False
        for i in range(pos, len(text)):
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
                    chunk = text[pos : i + 1]
                    try:
                        data = json.loads(chunk)
                        if isinstance(data, dict):
                            data["_raw"] = raw
                            return data
                    except json.JSONDecodeError:
                        pass
                    # This candidate balanced but did not parse. Advance to the
                    # next '{' and rebuild the walk FROM there; the old code kept
                    # the original loop index, so depth and chunk disagreed.
                    break
        pos = text.find("{", pos + 1)
    return {"_raw": raw, "_error": "unbalanced JSON"}


def _as_list(v: Any) -> list[str]:
    if isinstance(v, str):
        return [v] if v.strip() else []
    if isinstance(v, list):
        return [str(x) for x in v if str(x).strip()]
    return []


def critic_system() -> str:
    """The critic system prompt, from the prompt registry (feature #93).

    Falls back to the shipped constant, so an unreadable registry degrades to the
    previous behaviour rather than dropping the critic pass.
    """
    from .prompts import active_body

    return active_body("critic.system", fallback=CRITIC_SYSTEM)


def run_critic(
    client: Any,
    report: str,
    brief: dict[str, Any],
    steps: list[dict],
    max_retries: int = 1,
) -> dict[str, Any]:
    """Run the critic pass. Returns a critique dict (never raises)."""
    if getattr(client, "api", "") == "mock":
        return {
            "risks": [
                "Mock provider: no real LLM reasoning was used, so the report's conclusions are simulated.",
                "Run with a real provider (Settings) for genuine analysis.",
            ],
            "caveats": [
                "All experiments executed on real cached data, but the analysis plan was scripted.",
            ],
            "strengths": [],
            "score": 5.0,
            "verdict": "Mock critic: results are execution-only, not research. Re-run with a real provider.",
            "unsupported_claims": [],
            "data_gaps": ["No real model was used; no claim audit was performed."],
            "provider": "mock",
            "duration_s": 0.0,
        }
    t0 = time.time()
    user = (
        "# RESEARCH BRIEF\n"
        + json.dumps(brief or {}, default=str)[:1500]
        + "\n\n# FINAL REPORT\n"
        + (report or "")[:6000]
        + "\n\n# TOOL STEPS (what the analyst actually ran)\n"
        + _digest_steps(steps)
    )
    messages = [
        {"role": "system", "content": critic_system()},
        {"role": "user", "content": user},
    ]
    last_raw = ""
    for attempt in range(max_retries + 1):
        try:
            reply = llm.call(client, messages, [], role="critic")
            last_raw = reply.get("raw") or reply.get("report") or reply.get("content") or ""
            crit = _parse_critique(last_raw)
            risks = _as_list(crit.get("risks"))
            caveats = _as_list(crit.get("caveats"))
            if crit.get("_error") and not risks and not caveats:
                raise ValueError(crit.get("_error"))
            score = crit.get("score")
            try:
                score = float(score) if score is not None else None
            except (TypeError, ValueError):
                score = None
            return {
                "risks": risks,
                "caveats": caveats,
                "strengths": _as_list(crit.get("strengths")),
                "score": round(score, 1) if score is not None else None,
                "verdict": str(crit.get("verdict", ""))[:500],
                # The prompt asks for these two explicitly; they were parsed and
                # then dropped, so the LLM half of the numbers audit never reached
                # the session or the UI.
                "unsupported_claims": _as_list(crit.get("unsupported_claims")),
                "data_gaps": _as_list(crit.get("data_gaps")),
                "raw": last_raw[:3000],
                "duration_s": round(time.time() - t0, 1),
                "provider": getattr(getattr(client, "cfg", None), "provider", lambda: "")() if callable(getattr(getattr(client, "cfg", None), "provider", None)) else "",
            }
        except Exception as exc:  # noqa: BLE001
            log.warning("Critic attempt %d failed: %s", attempt + 1, exc)
            last_raw = last_raw or str(exc)
    return {
        "risks": [],
        "caveats": [],
        "strengths": [],
        "score": None,
        "verdict": "",
        "unsupported_claims": [],
        "data_gaps": [],
        "error": last_raw[:800],
        "duration_s": round(time.time() - t0, 1),
    }
