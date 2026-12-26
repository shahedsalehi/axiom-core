"""Transaction Cost Analysis (TCA) — feature #19.

Compares every *filled* order against the market at the moment of execution
(arrival price) and against the day's VWAP, so the desk can see the real
slippage gap between backtest assumptions (slippage_bps) and live fills.

Methodology
-----------
- **Arrival price**: the open of the first bar that contains (or immediately
  follows) the fill timestamp. When only daily bars are available we use the
  open of the bar on the fill's trading day; if that is missing we fall back
  to the prior day's close. This is the price the order was "aiming at" when
  it was submitted.
- **VWAP**: volume-weighted average price over the bars covering the fill day
  up to and including the fill time (intraday) or the whole day (daily).
- **Slippage**: signed cost of the fill versus the benchmark. A buy filling
  *above* the benchmark and a sell filling *below* it are both a cost
  (positive slippage $ and bps). Computed as:
      slippage$ = (benchmark - fill_price) * qty   for buys
      slippage$ = (fill_price - benchmark) * qty   for sells
  so a positive number always means "we paid more / received less than the
  benchmark" (a real cost).
- **bps**: slippage$ relative to notional value (qty * fill_price), x10000.

This module is pure-python (stdlib only) and JSON-safe: any missing price
data yields ``None`` / empty aggregates, never a crash.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger("axiom.tca")

_BPS = 10_000.0


def _f(v) -> float | None:
    try:
        if v is None:
            return None
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            return None
        return f
    except (TypeError, ValueError):
        return None


def _parse_dt(value) -> datetime | None:
    """Best-effort parse of an ISO-ish timestamp string/float to UTC datetime."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip()
    if not s:
        return None
    # trim trailing 'Z' and fractional seconds for older pythons
    s = s.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        pass
    # try a handful of common formats
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _to_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _bar_dt(bar: dict) -> datetime | None:
    return _to_utc(_parse_dt(bar.get("t")))


def _bar_day(dt: datetime | None) -> str | None:
    return dt.strftime("%Y-%m-%d") if dt is not None else None


def _benchmark_from_bars(bars: list[dict], fill_dt: datetime | None) -> dict:
    """Compute {arrival, vwap} for a fill from a list of bar dicts.

    Bars are assumed sorted ascending by timestamp. Intraday bars carry a
    time-of-day; daily bars carry only a date (midnight). We select the window
    of bars covering the fill's trading day.
    """
    if not bars:
        return {"arrival": None, "vwap": None}

    fill_day = _bar_day(fill_dt)
    if fill_day is None:
        return {"arrival": None, "vwap": None}

    # Determine if the bars are intraday (any bar has a time component != 00:00)
    intraday = False
    for b in bars:
        bdt = _bar_dt(b)
        if bdt is not None and (bdt.hour or bdt.minute):
            intraday = True
            break

    day_bars: list[dict] = []
    for b in bars:
        bdt = _bar_dt(b)
        if bdt is None:
            continue
        if _bar_day(bdt) == fill_day:
            if intraday and fill_dt is not None:
                # keep only bars at or before the fill time (no look-ahead)
                if bdt <= fill_dt:
                    day_bars.append(b)
            else:
                day_bars.append(b)

    if not day_bars:
        # fall back to prior day's close for arrival (fill day missing)
        for b in reversed(bars):
            bdt = _bar_dt(b)
            if bdt is not None and bdt < (fill_dt or datetime.max.replace(tzinfo=timezone.utc)):
                prev = _f(b.get("c"))
                return {"arrival": prev, "vwap": prev}
        return {"arrival": None, "vwap": None}

    arrival = _f(day_bars[0].get("o"))
    if arrival is None:
        arrival = _f(day_bars[0].get("c"))

    # volume-weighted average over the window
    num = 0.0
    den = 0.0
    for b in day_bars:
        typ = _f(b.get("c")) or _f(b.get("o"))
        vol = _f(b.get("v")) or 0.0
        if typ is None:
            continue
        num += typ * vol
        den += vol
    vwap = (num / den) if den > 0 else None
    if vwap is None:
        vwap = arrival

    return {"arrival": arrival, "vwap": vwap}


def _slippage(fill: float, benchmark: float, side: str, qty: float) -> dict:
    """Signed slippage $ and bps for one fill vs one benchmark."""
    qty = _f(qty) or 0.0
    if fill is None or benchmark is None or qty <= 0:
        return {"slippage$": None, "slippage_bps": None}
    side = str(side or "").lower()
    if side == "sell":
        diff = (benchmark - fill) * qty          # received less than bench -> positive cost (bad)
    else:  # buy
        diff = (fill - benchmark) * qty          # paid more than bench -> positive cost (bad)
    notional = qty * fill if fill else None
    bps = (diff / notional * _BPS) if notional else None
    return {"slippage$": round(diff, 4), "slippage_bps": round(bps, 2) if bps is not None else None}


def analyze_order(order: dict, bars: list[dict] | None = None) -> dict:
    """Analyze one filled order against arrival and VWAP.

    ``order`` expects: {symbol, filled_avg_price, filled_at, side, filled_qty, ...}.
    ``bars`` is an optional ascending list of {t,o,h,l,c,v} dicts for the symbol
    (intraday preferred; daily is a documented fallback).

    Returns a JSON-safe per-order TCA row. Never raises.
    """
    symbol = str(order.get("symbol") or "").upper()
    side = str(order.get("side") or "").lower()
    fill = _f(order.get("filled_avg_price"))
    qty = _f(order.get("filled_qty")) or _f(order.get("qty"))
    fill_dt = _to_utc(_parse_dt(order.get("filled_at")))

    bench = _benchmark_from_bars(bars or [], fill_dt)

    row: dict[str, Any] = {
        "symbol": symbol,
        "side": side,
        "qty": qty,
        "fill_price": fill,
        "arrival_price": bench["arrival"],
        "vwap": bench["vwap"],
        "slippage_arrival$": None,
        "slippage_arrival_bps": None,
        "slippage_vwap$": None,
        "slippage_vwap_bps": None,
        "timestamp": order.get("filled_at"),
        "id": str(order.get("id") or ""),
        "data_source": _data_source(bars, fill_dt),
    }

    if fill is None or bench["arrival"] is None and bench["vwap"] is None:
        return row

    if bench["arrival"] is not None:
        s = _slippage(fill, bench["arrival"], side, qty)
        row["slippage_arrival$"] = s["slippage$"]
        row["slippage_arrival_bps"] = s["slippage_bps"]
    if bench["vwap"] is not None:
        s = _slippage(fill, bench["vwap"], side, qty)
        row["slippage_vwap$"] = s["slippage$"]
        row["slippage_vwap_bps"] = s["slippage_bps"]
    return row


def _data_source(bars: list[dict] | None, fill_dt: datetime | None) -> str:
    """Describe which bar basis was used (for the UI caveat)."""
    if not bars:
        return "none"
    for b in bars:
        bdt = _bar_dt(b)
        if bdt is not None and (bdt.hour or bdt.minute):
            return "intraday"
    return "daily"


def tca_overview(orders: list[dict], bars_map: dict | None = None) -> dict:
    """Aggregate analyzed TCA rows.

    ``orders`` is a list of per-order rows (as produced by ``analyze_order``).
    ``bars_map`` is accepted for API compatibility with the endpoint but the
    rows already carry their slippage numbers.

    Graceful when data is missing: rows without slippage are excluded from
    averages but still counted in ``orders_analyzed``.
    """
    bars_map = bars_map or {}
    rows = [r for r in orders if isinstance(r, dict)]
    analyzed = len(rows)

    total_filled_value = 0.0
    total_slippage = 0.0
    wsum_arrival = 0.0          # notional-weighted arrival bps
    wsum_vwap = 0.0
    notional_arrival = 0.0
    notional_vwap = 0.0

    by_symbol: dict[str, dict] = {}
    by_side: dict[str, dict] = {}

    for r in rows:
        qty = _f(r.get("qty")) or 0.0
        fill = _f(r.get("fill_price"))
        notional = qty * fill if fill is not None else 0.0
        total_filled_value += notional or 0.0

        sym = str(r.get("symbol") or "?").upper()
        side = str(r.get("side") or "?").lower()

        s_a = _f(r.get("slippage_arrival$"))
        b_a = _f(r.get("slippage_arrival_bps"))
        b_v = _f(r.get("slippage_vwap_bps"))

        if s_a is not None:
            total_slippage += s_a
        if b_a is not None and notional:
            wsum_arrival += b_a * notional
            notional_arrival += notional
        if b_v is not None and notional:
            wsum_vwap += b_v * notional
            notional_vwap += notional

        bs = by_symbol.setdefault(
            sym, {"symbol": sym, "orders": 0, "total_slippage": 0.0, "wsum_bps": 0.0, "notional": 0.0}
        )
        bs["orders"] += 1
        if s_a is not None:
            bs["total_slippage"] += s_a
        if b_a is not None and notional:
            bs["wsum_bps"] += b_a * notional
            bs["notional"] += notional

        bd = by_side.setdefault(
            side, {"side": side, "orders": 0, "total_slippage": 0.0, "wsum_bps": 0.0, "notional": 0.0}
        )
        bd["orders"] += 1
        if s_a is not None:
            bd["total_slippage"] += s_a
        if b_a is not None and notional:
            bd["wsum_bps"] += b_a * notional
            bd["notional"] += notional

    by_symbol_list = []
    for s in sorted(by_symbol.values(), key=lambda x: -abs(x["total_slippage"])):
        by_symbol_list.append(
            {
                "symbol": s["symbol"],
                "orders": s["orders"],
                "avg_slippage_bps": round(s["wsum_bps"] / s["notional"], 2) if s["notional"] else None,
                "total_slippage": round(s["total_slippage"], 4),
            }
        )

    by_side_list = []
    for sd in sorted(by_side.values(), key=lambda x: -abs(x["total_slippage"])):
        by_side_list.append(
            {
                "side": sd["side"],
                "orders": sd["orders"],
                "avg_bps": round(sd["wsum_bps"] / sd["notional"], 2) if sd["notional"] else None,
                "total_slippage": round(sd["total_slippage"], 4),
            }
        )

    return {
        "orders_analyzed": analyzed,
        "total_filled_value": round(total_filled_value, 2),
        "total_slippage": round(total_slippage, 4),
        "avg_slippage_bps": round(wsum_arrival / notional_arrival, 2) if notional_arrival else None,
        "avg_slippage_vwap_bps": round(wsum_vwap / notional_vwap, 2) if notional_vwap else None,
        "by_symbol": by_symbol_list,
        "by_side": by_side_list,
    }
