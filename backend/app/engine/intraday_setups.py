"""Deterministic intraday scanners & gap-through-stop backtest realism (v0.85)."""

from __future__ import annotations

from typing import Any


def _bar_val(bar: dict[str, Any], key: str, default: float = 0.0) -> float:
    return float(bar.get(key) if bar.get(key) is not None else default)


def scan_orb(
    bars: list[dict[str, Any]],
    *,
    opening_bars: int = 3,
    min_rvol: float = 2.0,
) -> dict[str, Any]:
    """Opening Range Breakout (ORB) detector over intraday OHLCV bar dicts."""
    if not bars or len(bars) <= opening_bars:
        return {"signal": "none", "triggered": False, "reason": "insufficient_bars"}

    opening = bars[:opening_bars]
    or_high = max(_bar_val(b, "high") for b in opening)
    or_low = min(_bar_val(b, "low") for b in opening)
    avg_open_vol = sum(_bar_val(b, "volume") for b in opening) / max(1, len(opening))

    last = bars[-1]
    close = _bar_val(last, "close")
    vol = _bar_val(last, "volume")
    rvol = round(vol / avg_open_vol, 2) if avg_open_vol > 0 else 0.0

    if close > or_high and rvol >= float(min_rvol):
        return {
            "signal": "orb_long",
            "triggered": True,
            "entry": round(close, 4),
            "stop": round(or_low, 4),
            "or_high": round(or_high, 4),
            "or_low": round(or_low, 4),
            "rvol": rvol,
        }
    return {
        "signal": "none",
        "triggered": False,
        "or_high": round(or_high, 4),
        "or_low": round(or_low, 4),
        "rvol": rvol,
    }


def scan_vwap_pullback(bars: list[dict[str, Any]]) -> dict[str, Any]:
    """Detect bullish VWAP reclaim after an intraday pullback below VWAP."""
    if not bars or len(bars) < 3:
        return {"signal": "none", "triggered": False, "reason": "insufficient_bars"}

    cum_pv = 0.0
    cum_v = 0.0
    vwaps: list[float] = []
    for b in bars:
        tp = (_bar_val(b, "high") + _bar_val(b, "low") + _bar_val(b, "close")) / 3.0
        v = max(0.0, _bar_val(b, "volume"))
        cum_pv += tp * v
        cum_v += v
        vwaps.append(cum_pv / cum_v if cum_v > 0 else tp)

    prev_close = _bar_val(bars[-2], "close")
    last_close = _bar_val(bars[-1], "close")
    last_low = _bar_val(bars[-1], "low")
    cur_vwap = vwaps[-1]
    prev_vwap = vwaps[-2]

    reclaimed = prev_close <= prev_vwap and last_close > cur_vwap
    bounce = last_low <= cur_vwap * 1.001 and last_close > cur_vwap and prev_close >= prev_vwap
    if reclaimed or bounce:
        return {
            "signal": "vwap_reclaim",
            "triggered": True,
            "entry": round(last_close, 4),
            "stop": round(min(last_low, cur_vwap) * 0.997, 4),
            "vwap": round(cur_vwap, 4),
        }
    return {"signal": "none", "triggered": False, "vwap": round(cur_vwap, 4)}


def scan_gap_and_go(
    bars: list[dict[str, Any]],
    *,
    prev_close: float,
    min_gap_pct: float = 2.0,
) -> dict[str, Any]:
    """Detect high-relative-momentum Gap-and-Go continuation above first-bar high."""
    if not bars or float(prev_close) <= 0:
        return {"signal": "none", "triggered": False, "reason": "invalid_input"}

    first_open = _bar_val(bars[0], "open")
    first_high = _bar_val(bars[0], "high")
    first_low = _bar_val(bars[0], "low")
    gap_pct = (first_open / float(prev_close) - 1.0) * 100.0
    last_close = _bar_val(bars[-1], "close")

    if gap_pct >= float(min_gap_pct) and last_close > first_high:
        return {
            "signal": "gap_and_go",
            "triggered": True,
            "gap_pct": round(gap_pct, 2),
            "entry": round(last_close, 4),
            "stop": round(first_low, 4),
        }
    return {"signal": "none", "triggered": False, "gap_pct": round(gap_pct, 2)}


def simulate_gap_through_stop(
    open_price: float,
    low_price: float,
    stop_price: float,
    *,
    slippage_bps: float = 5.0,
) -> dict[str, Any]:
    """Model realistic stop fill when a bar opens below ``stop_price`` (gap-through slippage)."""
    o = float(open_price)
    lo = float(low_price)
    st = float(stop_price)
    slip_mult = 1.0 - max(0.0, float(slippage_bps)) / 10000.0

    if o < st:
        fill = round(o * slip_mult, 4)
        return {
            "stopped": True,
            "gapped_through": True,
            "fill_price": fill,
            "slippage_dollars": round(st - fill, 4),
        }
    if lo <= st:
        fill = round(st * slip_mult, 4)
        return {
            "stopped": True,
            "gapped_through": False,
            "fill_price": fill,
            "slippage_dollars": round(st - fill, 4),
        }
    return {"stopped": False, "gapped_through": False, "fill_price": None, "slippage_dollars": 0.0}
