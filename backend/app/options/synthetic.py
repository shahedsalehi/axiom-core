"""Synthetic historical options reconstruction (feature #39).

yfinance (and free sources generally) provide only *current* option chains —
there is no historical options tape. To backtest options strategies we
reconstruct plausible historical option prices from the underlying's daily
OHLCV using a Black-Scholes pricer and a configurable implied-volatility
surface model.

IV model (per bar, per expiry, per strike):
    iv(S, K, T) = base * (1 + skew * ln(K/S) + term * (sqrt(T) - sqrt(T_ref)))
where
    base  = a flat level (default: rolling 20-day realized vol) or override
    skew  < 0 gives the usual put skew (calls cheaper, puts richer)
    term  > 0 makes longer tenors carry more IV (normal term structure)
    T_ref = 30 trading days reference tenor

Every bar, for each tenor and a strike grid around spot, the module stores
call/put prices + greeks so the backtester (feature #40) can simulate
entries, rolls, assignment and expiry P&L without re-pricing.

LIMITATIONS (documented honestly):
  - European pricing (no early-exercise premium for US-style options).
  - IV surface is a model, not market data — use it for strategy shape/robustness,
    not for exact market pricing. If a real historical options feed is later
    obtained, swap this module's output for it (same schema).
"""

from __future__ import annotations

import math
from typing import Any

import pandas as pd

from .bs import bs_greeks

TREF = 30  # reference tenor in trading days


def _realized_vol(close: pd.Series, window: int = 20) -> pd.Series:
    rets = close.pct_change().dropna()
    return rets.rolling(window).std() * math.sqrt(252)


def strike_grid(spot: float, lo_pct: float = 0.70, hi_pct: float = 1.30, step: float | None = None) -> list[float]:
    """Strike grid around spot. Step defaults to ~1% of spot rounded to $1."""
    if step is None:
        step = max(1.0, round(spot * 0.01))
    lo = spot * lo_pct
    hi = spot * hi_pct
    n = max(2, int(round((hi - lo) / step)) + 1)
    return [round(lo + i * step, 2) for i in range(n)]


def iv_for(spot: float, K: float, T_years: float, base_iv: float, skew: float, term: float) -> float:
    """IV surface value for one (S, K, T)."""
    iv = base_iv * (1.0 + skew * math.log(K / spot) + term * (math.sqrt(max(T_years, 1e-9)) - math.sqrt(TREF / 252.0)))
    return max(iv, 0.03)  # floor at 3% so prices stay sane


def reconstruct_history(
    underlying: pd.DataFrame,
    expiries_days: list[int] | None = None,
    atm_iv: float | None = None,
    skew: float = -0.15,
    term: float = 0.10,
    rate: float = 0.05,
    lo_pct: float = 0.70,
    hi_pct: float = 1.30,
) -> dict[str, Any]:
    """Reconstruct a synthetic options surface over the underlying's history.

    Returns a list-of-bars structure; each bar has the spot and one chain per
    tenor, where chain = {dte, strikes, calls[], puts[], ivs[]} aligned arrays.
    """
    if underlying is None or len(underlying) < 30:
        raise ValueError("Need >= 30 bars of underlying to reconstruct options.")
    expiries_days = expiries_days or [7, 30, 60, 90, 180]
    close = underlying["Close"]
    roll_iv = _realized_vol(close)
    base_iv_default = float(roll_iv.median()) if roll_iv.notna().any() else 0.25
    # align rolling IV to the close index (rolling() drops the lead NaNs)
    roll_iv = roll_iv.reindex(close.index).ffill().fillna(base_iv_default)

    idx = underlying.index
    n = len(idx)
    bars = []
    for i in range(n):
        spot = float(close.iloc[i])
        base = float(atm_iv) if atm_iv else float(roll_iv.iloc[i])
        base = max(base, 0.05)
        strikes = strike_grid(spot, lo_pct, hi_pct)
        chains = []
        for dte in expiries_days:
            # The chain is labelled with an actual tenor, so price it at that
            # tenor. Deriving T from an index clamp made the last ~30 bars quote
            # a "30-day" option with one day to expiry.
            T_years = max(dte / 252.0, 1e-4)
            ivs = [iv_for(spot, K, T_years, base, skew, term) for K in strikes]
            calls = []
            puts = []
            for K, iv in zip(strikes, ivs):
                g_c = bs_greeks(spot, K, T_years, rate, iv, "call")
                g_p = bs_greeks(spot, K, T_years, rate, iv, "put")
                calls.append({"price": g_c["price"], "delta": g_c["delta"], "iv": iv})
                puts.append({"price": g_p["price"], "delta": g_p["delta"], "iv": iv})
            chains.append({"dte": dte, "strikes": strikes, "calls": calls, "puts": puts, "ivs": [round(x, 4) for x in ivs]})
        bars.append({"date": idx[i].strftime("%Y-%m-%d"), "spot": round(spot, 4), "chains": chains})

    return {
        "symbol": underlying.attrs.get("symbol", ""),
        "rate": rate,
        "iv_model": {"atm_iv": atm_iv, "skew": skew, "term": term, "base_iv_default": round(base_iv_default, 4)},
        "expiries_days": expiries_days,
        "n_bars": len(bars),
        "start": bars[0]["date"] if bars else None,
        "end": bars[-1]["date"] if bars else None,
        "bars": bars,
    }


def quote(surface: dict[str, Any], date: str, dte: int, strike: float, kind: str) -> dict | None:
    """Nearest-strike quote lookup for a (date, dte, strike, kind)."""
    for bar in surface["bars"]:
        if bar["date"] == date:
            for chain in bar["chains"]:
                if chain["dte"] == dte:
                    strikes = chain["strikes"]
                    i = min(range(len(strikes)), key=lambda k: abs(strikes[k] - strike))
                    side = chain["calls" if kind == "call" else "puts"][i]
                    return {
                        "date": date, "dte": dte, "strike": strikes[i],
                        "spot": bar["spot"], "kind": kind, **side,
                    }
            return None
    return None
