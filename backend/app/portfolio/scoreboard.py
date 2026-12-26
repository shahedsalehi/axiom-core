"""Active-vs-Core scoreboard (review #2 Q5-1).

The honest question is not "did the last trade work" but "is the active sleeve beating just buying
the index?" This module answers it from the two things the desk now records: daily household NAV
(with per-bucket values) and closed lots.

It is deliberately conservative:

* the benchmark is the policy's `benchmark` symbol (VOO by default) over the **same dates**, using
  the bar cache;
* the active return is time-weighted from the stored bucket values, and only reported when those
  values exist — otherwise it says so rather than inventing a split;
* every rate carries its `n`. A short history is labelled short.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

log = logging.getLogger("axiom.portfolio.scoreboard")


def _f(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        f = float(value)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def _benchmark_return(symbol: str, start: str, end: str) -> float | None:
    try:
        from ..data.local_cache import LocalCache

        df = LocalCache().load(symbol)
        if df is None or not len(df):
            return None
        idx = [str(i)[:10] for i in df.index]
        window = [i for i, d in enumerate(idx) if start <= d <= end]
        if len(window) < 2 or idx[window[0]] != start or idx[window[-1]] != end:
            return None
        first = _f(df["Close"].iloc[window[0]])
        last = _f(df["Close"].iloc[window[-1]])
        if first is None or first <= 0 or last is None or last <= 0:
            return None
        return round((last / first - 1.0) * 100.0, 3)
    except Exception:  # noqa: BLE001
        return None


def _flow_adjusted_return(values: list[float | None], flows: list[float | None]) -> float | None:
    if len(values) < 2:
        return None
    compounded = 1.0
    for before, after, flow in zip(values, values[1:], flows[1:]):
        if before is None or before <= 0 or after is None or flow is None or after - flow < 0:
            return None
        compounded *= (after - flow) / before
    result = _f((compounded - 1.0) * 100.0)
    return round(result, 3) if result is not None else None


def build(*, owner: str = "", policy: dict | None = None, lookback_days: int | None = None,
          through: date | None = None) -> dict:
    from .navhistory import history

    pol = policy or {}
    benchmark = str((pol.get("scoreboard") or {}).get("benchmark") or "VOO").upper()
    window = {"through": through} if through is not None else {}
    rows = history(owner=owner, days=lookback_days if lookback_days is not None else 400, **window)
    if not rows:
        return {
            "ready": False,
            "benchmark": benchmark,
            "note": "no NAV history yet — the 16:15 snapshot starts the clock",
        }
    start, end = rows[0]["date"], rows[-1]["date"]
    nav0 = _f(rows[0].get("household_nav"))
    nav1 = _f(rows[-1].get("household_nav"))
    household = _flow_adjusted_return(
        [_f(row.get("household_nav")) for row in rows], [_f(row.get("household_flow")) for row in rows],
    )
    bench = _benchmark_return(benchmark, start, end)

    active_values = []
    for row in rows:
        buckets = row.get("by_bucket") or {}
        active_values.append(sum(_f(buckets.get(k)) or 0.0 for k in ("satellite", "speculative")) if buckets else None)
    active = _flow_adjusted_return(active_values, [_f(row.get("active_flow")) for row in rows])

    try:
        from ..agent.journal import trade_journal

        trades = trade_journal().list()
    except Exception:  # noqa: BLE001
        trades = []
    closed = [t for t in trades if t.get("exit")]
    if lookback_days is not None:
        closed = [t for t in closed if start <= str(t.get("date") or "")[:10] <= end]
    rs = [_f(t.get("r_multiple")) for t in closed]
    rs = [r for r in rs if r is not None]
    wins = sum(1 for r in rs if r > 0)
    gross_win = sum(r for r in rs if r > 0)
    gross_loss = abs(sum(r for r in rs if r < 0))
    days = max(1, len(rows))
    return {
        "ready": True,
        "start": start,
        "end": end,
        "days": days,
        "household": {"return_pct": household, "start_nav": nav0, "latest_nav": nav1},
        "active": {
            "return_pct": active,
            "note": (
                "Compounded returns with reconciled end-of-interval flows removed"
                if active is not None
                else "Active returns require bucket values and reconciled flows for each interval"
            ),
        },
        "benchmark": {"symbol": benchmark, "return_pct": bench},
        "alpha_pct": (
            round((active if active is not None else household) - bench, 3)
            if bench is not None and (active is not None or household is not None)
            else None
        ),
        "trades": {
            "n": len(closed),
            "evaluated": len(rs),
            "wins": wins,
            "win_rate": round(wins / len(rs), 3) if rs else None,
            "avg_r": round(sum(rs) / len(rs), 3) if rs else None,
            "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
            "per_week": round(len(closed) / max(1, days / 7.0), 2),
        },
        "note": (
            "the benchmark is bought over the same dates; a short window is labelled by `days` and "
            "is not evidence of skill"
        ),
    }
