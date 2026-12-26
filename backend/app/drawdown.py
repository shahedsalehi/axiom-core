"""Drawdown & daily-loss dashboard (Feature #8).

Real-time equity-curve analysis for a solo trader: current drawdown from peak,
max drawdown over a window, time-to-recover, today's daily change, and
threshold alerts (warn / block) for daily loss and max drawdown.

This protects against the "one more trade to make it back" spiral by surfacing
how deep you are underwater and how much you can afford to lose today.

Everything here is stdlib-only and JSON-safe. Functions never raise on missing
or empty input — they return nulls / empty lists instead.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

# Default thresholds: {metric: {warn: %, block: %}}
DEFAULT_THRESHOLDS: dict[str, dict[str, float]] = {
    "daily_loss_pct": {"warn": 5.0, "block": 8.0},
    "max_drawdown_pct": {"warn": 10.0, "block": 15.0},
}


def _num(v: Any) -> float | None:
    """Coerce to a finite float or None (never NaN/Inf)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def _ts(rec: dict) -> float | None:
    """Extract a timestamp (epoch seconds) from a record, or None."""
    raw = rec.get("timestamp")
    if raw is None:
        raw = rec.get("t")
    if raw is None:
        return None
    try:
        f = float(raw)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _day(ts: float) -> datetime | None:
    """UTC date from epoch seconds, or None."""
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).date()
    except (OverflowError, OSError, ValueError):
        return None


def _clean_series(equity_series: list[dict]) -> list[dict]:
    """Normalize [{equity, timestamp|t}...] into ordered [{equity, t}] rows."""
    rows: list[dict] = []
    for rec in equity_series or []:
        if not isinstance(rec, dict):
            continue
        eq = _num(rec.get("equity"))
        t = _ts(rec)
        if eq is None:
            continue
        rows.append({"equity": eq, "t": t})
    rows.sort(key=lambda r: (r["t"] is None, r["t"] or 0.0))
    return rows


def compute_drawdown(equity_series: list[dict]) -> dict:
    """Compute drawdown + daily-change metrics from an equity series.

    ``equity_series`` is a list of ``{equity, timestamp}`` (or ``{equity, t}``
    where ``t`` is epoch seconds) ordered arbitrarily. Returns a JSON-safe dict:

      peak_equity, current_equity, drawdown_abs, drawdown_pct (current, from
      peak, as a positive fraction), max_drawdown_abs, max_drawdown_pct (over
      the window), time_to_recover_days (days from the peak to reclaiming it,
      or null while underwater), daily_change_today ($ and % vs previous
      point), and a ``curve`` tail (~120 points) for charting with each row
      carrying {timestamp, equity, peak, drawdown_pct}.

    Empty / missing series returns a metrics dict with nulls and an empty curve.
    """
    empty = {
        "peak_equity": None,
        "current_equity": None,
        "drawdown_abs": None,
        "drawdown_pct": None,
        "max_drawdown_abs": None,
        "max_drawdown_pct": None,
        "time_to_recover_days": None,
        "daily_change_today": None,
        "daily_change_pct": None,
        "curve": [],
    }
    rows = _clean_series(equity_series)
    if not rows:
        return empty

    equity = [r["equity"] for r in rows]
    times = [r["t"] for r in rows]

    current = equity[-1]
    peak = max(equity)
    peak_idx = equity.index(peak)

    drawdown_abs = peak - current
    drawdown_pct = drawdown_abs / peak if peak else None

    max_drawdown_abs = 0.0
    max_drawdown_pct = 0.0
    running_peak = equity[0]
    for e in equity:
        if e > running_peak:
            running_peak = e
        dd = running_peak - e
        if dd > max_drawdown_abs:
            max_drawdown_abs = dd
        if running_peak:
            pct = dd / running_peak
            if pct > max_drawdown_pct:
                max_drawdown_pct = pct
    if not equity:
        max_drawdown_pct = None

    # daily change vs previous point
    daily_change_today = None
    daily_change_pct = None
    if len(equity) >= 2:
        prev = equity[-2]
        daily_change_today = current - prev
        daily_change_pct = (current - prev) / prev if prev else None

    # time to recover: days from peak to first reclaim after it (or null while underwater)
    time_to_recover_days = None
    if current >= peak - 1e-9:
        reclaim_idx = None
        for i in range(peak_idx + 1, len(equity)):
            if equity[i] >= peak - 1e-9:
                reclaim_idx = i
                break
        t0 = _day(times[peak_idx]) if times[peak_idx] is not None else None
        if reclaim_idx is None:
            # never dropped below the peak after it (peak is at the end)
            time_to_recover_days = 0
        else:
            t1 = _day(times[reclaim_idx]) if times[reclaim_idx] is not None else None
            if t0 is not None and t1 is not None:
                time_to_recover_days = max((t1 - t0).days, 0)

    # equity curve tail (last ~120 points)
    tail = rows[-120:]
    curve = []
    for r in tail:
        dd = (peak - r["equity"]) / peak if peak else None
        curve.append(
            {
                "timestamp": r["t"],
                "equity": round(r["equity"], 2),
                "peak": round(peak, 2),
                "drawdown_pct": round(dd, 6) if dd is not None else None,
            }
        )

    def _r(v: float | None, digits: int = 2) -> float | None:
        return round(v, digits) if v is not None else None

    return {
        "peak_equity": _r(peak, 2),
        "current_equity": _r(current, 2),
        "drawdown_abs": _r(drawdown_abs, 2),
        "drawdown_pct": _r(drawdown_pct, 6),
        "max_drawdown_abs": _r(max_drawdown_abs, 2),
        "max_drawdown_pct": _r(max_drawdown_pct, 6),
        "time_to_recover_days": time_to_recover_days,
        "daily_change_today": _r(daily_change_today, 2),
        "daily_change_pct": _r(daily_change_pct, 6),
        "curve": curve,
    }


def _thresholds(thresholds: dict | None) -> dict:
    """Return normalized threshold dict, filling in defaults when absent."""
    merged: dict[str, dict[str, float]] = {}
    for key, default in DEFAULT_THRESHOLDS.items():
        t = (thresholds or {}).get(key) or {}
        merged[key] = {
            "warn": _num(t.get("warn", default["warn"])) or default["warn"],
            "block": _num(t.get("block", default["block"])) or default["block"],
        }
    return merged


def alerts(metrics: dict, thresholds: dict | None = None) -> list[dict]:
    """Evaluate configured threshold alerts against drawdown metrics.

    ``metrics`` is the dict produced by :func:`compute_drawdown`. ``thresholds``
    is optional: ``{daily_loss_pct: {warn, block}, max_drawdown_pct: {warn,
    block}}`` with defaults applied for any missing key.

    Returns a JSON-safe list of ``{metric, value, threshold, severity, message}``
    where ``severity`` is ``warn`` or ``block``. The daily-loss alert evaluates
    the current day's change as a loss (its magnitude when negative).
    """
    t = _thresholds(thresholds)
    out: list[dict] = []

    dd_pct = _num(metrics.get("drawdown_pct"))
    if dd_pct is not None and dd_pct > 0:
        dd_warn = t["max_drawdown_pct"]["warn"]
        dd_block = t["max_drawdown_pct"]["block"]
        if dd_pct * 100 >= dd_block:
            out.append(
                {
                    "metric": "max_drawdown_pct",
                    "value": round(dd_pct * 100, 2),
                    "threshold": dd_block,
                    "severity": "block",
                    "message": f"Drawdown {dd_pct * 100:.1f}% exceeds the {dd_block:.0f}% block threshold — stop trading and reassess.",
                }
            )
        elif dd_pct * 100 >= dd_warn:
            out.append(
                {
                    "metric": "max_drawdown_pct",
                    "value": round(dd_pct * 100, 2),
                    "threshold": dd_warn,
                    "severity": "warn",
                    "message": f"Drawdown {dd_pct * 100:.1f}% approaching the {dd_warn:.0f}% warn threshold.",
                }
            )

    change_pct = _num(metrics.get("daily_change_pct"))
    if change_pct is not None:
        daily_loss = max(0.0, -change_pct) * 100
        dl_warn = t["daily_loss_pct"]["warn"]
        dl_block = t["daily_loss_pct"]["block"]
        if daily_loss >= dl_block:
            out.append(
                {
                    "metric": "daily_loss_pct",
                    "value": round(daily_loss, 2),
                    "threshold": dl_block,
                    "severity": "block",
                    "message": f"Daily loss {daily_loss:.1f}% exceeds the {dl_block:.0f}% block threshold — stop trading for the day.",
                }
            )
        elif daily_loss >= dl_warn:
            out.append(
                {
                    "metric": "daily_loss_pct",
                    "value": round(daily_loss, 2),
                    "threshold": dl_warn,
                    "severity": "warn",
                    "message": f"Daily loss {daily_loss:.1f}% approaching the {dl_warn:.0f}% warn threshold.",
                }
            )

    return out


def fetch_drawdown(period: str = "3M", timeframe: str = "1D", paper: bool | None = None) -> dict:
    """Fetch real equity history via the existing Alpaca portfolio_history helper
    and return the drawdown dashboard payload.

    This is the single fetch path — it reuses ``AlpacaClient.portfolio_history``
    rather than opening a parallel data channel.
    """
    from .data.alpaca import make_client

    client = make_client(paper=paper)
    hist = client.portfolio_history(period=period, timeframe=timeframe)
    points = hist.get("points") or []
    series = [
        {"equity": p.get("equity"), "timestamp": p.get("t")}
        for p in points
        if p.get("equity") is not None
    ]
    return {
        "period": period,
        "timeframe": timeframe,
        "base_value": hist.get("base_value"),
        "profit_loss": hist.get("profit_loss"),
    }, series
