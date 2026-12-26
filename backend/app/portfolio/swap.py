"""Swap advice: is today's idea better than the weakest thing you hold? (review #2 Q3-4).

When the satellite/speculative bucket is full (or the planner's bar blocks the idea), the honest
question is not "should I take this" but "should I replace something". A swap costs **two** trades
(close + open), so it must clear a higher bar: the candidate's expectancy has to beat the weakest
holding's forward expectancy by `cadence.swap_min_edge_r` (default 0.3R).

Everything is measured, not asserted: the candidate's expectancy comes from the setup study, and the
holding's forward expectancy is its measured setup expectancy scaled by its health score (0–100). A
missing statistic means no swap is proposed.
"""

from __future__ import annotations

import logging

log = logging.getLogger("axiom.portfolio.swap")


def _f(value) -> float | None:
    try:
        if value is None or value == "":
            return None
        f = float(value)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def _setup_expectancy(setup: str, stats: dict | None) -> float | None:
    row = (((stats or {}).get("by_setup") or {}).get(str(setup)) or {})
    return _f(row.get("expectancy_r"))


def advise(
    candidates: list[dict],
    positions: list[dict],
    *,
    bucket_pct: dict | None = None,
    bucket_max: float | None = None,
    bar_r: float = 0.0,
    setup_stats: dict | None = None,
    min_edge_r: float = 0.3,
) -> list[dict]:
    """Return candidate-swap proposals (empty when no case is strong enough)."""
    bucket_pct = bucket_pct or {}
    proposals: list[dict] = []
    if not positions:
        return proposals
    weakest = min(positions, key=lambda p: float(p.get("health") or 0))
    weak_setup = str(weakest.get("setup_type") or "")
    weak_exp = _setup_expectancy(weak_setup, setup_stats)
    if weak_exp is None:
        return proposals
    health = float(weakest.get("health") or 0) / 100.0
    weak_forward = weak_exp * health

    for cand in candidates or []:
        cand_exp = _f(cand.get("expectancy_r")) or _setup_expectancy(str(cand.get("setup_type")), setup_stats)
        if cand_exp is None:
            continue
        bucket = str(cand.get("bucket") or "satellite")
        current = _f(bucket_pct.get(bucket)) or 0.0
        blocked_by_band = bucket_max is not None and current >= float(bucket_max) * 100.0 - 0.01
        blocked_by_bar = cand_exp < float(bar_r or 0.0)
        if not (blocked_by_band or blocked_by_bar):
            continue
        edge = cand_exp - weak_forward
        if edge < float(min_edge_r):
            continue
        proposals.append(
            {
                "candidate": {
                    "symbol": cand.get("symbol"),
                    "setup_type": cand.get("setup_type"),
                    "expectancy_r": round(cand_exp, 3),
                },
                "weakest": {
                    "ledger_id": weakest.get("ledger_id"),
                    "symbol": weakest.get("symbol"),
                    "health": weakest.get("health"),
                    "expectancy_r": round(weak_forward, 3),
                },
                "edge_r": round(edge, 3),
                "counts_as": 2,
                "reason": (
                    f"{cand.get('symbol')} ({cand_exp:+.2f}R) beats {weakest.get('symbol')} "
                    f"({weak_forward:+.2f}R) by {edge:+.2f}R"
                    + ("; the bucket is full" if blocked_by_band else "; below today's pace bar")
                ),
            }
        )
    proposals.sort(key=lambda p: p["edge_r"], reverse=True)
    return proposals[:3]
