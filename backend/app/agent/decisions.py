"""The decision ledger (feature #94): what was decided, why, and what came of it.

The audit ledger records *what the model was asked and what it said*. That is not
the same as recording **the decision** — a report contains prose, hedging and three
ideas of differing conviction, and six months later the question is "why did we go
long GLD on the 12th, and was it right?".

This module writes one row per decision, joining the three things a reader needs:

``reason``
    the model's own rationale, in its words (never a paraphrase we invented).
``evidence``
    the ``step_id`` links the report already carries, so a claim traces to a tool
    result that actually ran.
``call_ids``
    the specific LLM call that produced the plan, which is what ties a decision to
    a prompt *version* — the link that survives someone editing the prompt later.

It also writes the decisions that are usually invisible: a ``skip`` for an idea the
risk triad sized to zero, a ``no_trade`` for a brief that deliberately produced no
ticket. "We chose not to trade" is a research finding worth publishing.

**Append-only, with one exception.** A decision row is written once. The single
permitted later write is its realized outcome, through
:func:`record_decision_outcomes`, which touches exactly two columns.
"""

from __future__ import annotations

import logging
from typing import Any

from app.audit import record_decision


def _store():
    """The ledger, resolved at call time (see `app.audit.store.current_store`).

    A module-level `from app.audit import audit_store` would freeze a pointer to
    the function object that existed at import time and silently ignore a later
    patch — which reads as "no decisions" rather than as an error.
    """
    from app.audit.store import current_store

    return current_store()

log = logging.getLogger("axiom.agent.decisions")

#: Sizing values that mean "do not take this trade". Kept as one set so the
#: deliberation-to-decision mapping lives in a single place.
_SKIP_SIZING = frozenset({"skip", "none", "no", "zero", "0"})


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _decision_kind(idea: dict) -> str:
    """``skip`` when the risk pass sized the idea out, else ``idea``.

    A skipped idea is still a decision, and it is the one most likely to be
    interesting later ("we saw the setup and passed").
    """
    sizing = _text(idea.get("sizing")).lower()
    if sizing in _SKIP_SIZING:
        return "skip"
    return "idea"


def idea_reason(idea: dict) -> str:
    """The model's stated rationale for one idea, with a usable fallback.

    Preference order is deliberate: the model's own ``rationale`` beats anything we
    could synthesise, and only when it is missing do we fall back to the risk
    verdict or the evidence summary — both of which are still recorded facts rather
    than our interpretation.
    """
    for key in ("rationale", "reason", "thesis", "note"):
        text = _text(idea.get(key))
        if text:
            return text
    verdict = _text(idea.get("risk_verdict"))
    if verdict:
        return f"(risk desk: {verdict})"
    evidence = idea.get("evidence")
    if isinstance(evidence, list) and evidence:
        tools = sorted({_text(e.get("tool")) for e in evidence if isinstance(e, dict) and e.get("tool")})
        if tools:
            return "Validated with " + ", ".join(tools) + "."
    return ""


def record_plan_decisions(
    *,
    session_id: str = "",
    plan_id: str = "",
    trade_plan: list | None = None,
    brief: dict | None = None,
    call_ids: list[str] | None = None,
    prompt_id: str = "",
    prompt_version: int = 0,
    actor: str = "agent",
    kind: str = "",
) -> list[str]:
    """Write one decision row per trade idea. Returns the new row ids.

    Called after the risk triad has enriched the ideas, so ``risk_score`` and
    ``sizing`` are on the record rather than being recomputed later from a report
    nobody kept. A brief that produced **no** ideas still writes one
    ``no_trade`` row — see :func:`record_no_trade`.
    """
    ideas = [i for i in (trade_plan or []) if isinstance(i, dict)]
    if not ideas:
        return []

    brief = brief or {}
    session_kind = kind or _text(brief.get("kind")) or "research"
    ids: list[str] = []
    for idea in ideas:
        symbol = _text(idea.get("symbol")).upper()
        if not symbol:
            continue
        evidence = idea.get("evidence") if isinstance(idea.get("evidence"), list) else []
        step_ids = [
            _text(e.get("step_id"))
            for e in evidence
            if isinstance(e, dict) and e.get("step_id")
        ]
        decision_id = record_decision(
            kind=_decision_kind(idea),
            subject=symbol,
            side=_text(idea.get("side") or idea.get("direction")).lower(),
            instrument=_text(idea.get("instrument")).lower(),
            confidence=_text(idea.get("confidence")).lower(),
            sizing=_text(idea.get("sizing")).lower(),
            risk_score=idea.get("risk_score"),
            reason=idea_reason(idea),
            rationale=_text(idea.get("rationale")),
            evidence_refs=evidence,
            call_ids=call_ids or [],
            step_ids=step_ids,
            prompt_id=prompt_id,
            prompt_version=prompt_version,
            actor=actor,
            session_id=session_id,
            plan_id=plan_id,
            extra={
                "session_kind": session_kind,
                "entry": idea.get("entry"),
                "stop": idea.get("stop"),
                "target": idea.get("target"),
                "risk_pct": idea.get("risk_pct"),
                "expiry": idea.get("expiry"),
                "strike": idea.get("strike"),
            },
        )
        if decision_id:
            ids.append(decision_id)
    if ids:
        log.info("recorded %d decision(s) for session %s", len(ids), session_id or plan_id)
    return ids


def record_no_trade(
    *,
    session_id: str = "",
    plan_id: str = "",
    brief: dict | None = None,
    reason: str = "",
    call_ids: list[str] | None = None,
    prompt_id: str = "",
    prompt_version: int = 0,
) -> str:
    """Record that a brief deliberately produced no trade.

    A brief with an empty idea list is a *result*, not a failure — the crypto brief
    even says "an EMPTY idea list is acceptable when the evidence does not support a
    trade". Without this row that outcome is indistinguishable from a run that
    crashed before producing ideas.
    """
    brief = brief or {}
    return record_decision(
        kind="no_trade",
        subject=_text(brief.get("title"))[:120] or "BRIEF",
        reason=reason or "The brief produced no trade ideas.",
        call_ids=call_ids or [],
        prompt_id=prompt_id,
        prompt_version=prompt_version,
        actor="agent",
        session_id=session_id,
        plan_id=plan_id,
        extra={"session_kind": _text(brief.get("kind")) or "research", "symbols": brief.get("symbols") or []},
    )


def record_user_plan(
    *,
    plan_id: str,
    trade_plan: list | None,
    title: str = "",
    actor: str = "user",
) -> list[str]:
    """Record the decisions in a hand-created plan.

    A plan a human typed is a decision too, and it belongs in the same ledger as
    the agent's — otherwise the ledger silently answers "what did the agent decide"
    rather than "what did the desk decide".
    """
    ideas = [i for i in (trade_plan or []) if isinstance(i, dict)]
    if not ideas:
        return []
    ids: list[str] = []
    for idea in ideas:
        symbol = _text(idea.get("symbol")).upper()
        if not symbol:
            continue
        evidence = idea.get("evidence") if isinstance(idea.get("evidence"), list) else []
        decision_id = record_decision(
            kind="idea",
            subject=symbol,
            side=_text(idea.get("side") or idea.get("direction")).lower(),
            instrument=_text(idea.get("instrument")).lower(),
            confidence=_text(idea.get("confidence")).lower(),
            reason=idea_reason(idea) or f"Manually added to plan {plan_id}.",
            rationale=_text(idea.get("rationale")),
            evidence_refs=evidence,
            actor=actor,
            plan_id=plan_id,
            extra={"plan_title": title},
        )
        if decision_id:
            ids.append(decision_id)
    return ids


# --------------------------------------------------------------- the outcome --

#: Map an idea outcome onto the ledger's vocabulary. The outcome loop already
#: computes a boolean-ish hit; the ledger stores the word a reader expects.
_OUTCOME_WORDS = {True: "hit", False: "miss"}


def record_decision_outcomes(
    *,
    plan_id: str = "",
    session_id: str = "",
    outcomes: list[dict] | None = None,
) -> int:
    """Stamp realized outcomes onto the matching decision rows.

    Matching is by ``(plan_id or session_id, symbol)``, newest decision first, so a
    later evaluation supersedes an earlier one — the same rule the plan store
    already applies to its own ``outcomes`` list.

    Returns how many rows were updated. Never raises: the outcome loop is a
    post-processing pass, and losing the audit stamp must not lose the outcome.
    """
    rows = [o for o in (outcomes or []) if isinstance(o, dict)]
    if not rows:
        return 0
    store = _store()
    try:
        candidates = store.list_decisions(
            plan_id=plan_id, session_id=session_id, kind="", limit=2000
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("could not read decisions to stamp outcomes: %s", exc)
        return 0

    # Newest first, so a symbol's most recent decision wins.
    candidates.sort(key=lambda d: d.get("ts") or 0, reverse=True)
    by_symbol: dict[str, dict] = {}
    for decision in candidates:
        key = _text(decision.get("subject")).upper()
        if key and key not in by_symbol and decision.get("kind") in ("idea", "skip"):
            by_symbol[key] = decision

    updated = 0
    for outcome in rows:
        symbol = _text(outcome.get("symbol")).upper()
        if not symbol:
            continue
        decision = by_symbol.get(symbol)
        if decision is None:
            continue
        hit = outcome.get("hit")
        word = _OUTCOME_WORDS.get(hit) if isinstance(hit, bool) else _text(outcome.get("result"))
        if not word:
            continue
        pct = outcome.get("return_pct")
        if pct is None:
            pct = outcome.get("return")
        try:
            pct_val = float(pct) if pct is not None else None
        except (TypeError, ValueError):
            pct_val = None
        if store.set_decision_outcome(decision["id"], word, pct_val):
            updated += 1
            by_symbol.pop(symbol, None)  # one stamp per idea
    if updated:
        log.info("stamped %d decision outcome(s) for plan %s", updated, plan_id or session_id)
    return updated


def resolve_call_ids(session_id: str, limit: int = 3) -> list[str]:
    """The ``audit_llm_calls`` ids that produced a session's final plan.

    The report is written by the last ``role="brief"`` call of the run, so those are
    the calls a decision traces to. Returns newest-first ids, capped, so the row
    stays small; ``[]`` when the ledger has nothing (an old session).
    """
    if not session_id:
        return []
    try:
        calls = _store().list_calls(session_id=session_id, role="brief", limit=limit)
    except Exception as exc:  # noqa: BLE001
        log.debug("could not resolve call ids for %s: %s", session_id, exc)
        return []
    return [c["id"] for c in calls if c.get("id")]


def recent_decisions(subject: str = "", limit: int = 20) -> list[dict]:
    """Recent decisions, optionally for one symbol — the ledger's read helper."""
    try:
        return _store().list_decisions(subject=subject, limit=limit)
    except Exception as exc:  # noqa: BLE001
        log.debug("could not list decisions: %s", exc)
        return []


def decision_summary(subject: str) -> dict:
    """``{symbol, n, hits, misses, pending, hit_rate}`` for one instrument.

    The measured record of what the desk decided about a symbol — the honest
    counterweight to a confident-sounding rationale.
    """
    rows = recent_decisions(subject=subject, limit=500)
    hits = sum(1 for r in rows if r.get("outcome") == "hit")
    misses = sum(1 for r in rows if r.get("outcome") == "miss")
    decided = hits + misses
    return {
        "subject": _text(subject).upper(),
        "n": len(rows),
        "hits": hits,
        "misses": misses,
        "pending": len(rows) - decided,
        "hit_rate": round(hits / decided, 4) if decided else None,
        "last_decision_ts": max((r.get("ts") or 0 for r in rows), default=0.0),
    }


# ------------------------------------------------------------------ backfill --


def backfill_session_decisions(session_id: str) -> list[str]:
    """Write decision rows for a session that predates the ledger.

    Sessions run before this feature have a ``trade_plan`` on the session document
    but no decision rows. Rather than leaving the ledger looking empty for the
    desk's whole history, the endpoint can convert one on demand — clearly marked as
    a backfill so nobody mistakes a reconstruction for a contemporaneous record.
    """
    from .store import session_store

    session = session_store().get(session_id)
    if session is None:
        raise FileNotFoundError(f"Session '{session_id}' not found")
    trade_plan = session.get("trade_plan") or []
    if not trade_plan:
        return []
    brief = session.get("brief") or {}
    ids = record_plan_decisions(
        session_id=session_id,
        plan_id=_text(session.get("plan_id")),
        trade_plan=trade_plan,
        brief=brief,
        prompt_id=_text(session.get("prompt_id")),
        prompt_version=int(session.get("prompt_version") or 0),
        actor="backfill",
    )
    if ids:
        log.info("backfilled %d decision(s) for session %s", len(ids), session_id)
    return ids
