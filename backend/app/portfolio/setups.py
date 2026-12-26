"""Setup scorecard: does each setup actually make money? (plan P5-1)

The funnel scores a screen on *structure* (trend, base, strength). That score is a ranking
device, not a probability. The honest number is the realised record of closed trades carrying
that `setup_type` — and with a small sample it must be reported with an interval, because a 2/3
hit rate is not evidence.

Demotion rule: a setup with **n >= 20** and a negative expectancy is dropped from the funnel until
it is re-enabled. That is a deliberate, testable policy rather than "the model weighs it".
"""

from __future__ import annotations

import math
import time
from typing import Any

MIN_SAMPLE = 20


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for a proportion (never a point estimate on a small sample)."""
    if n <= 0:
        return (0.0, 1.0)
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = (z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def scorecard(ledger, *, owner: str = "", days: int = 365, now: float | None = None) -> dict[str, Any]:
    """Per-setup realised statistics from closed ledger rows. Never raises."""
    now = now or time.time()
    cutoff = now - max(1, int(days)) * 86400
    try:
        rows = ledger.list(status="closed", owner=owner or None, limit=5000)
    except Exception:  # noqa: BLE001
        rows = []

    by_setup: dict[str, dict] = {}
    for row in rows:
        closed_at = float(row.get("closed_at") or 0)
        if closed_at and closed_at < cutoff:
            continue
        r_mult = row.get("r_multiple")
        try:
            r = float(r_mult) if r_mult is not None else None
        except (TypeError, ValueError):
            r = None
        if r is None:
            continue
        setup = str(row.get("setup_type") or "unclassified")
        bucket = by_setup.setdefault(
            setup,
            {"setup_type": setup, "n": 0, "wins": 0, "losses": 0, "r_total": 0.0, "r_list": []},
        )
        bucket["n"] += 1
        bucket["r_total"] += r
        bucket["r_list"].append(r)
        if r > 0:
            bucket["wins"] += 1
        elif r < 0:
            bucket["losses"] += 1

    out: dict[str, dict] = {}
    for setup, data in by_setup.items():
        n = data["n"]
        wins = data["wins"]
        avg_r = data["r_total"] / n if n else 0.0
        lo, hi = wilson(wins, n)
        out[setup] = {
            "setup_type": setup,
            "n": n,
            "wins": wins,
            "losses": data["losses"],
            "win_rate": round(wins / n, 3) if n else None,
            "win_rate_ci": [round(lo, 3), round(hi, 3)],
            "avg_r": round(avg_r, 3),
            "expectancy_r": round(avg_r, 3),
            "best_r": round(max(data["r_list"]), 2) if data["r_list"] else None,
            "worst_r": round(min(data["r_list"]), 2) if data["r_list"] else None,
            "demoted": n >= MIN_SAMPLE and avg_r < 0,
            "small_sample": n < MIN_SAMPLE,
        }
    ordered = dict(sorted(out.items(), key=lambda kv: kv[1]["avg_r"], reverse=True))
    total_n = sum(v["n"] for v in ordered.values())
    total_r = sum(v["avg_r"] * v["n"] for v in ordered.values())
    return {
        "days": int(days),
        "by_setup": ordered,
        "overall": {
            "n": total_n,
            "avg_r": round(total_r / total_n, 3) if total_n else None,
            "note": (
                "no closed trades yet — the scorecard fills in as positions close"
                if total_n == 0
                else "realised from closed ledger rows; intervals widen as the sample shrinks"
            ),
        },
        "demoted": [k for k, v in ordered.items() if v["demoted"]],
        "min_sample": MIN_SAMPLE,
        "generated_at": now,
    }


def demoted_setups(stats: dict | None) -> set[str]:
    """Setups the scorecard says to stop trading (n >= MIN_SAMPLE and negative expectancy)."""
    return set((stats or {}).get("demoted") or [])


def describe(stats: dict | None) -> str:
    """A short block for the desk brief: the realised record behind each setup."""
    if not stats or not (stats.get("by_setup") or {}):
        return "- (no closed trades yet, so no realised setup record — size accordingly)"
    lines = []
    for name, row in (stats.get("by_setup") or {}).items():
        if not row.get("n"):
            continue
        lines.append(
            "- {name}: n={n}, win {rate:.0%} (95% CI {lo:.0%}-{hi:.0%}), avg {r:+.2f}R{flag}".format(
                name=name,
                n=row["n"],
                rate=row.get("win_rate") or 0.0,
                lo=row["win_rate_ci"][0],
                hi=row["win_rate_ci"][1],
                r=row.get("avg_r") or 0.0,
                flag=" — DEMOTED (negative expectancy)" if row.get("demoted") else "",
            )
        )
    return "\n".join(lines) if lines else "- (no closed trades yet)"
