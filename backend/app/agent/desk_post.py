"""Desk post-processing: make the model's plan obey the desk's own rules (review #2 Q2-8).

A brief ends with JSON the model wrote. Three things can be wrong with it even when the JSON is
valid:

1. **a symbol that was not on the candidate list** — hallucination or prompt injection; the funnel's
   list is the guard, so an off-list idea is rejected rather than traded;
2. **a verdict without a real position** — a `close` with an invented `ledger_id`;
3. **size and risk numbers that only exist in the model's head** — the digest and Today need the
   executor's numbers *before* you tap.

This module fixes all three by running `oms.execute_idea(dry_run=True)` per executable idea and
attaching `computed`, and by rejecting the rest with a reason. It never places an order.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import date
from typing import Any

log = logging.getLogger("axiom.agent.desk_post")

POSITION_ACTIONS = {"hold", "trim", "close", "tighten_stop", "stop"}


def held_position_reviews(positions: dict[str, str], ideas: list[dict]) -> list[dict]:
    """Measure verdict coverage against the exact positions supplied to the Desk Run."""
    reviews = {lid: [] for lid in positions}
    for idea in ideas:
        lid = str(idea.get("ledger_id") or "")
        symbol = str(idea.get("symbol") or "").strip().upper()
        if idea.get("action") in POSITION_ACTIONS and symbol and positions.get(lid) == symbol:
            reviews[lid].append(idea)
    coverage = []
    for lid, verdicts in reviews.items():
        status = "missing_verdict"
        if len(verdicts) > 1:
            status = "conflicting_verdicts"
        elif verdicts:
            verdict = verdicts[0]
            if verdict.get("rejected_reason"):
                status = "rejected_verdict"
            elif verdict.get("evidence_gaps"):
                status = "research_incomplete"
            else:
                status = "reviewed"
        coverage.append({"ledger_id": lid, "symbol": positions[lid], "status": status})
    return coverage


def postprocess(
    ideas: list[dict],
    *,
    candidate_symbols: set[str] | None,
    screen_evidence: dict[str, dict] | None = None,
    live_positions: dict[str, str] | None = None,
    client=None,
    ledger=None,
    policy: dict | None = None,
    owner: str = "",
    policy_mode: str = "paper",
    plan_id: str = "",
    report: str = "",
    require_evidence: bool = False,
    evidence_steps: list[dict] | None = None,
    completed_session: date | None = None,
) -> tuple[list[dict], dict]:
    """Return (ideas with `computed`/`rejected_reason`, summary). Never raises for one idea.

    New entries require a written trail and verified tool results when evidence is required.
    Risk-reducing verdicts carry evidence gaps without waiting for research.
    """
    from ..execution.oms import execute_idea

    candidates = {str(s).upper() for s in (candidate_symbols or set())}
    live_positions = live_positions or {}
    verdict_counts = Counter(
        (str(idea.get("ledger_id") or ""), str(idea.get("symbol") or "").strip().upper())
        for idea in ideas if str(idea.get("action") or "").lower() in POSITION_ACTIONS
    )
    gaps_by_symbol: dict[str, list[str]] = {}
    if require_evidence:
        symbols = {str(idea.get("symbol") or "").strip().upper() for idea in ideas}
        symbols.discard("")
        try:
            from ..data.market_hours import latest_completed_session_date
            from .claimlinter import desk_tool_gaps
            from .morning import extract_evidence_trails

            completed = completed_session or latest_completed_session_date()
            trails = {str(trail["ticker"]).strip().upper() for trail in extract_evidence_trails(report or "")}
            for sym in sorted(symbols):
                gaps = desk_tool_gaps(sym, evidence_steps or [], completed)
                if sym not in trails:
                    gaps.insert(0, "no evidence trail")
                if gaps:
                    gaps_by_symbol[sym] = gaps
        except Exception as exc:  # noqa: BLE001 — the research check must leave position validation available
            log.warning("Could not verify desk research: %s", exc)
            gaps_by_symbol = {sym: ["desk research checks unavailable"] for sym in sorted(symbols)}
    out: list[dict] = []
    summary: dict[str, Any] = {
        "off_list": [],
        "unknown_ledger": [],
        "computed": 0,
        "skipped": 0,
        "missing_evidence": list(gaps_by_symbol),
        "evidence_gaps": gaps_by_symbol,
    }

    for idea in ideas or []:
        item = dict(idea)
        item.pop("screen_evidence", None)
        item.pop("computed", None)
        item.pop("evidence_gaps", None)
        action = str(item.get("action") or "open").lower()
        sym = str(item.get("symbol") or "").strip().upper()
        reasons: list[str] = []
        gaps = gaps_by_symbol.get(sym)
        if gaps:
            item["evidence_gaps"] = gaps
        if action in ("open", "add"):
            if not candidates:
                # An empty candidate set is a real result: the funnel found nothing. The desk
                # prompt is told it may return zero ideas; accepting one anyway publishes a
                # hallucination (or an injected symbol) as a plan.
                reasons.append("no candidate list was supplied for this run")
                summary["off_list"].append(sym)
            elif sym not in candidates:
                reasons.append("symbol is not on today's candidate list")
                summary["off_list"].append(sym)
            elif sym in (screen_evidence or {}):
                item["screen_evidence"] = screen_evidence[sym]
        if action in ("open", "add") and gaps:
            reasons.append("Research incomplete for " + sym + ": " + ", ".join(gaps))
        if action in ("trim", "close", "tighten_stop", "stop"):
            lid = str(item.get("ledger_id") or "")
            if not lid:
                reasons.append("a verdict needs a ledger_id")
            elif not live_positions:
                reasons.append("there is no open position to apply this verdict to")
                summary["unknown_ledger"].append(lid)
            elif lid not in live_positions:
                reasons.append("ledger_id does not match an open position")
                summary["unknown_ledger"].append(lid)
            elif live_positions[lid] != sym:
                reasons.append("symbol does not match the selected open position")
            elif verdict_counts[lid, sym] > 1:
                reasons.append("multiple verdicts for the same position require review")
        if reasons:
            item["rejected_reason"] = "; ".join(filter(None, [item.get("rejected_reason"), *reasons]))
            summary["skipped"] += 1
            out.append(item)
            continue
        if item.get("rejected_reason") or action in ("hold", "none"):
            summary["skipped"] += 1
            out.append(item)
            continue
        if client is not None and action in ("open", "add"):
            try:
                preview = execute_idea(
                    item,
                    client=client,
                    ledger=ledger,
                    policy=policy,
                    account_mode=policy_mode,
                    owner=owner,
                    dry_run=True,
                )
                if preview.get("status") == "dry_run":
                    item["computed"] = {
                        "qty": preview.get("qty"),
                        "contracts": preview.get("contracts"),
                        "risk_dollars": preview.get("risk_dollars"),
                        "risk_pct_nav": preview.get("risk_pct_nav"),
                        "position_pct_nav": preview.get("position_pct_nav"),
                        "binding_cap": preview.get("binding_cap"),
                        "rr": preview.get("rr"),
                        "checks": preview.get("checks") or [],
                    }
                    summary["computed"] += 1
                elif preview.get("status") == "refused":
                    item["rejected_reason"] = preview.get("reason") or "the executor refused the idea"
                    summary["skipped"] += 1
            except Exception as exc:  # noqa: BLE001 — the plan must survive a sizing failure
                log.warning("desk post-process could not size %s: %s", sym, exc)
                item["computed"] = {"error": str(exc)}
        out.append(item)
    # Q5-2: an idea the desk proposed and that was skipped or refused is recorded as a shadow, so
    # the scoreboard can compare taken trades with the ones the filters (or the owner) passed on.
    try:
        skipped_opens = [
            i
            for i in out
            if i.get("rejected_reason")
            and str(i.get("action") or "open").lower() in ("open", "add")
            and i.get("symbol")
        ]
        if skipped_opens:
            from ..portfolio import shadow

            summary["shadows"] = shadow.record(
                skipped_opens, plan_id=plan_id, owner=owner, reason="skipped by post-processing"
            )
    except Exception as exc:  # noqa: BLE001 — bookkeeping must never cost the plan
        log.warning("could not record shadow ideas: %s", exc)
    return out, summary
