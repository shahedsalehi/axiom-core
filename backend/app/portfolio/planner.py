"""The weekly trade planner (review #2 Q2-6, §4.5).

"1–10 trades a week" is a budget, not a target. Spending it on the first ideas of Monday is how a
budget becomes churn. The planner turns the remaining budget into a **daily quality bar**:

    bar = base_bar × (1 + used / limit)²

Early in the week the bar is low (take the good ideas); as the budget is spent the bar rises (only
excellent ideas get a slot). The daily cap is ``ceil(remaining / days_left) + 1``, so the budget
is spread rather than dumped.

Pure: candidates in, a ranked shortlist plus the reasons for each cut out. The LLM sees the
shortlist, not the full list; the soft budget still never blocks an explicit approval.
"""

from __future__ import annotations

import math
from typing import Any

CONVICTION_MULT = {"high": 1.25, "medium": 1.0, "low": 0.8}


def _f(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        f = float(value)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def bar_for(used: int, limit: int, base_bar: float = 0.2) -> float:
    """The expectancy an idea must clear today, given how much of the budget is spent."""
    limit = max(1, int(limit or 1))
    used = max(0, int(used or 0))
    return round(float(base_bar or 0.0) * (1.0 + used / limit) ** 2, 4)


def plan(
    candidates: list[dict],
    *,
    used: int = 0,
    limit: int = 10,
    days_left: int = 5,
    base_bar: float = 0.2,
    setup_stats: dict | None = None,
    enabled: bool = True,
) -> dict:
    """Rank candidates against today's bar and return a shortlist with cut reasons."""
    used = max(0, int(used or 0))
    limit = max(1, int(limit or 1))
    days_left = max(1, int(days_left or 1))
    remaining = max(0, limit - used)
    per_day = int(math.ceil(remaining / days_left)) + 1 if remaining else 0
    bar = bar_for(used, limit, base_bar) if enabled else 0.0

    ranked: list[dict] = []
    for cand in candidates or []:
        item = dict(cand)
        expectancy = _f(item.get("expectancy_r"))
        source = "candidate"
        if expectancy is None:
            stats = ((setup_stats or {}).get("by_setup") or {}).get(str(item.get("setup_type"))) or {}
            expectancy = _f(stats.get("expectancy_r"))
            source = "setup_stats" if expectancy is not None else "unmeasured"
        mult = CONVICTION_MULT.get(str(item.get("conviction") or "medium").lower(), 1.0)
        item["expectancy_source"] = source
        item["expectancy_r"] = round(expectancy, 3) if expectancy is not None else None
        item["planned_r"] = round(expectancy * mult, 3) if expectancy is not None else None
        ranked.append(item)
    ranked.sort(
        key=lambda c: (c["planned_r"] is not None, c["planned_r"] or 0.0, _f(c.get("score")) or 0.0),
        reverse=True,
    )

    shortlist: list[dict] = []
    cut: list[dict] = []
    for item in ranked:
        if enabled and remaining <= 0:
            cut.append({"symbol": item.get("symbol"), "reason": "the week's budget is spent (soft)"})
            continue
        if enabled and item["planned_r"] is not None and item["planned_r"] < bar:
            cut.append(
                {
                    "symbol": item.get("symbol"),
                    "reason": f"expectancy {item['planned_r']:+.2f}R is below today's bar {bar:.2f}R",
                }
            )
            continue
        if enabled and len(shortlist) >= per_day:
            cut.append(
                {
                    "symbol": item.get("symbol"),
                    "reason": f"daily cap {per_day} reached; keep it for another day this week",
                }
            )
            continue
        item["rank"] = len(shortlist) + 1
        shortlist.append(item)

    return {
        "enabled": bool(enabled),
        "used": used,
        "limit": limit,
        "remaining": remaining,
        "days_left": days_left,
        "per_day": per_day,
        "bar_r": bar,
        "shortlist": shortlist,
        "cut": cut,
        "note": (
            "the bar rises as the budget is spent; an explicit approval is never blocked by it"
            if enabled
            else "the planner is disabled; every candidate is eligible"
        ),
    }


def describe(result: dict) -> str:
    shortlisted = result.get("shortlist") or []
    summary = (
        "Trade pace: {u}/{l} used this week, {r} left, ~{p} today; bar {b:+.2f}R expectancy. "
        "{n} candidate(s) shortlisted.".format(
            u=result.get("used", 0),
            l=result.get("limit", 0),
            r=result.get("remaining", 0),
            p=result.get("per_day", 0),
            b=float(result.get("bar_r") or 0.0),
            n=len(shortlisted),
        )
    )
    if not result.get("enabled", True):
        return summary + " Planner disabled."
    unmeasured = sum(c.get("expectancy_source") == "unmeasured" for c in shortlisted)
    if unmeasured:
        summary += f" {unmeasured} shortlisted candidate(s) lack measured expectancy and need validation."
    return summary
