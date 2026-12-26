"""Position health and a daily verdict for every holding (review #2 Q3-1).

The first version asked the model for verdicts only on monitor-flagged positions. That leaves most
of the book unexamined, and on a local model each extra position costs morning minutes. This module
produces a deterministic score and a coded verdict for **every** position, so the model is asked
only where judgement adds something (flagged, the two weakest, and anything with fresh news).

Score (0–100), from evidence that is already computed:

* R now (the biggest driver),
* trend: close vs the 20- and 50-day,
* relative strength vs SPY over 20 days,
* days held against the idea's horizon (**trading** days, not calendar),
* distance to the stop in ATR,
* an earnings date inside the window,
* a rule-checkable invalidation breach.

Verdict rules:

* health < 30 or invalidation → ``close``
* R >= 1 → ``tighten_stop`` to breakeven
* R >= 2 → ``trail`` at 2 ATR
* otherwise ``hold``
"""

from __future__ import annotations

import math
from typing import Any


def _f(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        f = float(value)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _score(components: dict[str, float | None]) -> int:
    weights = {
        "r": 0.35,
        "trend": 0.20,
        "rs": 0.15,
        "time": 0.10,
        "stop_distance": 0.10,
        "earnings": 0.05,
        "invalidation": 0.05,
    }
    total = 0.0
    for key, weight in weights.items():
        value = components.get(key)
        if value is None:
            value = 0.5  # unknown scores neutral, never as a fail
        total += max(0.0, min(1.0, float(value))) * weight
    return int(round(total * 100))


def trading_days_between(opened_at: float | None, now: float) -> int:
    """Weekdays between the open and now (an approximation that respects weekends)."""
    try:
        import datetime as _dt

        start = _dt.datetime.fromtimestamp(float(opened_at or 0)).date()
        end = _dt.datetime.fromtimestamp(float(now)).date()
        if end <= start:
            return 0
        days = 0
        cursor = start
        while cursor < end:
            cursor += _dt.timedelta(days=1)
            if cursor.weekday() < 5:
                days += 1
        return days
    except Exception:  # noqa: BLE001
        return 0


def evaluate_position(
    row: dict,
    *,
    price: float | None = None,
    close_20: float | None = None,
    close_50: float | None = None,
    spy_20d: float | None = None,
    atr: float | None = None,
    earnings_in_days: int | None = None,
    now: float | None = None,
) -> dict:
    """Health 0–100 and a coded verdict for one position."""
    now = now or __import__("time").time()
    entry = _f(row.get("avg_entry")) or _f(row.get("entry_plan"))
    stop = _f(row.get("stop_plan"))
    target = _f(row.get("target_plan"))
    price = _f(price)
    qty = abs(_f(row.get("qty")) or 0.0)

    r_now = None
    if entry and stop and price is not None and abs(entry - stop) > 0:
        r_now = (price - entry) / abs(entry - stop)

    trend = None
    if price is not None and close_20 and close_50:
        trend = 1.0 if price > close_20 > close_50 else (0.0 if price < close_20 < close_50 else 0.5)
    rs = None
    if price is not None and entry and spy_20d is not None:
        rs = 1.0 if (price / entry - 1) > spy_20d else 0.0
    held = trading_days_between(row.get("opened_at"), now)
    horizon = int(_f(row.get("horizon_days")) or 0)
    time_score = None
    if horizon:
        time_score = 1.0 if held <= horizon else max(0.0, 1.0 - (held - horizon) / max(1, horizon))

    stop_distance = None
    if price is not None and stop is not None and atr and atr > 0:
        stop_distance = 1.0 if (price - stop) / atr >= 1.0 else max(0.0, (price - stop) / atr)

    earnings = None
    if earnings_in_days is not None:
        earnings = 0.0 if 0 <= int(earnings_in_days) <= 3 else 1.0

    inval_level = _f(row.get("invalidation_level"))
    invalidated = bool(inval_level and price is not None and price <= inval_level)
    r_score = None
    if r_now is not None:
        r_score = max(0.0, min(1.0, (r_now + 1.0) / 3.0))  # -1R → 0, +2R → 1

    score = _score(
        {
            "r": r_score,
            "trend": trend,
            "rs": rs,
            "time": time_score,
            "stop_distance": stop_distance,
            "earnings": earnings,
            "invalidation": 0.0 if invalidated else 1.0,
        }
    )

    verdict = "hold"
    reason = "no rule fired"
    new_stop = None
    if invalidated:
        verdict, reason = "close", f"price {price:.2f} is at/below the invalidation level {inval_level:.2f}"
    elif score < 30:
        verdict = "close"
        reason = f"health {score}/100: trend/RS/time all weak"
    elif stop is not None and price is not None and price <= stop:
        verdict, reason = "close", f"price {price:.2f} at/below the stop {stop:.2f}"
    elif r_now is not None and r_now >= 2 and atr:
        verdict = "trail"
        new_stop = round(price - 2 * atr, 2)
        reason = f"{r_now:+.1f}R: trail at 2 ATR ({new_stop:.2f})"
    elif r_now is not None and r_now >= 1:
        verdict = "tighten_stop"
        new_stop = round(entry, 2) if entry else None
        reason = f"{r_now:+.1f}R: move the stop to breakeven"
    elif time_score is not None and held > horizon and (r_now or 0) < 0.5:
        verdict, reason = "close", f"held {held} trading days of a {horizon}-day horizon at {(r_now or 0):+.1f}R"

    return {
        "ledger_id": row.get("id"),
        "symbol": row.get("symbol"),
        "bucket": row.get("bucket"),
        "qty": qty,
        "price": price,
        "entry": entry,
        "stop": stop,
        "target": target,
        "r_now": round(r_now, 3) if r_now is not None else None,
        "r_multiple": row.get("r_multiple"),
        "health": score,
        "verdict": verdict,
        "new_stop": new_stop,
        "reason": reason,
        "held_trading_days": held,
        "horizon_days": horizon or None,
        "invalidated": invalidated,
        "tradable": bool(row.get("tradable", True)),
    }


def _bar_facts(symbol: str, cache=None) -> dict:
    """Trend and ATR inputs from the local bar cache (no network), or empty when absent."""
    try:
        if cache is None:
            from ..data.local_cache import LocalCache

            cache = LocalCache()
        df = cache.load(symbol)
        if df is None or len(df) < 20 or "Close" not in df:
            return {}
        close = df["Close"].dropna()
        if len(close) < 20:
            return {}
        facts = {
            "price": float(close.iloc[-1]),
            "close_20": float(close.tail(20).mean()),
            "close_50": float(close.tail(50).mean()) if len(close) >= 50 else None,
        }
        if "High" in df and "Low" in df:
            atr = (df["High"] - df["Low"]).tail(14).mean()
            if atr == atr and atr > 0:
                facts["atr"] = float(atr)
        return facts
    except Exception:  # noqa: BLE001 — health must not fail on a cache miss
        return {}


def evaluate_book(
    rows: list[dict],
    *,
    quotes: dict[str, float] | None = None,
    earnings_in_days: dict[str, int] | None = None,
    spy_20d: float | None = None,
    now: float | None = None,
) -> list[dict]:
    """A verdict for every open row, worst health first.

    Trend, relative strength and stop distance were three of the five inputs, and none of them
    was ever supplied by this wrapper — two-thirds of the score was a constant neutral. Read the
    cached bars (bounded by the open book) so the verdict means something on Today and the Desk.
    """
    quotes = quotes or {}
    earnings = earnings_in_days or {}
    cache = None
    try:
        from ..data.local_cache import LocalCache

        cache = LocalCache()
    except Exception:  # noqa: BLE001
        cache = None
    if spy_20d is None and cache is not None:
        try:
            spy = cache.load("SPY")
            close = spy["Close"].dropna() if spy is not None and "Close" in spy else None
            if close is not None and len(close) >= 20:
                spy_20d = float(close.iloc[-1] / close.tail(20).mean() - 1.0)
        except Exception:  # noqa: BLE001
            spy_20d = None
    out = []
    for row in rows or []:
        if str(row.get("status") or "open") not in ("open", "pending", "closing"):
            continue
        sym = str(row.get("symbol") or "").upper()
        facts = _bar_facts(sym, cache)
        out.append(
            evaluate_position(
                row,
                price=quotes.get(sym) or facts.get("price"),
                close_20=facts.get("close_20"),
                close_50=facts.get("close_50"),
                atr=facts.get("atr"),
                earnings_in_days=earnings.get(sym),
                spy_20d=spy_20d,
                now=now,
            )
        )
    out.sort(key=lambda v: v.get("health") or 0)
    return out


def needs_llm(verdicts: list[dict], limit: int = 5) -> list[str]:
    """Which ledger ids the LLM should actually be asked about (flagged + two weakest)."""
    ids: list[str] = []
    for v in verdicts or []:
        if v.get("verdict") in ("close", "trail", "tighten_stop") and v.get("ledger_id"):
            ids.append(str(v["ledger_id"]))
    for v in (verdicts or [])[:2]:
        if v.get("ledger_id") and str(v["ledger_id"]) not in ids:
            ids.append(str(v["ledger_id"]))
    return ids[:limit]
