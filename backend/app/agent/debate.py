"""Adversarial bull/bear debate over a finished research report
(TradingAgents-style, after TauricResearch/TradingAgents' researcher debate).

After the main research agent has produced its report + ## TRADE PLAN, this
module runs a short structured debate over the ALREADY-GATHERED evidence --
no new tool calls, 3-6 LLM calls total:

  Round r:  (a) the bull researcher argues FOR the proposed trades,
            (b) the bear researcher steelmans the case to short/stand aside,
            (c) a neutral research manager summarizes the exchange, picks a
                stance, and may stop the debate early ("continue": false).

  Round 2+ injects the previous round's manager summary into every prompt so
  the debate converges instead of repeating itself.

Optional ``episodes`` (pre-formatted markdown of PAST debate outcomes, e.g.
"Last week the bull was wrong on NVDA") is injected into the personas' user
prompts under ``## Your track record so far``, making the debate outcome-aware.
Pass a single string to share one block with BOTH personas, or a dict shaped
``{"bull": "<markdown>", "bear": "<markdown>"}`` to give each side its OWN
per-role track record (per-agent episodic memory); a missing role key degrades
to no block for that persona.

Public entry point: :func:`run_debate` -- never raises; on total failure it
returns ``{"error": ..., "rounds": 0}``. Complements panel.py (which runs a
parallel whole-brief consensus across models): this is the lightweight,
single-model post-report challenge pass for morning/weekly briefs.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

log = logging.getLogger(__name__)

MAX_ROUNDS = 3       # hard cap so a bad caller can't burn 20 LLM calls
REPORT_CHARS = 4000  # report excerpt shown to every participant
BRIEF_CHARS = 1500   # brief JSON excerpt (mirrors critic)

STANCES = ("bullish", "bearish", "mixed")

BULL_SYSTEM = """You are the bull researcher at a systematic trading desk.
Your ONLY job: argue FOR the proposed trades using ONLY the evidence shown
(brief, report excerpt, tool steps). Be specific -- cite numbers, symbols and
dates from the evidence. Steelman the long case; never invent metrics.

How to argue (all five are expected):
1. OPEN by naming the bear's strongest point from the previous round and either
   rebutting it with a number from the evidence or CONCEDING it outright. A case
   that concedes nothing is advocacy, not analysis.
2. Aim at the setup, not the story: what exactly pays, over what horizon, and at
   which level is the idea wrong?
3. Prefer 2-3 sharp arguments to a list of ten. Each must cite a number or a date
   that appears in the evidence.
4. If the evidence is genuinely mixed, say so and state what would resolve it.
5. NEVER introduce a number that is not in the evidence. The claim linter checks.

Reply with ONE JSON object exactly in this shape:
{
  "rebuts": "the bear's point you are answering, in one line",
  "concedes": "the one bear point that stands (or \"none\" if truly none)",
  "arguments": ["specific bullish argument 1", "specific bullish argument 2"],
  "key_evidence": ["evidence item you rely on", ...],
  "confidence": 7
}
"confidence" is your 0-10 conviction in the bull case."""

BEAR_SYSTEM = """You are the bear researcher at a systematic trading desk.
Your ONLY job: argue AGAINST the proposed trades using ONLY the evidence shown
(brief, report excerpt, tool steps). Steelman the case to short or stand
aside -- curve-fit risk, drawdowns, costs, regime shifts, weak evidence.
Cite numbers/symbols from the evidence; never invent metrics.

How to argue (all five are expected):
1. OPEN by naming the bull's strongest point from the previous round and either
   rebutting it with a number from the evidence or CONCEDING it outright.
2. Attack the mechanism: stop too tight for the ATR, entry chasing an extended
   move, a sample too short to support the Sharpe, costs that eat the edge.
3. Prefer 2-3 sharp arguments to a list of ten. Each must cite a number or a date
   that appears in the evidence.
4. If the evidence is genuinely strong, say so and state what would still go wrong.
5. NEVER introduce a number that is not in the evidence. The claim linter checks.

Reply with ONE JSON object exactly in this shape:
{
  "rebuts": "the bull's point you are answering, in one line",
  "concedes": "the one bull point that stands (or \"none\" if truly none)",
  "arguments": ["specific bearish argument 1", "specific bearish argument 2"],
  "key_evidence": ["evidence item you rely on", ...],
  "confidence": 7
}
"confidence" is your 0-10 conviction in the bear case."""

MANAGER_SYSTEM = """You are the neutral research manager at a systematic
trading desk judging a bull-vs-bear debate over a research report. Weigh both
sides ONLY on the evidence they cite; reward specificity, punish hand-waving.

Reply with ONE JSON object exactly in this shape:
{
  "summary": "2-5 sentence synthesis of the exchange",
  "stance": "bullish|bearish|mixed",
  "strongest_bull": "one line",
  "strongest_bear": "one line",
  "confidence_delta": 0.3,
  "continue": true
}
"confidence_delta" is the NET tilt from the debate, -1..+1 (positive = the
bull side won). Set "continue" to false to end the debate after this round
(when further rounds would not change the conclusion)."""


def _digest_steps(steps: list[dict], limit: int = 14) -> str:
    out = []
    for s in (steps or [])[-limit:]:
        name = s.get("tool", "?")
        args = s.get("args") or {}
        arg_str = json.dumps(args, default=str)[:240]
        ok = "OK" if s.get("ok") else "ERR"
        out.append(f"- {name}({arg_str}) -> {ok} in {s.get('duration_s', 0):.1f}s")
    return "\n".join(out)


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    """Extract the FIRST balanced {...} JSON object from model text (tolerant
    of surrounding prose/fences; nested braces inside strings are fine).
    Returns None when nothing parses (e.g. trailing commas). Same
    brace-matching approach as critic._parse_critique."""
    text = (raw or "").strip()
    start = text.find("{")
    while start != -1:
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
                    try:
                        data = json.loads(text[start : i + 1])
                        if isinstance(data, dict):
                            return data
                    except json.JSONDecodeError:
                        pass
                    break
        start = text.find("{", start + 1)
    return None


def _as_list(v: Any) -> list[str]:
    if isinstance(v, str):
        return [v] if v.strip() else []
    if isinstance(v, list):
        return [str(x) for x in v if str(x).strip()]
    return []


def _clamp_f(v: Any, lo: float, hi: float) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return max(lo, min(hi, f))


def _provider_name(client: Any) -> str:
    prov = getattr(getattr(client, "cfg", None), "provider", None)
    try:
        return prov() if callable(prov) else str(prov or "")
    except Exception:  # noqa: BLE001
        return ""


def _evidence_block(
    report: str,
    brief: dict[str, Any],
    steps: list[dict],
    trade_plan: list[dict] | None,
) -> str:
    compact = [
        {
            k: p.get(k)
            for k in ("symbol", "side", "entry", "stop", "target")
        }
        for p in (trade_plan or [])
        if isinstance(p, dict)
    ]
    return (
        "# RESEARCH BRIEF\n"
        + json.dumps(brief or {}, default=str)[:BRIEF_CHARS]
        + "\n\n# FINAL REPORT (excerpt)\n"
        + (report or "")[:REPORT_CHARS]
        + "\n\n# PROPOSED TRADE PLAN\n"
        + (json.dumps({"ideas": compact}, default=str) if compact else "(none)")
        + "\n\n# TOOL STEPS (evidence gathered)\n"
        + (_digest_steps(steps) or "(none)")
        + _economy_section()
    )


def _economy_section() -> str:
    """The economic simulator's state, appended to the shared evidence block.

    Placed in ``_evidence_block`` rather than in each persona's prompt on purpose: bull,
    bear and manager all read this same string, so a debate about the same report cannot
    disagree about what the model said the economy was doing. Giving each persona its own
    copy would let them diverge.

    Three properties this must keep, all of which matter because a debate is
    user-triggered and time-bounded:

    * **No network and no LLM call.** ``macro_block`` reads a cached calibration and runs
      deterministic arithmetic, so it cannot stall for the 75 seconds an uncached FRED
      fetch costs, and it cannot fail on a missing API key.
    * **Bounded.** ~800 characters, versus the multi-thousand-character brief above it.
      The debate already carries a report, a brief, a trade plan and 14 tool steps.
    * **Labelled as simulated.** The block says MODEL OUTPUT in its own heading, so a
      debater cannot cite it as released data — which is exactly the misreading a
      plausible-looking number invites.

    Returns ``""`` when the simulator is unavailable, so a debate never fails over an
    optional section.
    """
    try:
        from ..econ.brief import macro_block

        block = macro_block()
    except Exception as exc:  # noqa: BLE001 - never worth failing a debate
        log.warning("debate: economy section unavailable: %s", exc)
        return ""
    if not block:
        return ""
    return "\n\n# ECONOMIC MODEL STATE (simulated, not observed data)\n" + block


def _chat_text(client: Any, system: str, user: str, *, role: str = "debate", round_no: int = 0) -> str:
    """One LLM call. Returns '' on any failure (never raises).

    ``role``/``round_no`` are audit attribution only: they let the ledger say
    "the bear's round-2 argument" instead of an anonymous LLM call, which is what
    makes a debate readable months later.
    """
    from .llm import call as llm_call

    try:
        reply = llm_call(
            client,
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            [],
            role=role,
            round=round_no,
        )
        return str(reply.get("raw") or reply.get("report") or reply.get("content") or "")
    except Exception as exc:  # noqa: BLE001
        log.warning("debate LLM call failed: %s", exc)
        return ""


def _normalize_side(raw: str) -> dict[str, Any]:
    """Normalize a persona reply into the documented per-round shape."""
    data = _parse_json_object(raw)
    if data is None:
        text = (raw or "").strip()
        return {
            "arguments": [text[:400]] if text else [],
            "key_evidence": [],
            "confidence": None,
            "rebuts": "",
            "concedes": "",
        }
    return {
        "arguments": _as_list(data.get("arguments")),
        "key_evidence": _as_list(data.get("key_evidence")),
        "confidence": _clamp_f(data.get("confidence"), 0.0, 10.0),
        # The debate's value is whether it MOVED: a side that names the opposing point and
        # concedes one is doing analysis; a side that only lists its own case is advocacy.
        "rebuts": str(data.get("rebuts") or "").strip()[:400],
        "concedes": str(data.get("concedes") or "").strip()[:400],
    }


def _persona_user(evidence: str, episodes: str | dict, prior_summary: str, role: str, rnd: int) -> str:
    parts = ["# EVIDENCE (your only source of truth)\n" + evidence]
    try:
        if isinstance(episodes, dict):
            track = str(episodes.get(role) or "").strip()
        else:
            track = str(episodes or "").strip()
    except Exception:  # noqa: BLE001
        track = ""
    if track:
        parts.append("## Your track record so far\n" + track)
    if prior_summary:
        parts.append(
            "## Previous round — manager summary\n"
            + prior_summary
            + "\nRespond to the opposing side's strongest points; converge where the evidence forces it."
        )
    parts.append(
        f"Give your ROUND {rnd} {role} case as ONE strict JSON object "
        '(no fences, no prose): {"rebuts": "...", "concedes": "...", "arguments": [...], '
        '"key_evidence": [...], "confidence": <0-10>}'
    )
    return "\n\n".join(parts)


def _manager_user(evidence: str, bull: dict, bear: dict, prior_summary: str, rnd: int) -> str:
    parts = ["# EVIDENCE\n" + evidence]
    if prior_summary:
        parts.append(f"# YOUR ROUND {rnd - 1} SUMMARY\n{prior_summary}")
    parts.append("# ROUND %d — BULL\n%s" % (rnd, json.dumps(bull, default=str)))
    parts.append("# ROUND %d — BEAR\n%s" % (rnd, json.dumps(bear, default=str)))
    parts.append("Reply with ONE strict JSON object (no fences, no prose).")
    return "\n\n".join(parts)


def _wants_continue(mgr: dict[str, Any]) -> bool:
    cont = mgr.get("continue", True)
    if isinstance(cont, str):
        cont = cont.strip().lower() not in ("false", "no", "stop", "0")
    return bool(cont)


def _run(
    client: Any,
    report: str,
    brief: dict[str, Any],
    steps: list[dict],
    trade_plan: list[dict] | None,
    rounds: int,
    episodes: str | dict,
    system_prompts: dict[str, str],
) -> dict[str, Any]:
    t0 = time.time()
    rounds = max(1, min(int(rounds or 2), MAX_ROUNDS))
    evidence = _evidence_block(report, brief, steps, trade_plan)

    bull_turns: list[dict[str, Any]] = []
    bear_turns: list[dict[str, Any]] = []
    summary = ""
    stance = "mixed"
    strongest_bull = ""
    strongest_bear = ""
    delta: float | None = None
    ran = 0

    for rnd in range(1, rounds + 1):
        bull_raw = _chat_text(
            client, system_prompts.get("bull") or bull_system(), _persona_user(evidence, episodes, summary, "bull", rnd),
            role="debate:bull", round_no=rnd,
        )
        bear_raw = _chat_text(
            client, system_prompts.get("bear") or bear_system(), _persona_user(evidence, episodes, summary, "bear", rnd),
            role="debate:bear", round_no=rnd,
        )
        bull = _normalize_side(bull_raw)
        bear = _normalize_side(bear_raw)
        if not bull["arguments"] and not bear["arguments"]:
            break  # nobody produced anything usable — stop burning calls
        mgr_raw = _chat_text(
            client, system_prompts.get("manager") or manager_system(), _manager_user(evidence, bull, bear, summary, rnd),
            role="debate:manager", round_no=rnd,
        )
        mgr = _parse_json_object(mgr_raw)
        ran += 1
        bull_turns.append(bull)
        bear_turns.append(bear)
        if mgr is None:
            break  # manager unparseable — keep whatever synthesis we already had
        summary = str(mgr.get("summary") or "").strip() or summary
        st = str(mgr.get("stance") or "").strip().lower()
        if st in STANCES:
            stance = st
        strongest_bull = str(mgr.get("strongest_bull") or "").strip() or strongest_bull
        strongest_bear = str(mgr.get("strongest_bear") or "").strip() or strongest_bear
        d = _clamp_f(mgr.get("confidence_delta"), -1.0, 1.0)
        if d is not None:
            delta = d
        if not _wants_continue(mgr):
            break

    if not bull_turns and not bear_turns:
        return {"error": "debate produced no usable turns", "rounds": 0}
    return {
        "rounds": ran,
        "bull": bull_turns,
        "bear": bear_turns,
        "synthesis": summary,
        "stance": stance,
        "strongest_bull": strongest_bull,
        "strongest_bear": strongest_bear,
        "confidence_delta": round(delta if delta is not None else 0.0, 2),
        "duration_s": round(time.time() - t0, 1),
        "provider": _provider_name(client),
    }


def _mock_side(tag: str) -> dict[str, Any]:
    return {
        "arguments": [f"Mock provider: scripted {tag} case — no real LLM reasoning was used."],
        "key_evidence": ["Run with a real provider (Settings) for a genuine debate."],
        "confidence": 5.0,
    }


def _mock_debate() -> dict[str, Any]:
    """Deterministic canned debate for the mock provider (mirrors critic.py)."""
    return {
        "rounds": 2,
        "bull": [_mock_side("bull"), _mock_side("bull")],
        "bear": [_mock_side("bear"), _mock_side("bear")],
        "synthesis": (
            "Mock debate: both sides are scripted placeholders, so the honest "
            "verdict is neutral — re-run with a real provider."
        ),
        "stance": "mixed",
        "strongest_bull": "Mock: scripted bull argument (no real analysis).",
        "strongest_bear": "Mock: scripted bear argument (no real analysis).",
        "confidence_delta": 0.0,
        "duration_s": 0.0,
        "provider": "mock",
    }


def bull_system() -> str:
    """The debate bull persona prompt, from the prompt registry (feature #93)."""
    from .prompts import active_body

    return active_body("debate.bull", fallback=BULL_SYSTEM)


def bear_system() -> str:
    """The debate bear persona prompt, from the prompt registry (feature #93)."""
    from .prompts import active_body

    return active_body("debate.bear", fallback=BEAR_SYSTEM)


def manager_system() -> str:
    """The debate manager prompt, from the prompt registry (feature #93)."""
    from .prompts import active_body

    return active_body("debate.manager", fallback=MANAGER_SYSTEM)


def run_debate(
    client: Any,
    report: str,
    brief: dict[str, Any],
    steps: list[dict],
    trade_plan: list[dict] | None = None,
    rounds: int = 2,
    episodes: str | dict = "",
    *,
    system_prompts: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run the post-report bull/bear debate over gathered evidence.

    ``episodes`` may be a shared markdown string (injected into both personas)
    or a dict ``{"bull": ..., "bear": ...}`` of per-role track-record blocks.
    Never raises; returns the documented result dict, or
    ``{"error": ..., "rounds": 0}`` on total failure.
    """
    if getattr(client, "api", "") == "mock":
        return _mock_debate()
    try:
        return _run(client, report, brief, steps, trade_plan, rounds, episodes, system_prompts or {})
    except Exception as exc:  # noqa: BLE001
        log.warning("run_debate failed: %s", exc)
        return {"error": str(exc)[:800], "rounds": 0}
