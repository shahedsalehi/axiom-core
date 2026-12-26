"""Bucket allocation: is the book shaped the way the policy says it should be?

The owner's philosophy is 70% core index ETFs (held at Questrade, traded by hand), 10-20%
satellite, 5-10% speculative. Nothing in the app could answer "where am I versus that?"
because positions lived only at the broker and the brief sized against a strategy simulator.

This module is pure: ledger rows in, an allocation report out. It converts CAD rows with a
supplied FX rate, counts open risk from the ledger's stops, and turns a band breach into a
**manual** suggestion for the external core sleeve (never an order — plan §8.1).
"""

from __future__ import annotations

import logging
from typing import Any

from .policy import BUCKETS, bucket_of, normalize

log = logging.getLogger("axiom.portfolio.allocation")

#: Rows with this bucket are suggestions for a manual broker, not orders.
_EXTERNAL_BROKERS = {"questrade"}


def _f(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        f = float(value)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def row_value(row: dict, marks: dict[str, float] | None = None, fx_cad_usd: float = 1.0) -> float:
    """Mark-to-market value of one ledger row in USD.

    Preference: a live mark, the broker's current price, an imported ``market_value`` (divided by
    qty), then cost. The imported value used to be documented but never read, so a Questrade core
    sleeve was valued at cost (review #2 F8).
    """
    marks = marks or {}
    sym = str(row.get("symbol") or "").upper()
    qty = _f(row.get("qty")) or 0.0
    price = _f(marks.get(sym)) or _f(row.get("current_price")) or _f(row.get("last_price"))
    if price is None:
        mv = _f(row.get("market_value"))
        if mv and qty:
            price = mv / qty
    if price is None:
        price = _f(row.get("avg_entry"))
    value = qty * (price or 0.0)
    if str(row.get("currency") or "USD").upper() == "CAD":
        value *= float(fx_cad_usd or 1.0)
    return value


def snapshot(
    rows: list[dict],
    *,
    equity: float | None = None,
    cash: float | None = None,
    marks: dict[str, float] | None = None,
    policy: dict | None = None,
    trades_this_week: int = 0,
    fx_cad_usd: float = 1.0,
) -> dict:
    """Bucket percentages, band drift, open risk and manual core suggestions."""
    pol = normalize(policy)
    open_rows = [r for r in (rows or []) if str(r.get("status") or "open") in ("open", "pending")]

    by_bucket: dict[str, float] = {b: 0.0 for b in BUCKETS}
    for row in open_rows:
        bucket = str(row.get("bucket") or bucket_of(row.get("symbol"), pol))
        if bucket not in by_bucket:
            bucket = "satellite"
        by_bucket[bucket] += row_value(row, marks, fx_cad_usd)

    invested = sum(by_bucket.values())
    nav = _f(equity)
    if nav is None or nav <= 0:
        nav = invested + max(0.0, _f(cash) or 0.0)
    if nav <= 0:
        return {
            "nav": 0.0,
            "buckets": {b: {"value": 0.0, "pct": 0.0, "target": None, "min": None, "max": None, "status": "empty"} for b in by_bucket},
            "cash_pct": 0.0,
            "invested_pct": 0.0,
            "open_risk_pct": 0.0,
            "open_risk_dollars": 0.0,
            "trades_this_week": int(trades_this_week),
            "drift": [],
            "suggestions": [],
            "note": "no equity or positions to allocate",
        }

    buckets: dict[str, dict] = {}
    drift: list[dict] = []
    for name in BUCKETS:
        value = by_bucket.get(name, 0.0)
        pct = value / nav * 100.0
        band = (pol.get("buckets") or {}).get(name) or {}
        target = _f(band.get("target"))
        lo = _f(band.get("min"))
        hi = _f(band.get("max"))
        status = "ok"
        if hi is not None and pct > hi * 100.0 + 0.01:
            status = "over"
        elif lo is not None and pct < lo * 100.0 - 0.01:
            status = "under"
        buckets[name] = {
            "value": round(value, 2),
            "pct": round(pct, 2),
            "target": round(target * 100.0, 2) if target is not None else None,
            "min": round(lo * 100.0, 2) if lo is not None else None,
            "max": round(hi * 100.0, 2) if hi is not None else None,
            "status": status,
        }
        if status != "ok" and target is not None:
            drift.append(
                {
                    "bucket": name,
                    "status": status,
                    "pct": round(pct, 2),
                    "target_pct": round(target * 100.0, 2),
                    "delta_pct": round(pct - target * 100.0, 2),
                    "delta_dollars": round(value - target * nav, 2),
                }
            )

    open_risk_dollars = 0.0
    for row in open_rows:
        if not row.get("tradable", True):
            continue
        entry = _f(row.get("avg_entry"))
        stop = _f(row.get("stop_plan"))
        qty = abs(_f(row.get("qty")) or 0.0)
        if entry is not None and stop is not None and qty:
            per_share = abs(entry - stop)
            risk = per_share * qty
            if str(row.get("currency") or "USD").upper() == "CAD":
                risk *= float(fx_cad_usd or 1.0)
            open_risk_dollars += risk

    cash_value = max(0.0, nav - invested)
    suggestions: list[dict] = []
    for item in drift:
        name = item["bucket"]
        if name != "core" or abs(item["delta_pct"]) < 1.0:
            continue
        action = "buy" if item["delta_pct"] < 0 else "trim"
        amount = abs(item["delta_dollars"])
        manual = bool((pol.get("core_external") or {}).get("enabled", True))
        suggestions.append(
            {
                "bucket": name,
                "action": action,
                "amount_usd": round(amount, 2),
                "manual": manual,
                "broker": (pol.get("core_external") or {}).get("broker_label", "questrade"),
                "message": (
                    "Core is {pct:.1f}% vs {target:.1f}% target — {action} about ${amount:,.0f} of "
                    "index ETF{where}".format(
                        pct=item["pct"],
                        target=item["target_pct"],
                        action=action,
                        amount=amount,
                        where=" at Questrade (manual)" if manual else "",
                    )
                ),
            }
        )

    return {
        "nav": round(nav, 2),
        "buckets": buckets,
        "cash_pct": round(cash_value / nav * 100.0, 2),
        "invested_pct": round(invested / nav * 100.0, 2),
        "open_risk_pct": round(open_risk_dollars / nav * 100.0, 3),
        "open_risk_dollars": round(open_risk_dollars, 2),
        "trades_this_week": int(trades_this_week),
        "drift": drift,
        "suggestions": suggestions,
        "fx_cad_usd": float(fx_cad_usd or 1.0),
        "external_holdings": sum(1 for r in open_rows if not r.get("tradable", True)),
    }


def book(rows: list[dict], *, equity: float, policy: dict | None = None, trades_this_week: int = 0) -> dict:
    """The compact book dict :func:`app.portfolio.policy.check` expects."""
    snap = snapshot(rows, equity=equity, policy=policy, trades_this_week=trades_this_week)
    return {
        "equity": float(equity or 0.0),
        "buckets_pct": {name: data["pct"] for name, data in snap["buckets"].items()},
        "open_risk_pct": snap["open_risk_pct"],
        "trades_this_week": int(trades_this_week),
        "positions": [
            {
                "symbol": r.get("symbol"),
                "bucket": r.get("bucket"),
                "qty": r.get("qty"),
                "value": round(row_value(r), 2),
                "tradable": bool(r.get("tradable", True)),
            }
            for r in (rows or [])
            if str(r.get("status") or "open") in ("open", "pending")
        ],
    }
