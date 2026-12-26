"""Swing setups — the deterministic candidate screens (plan §3.5, P2-2).

The morning brief used to ask an LLM to pick symbols from whatever happened to be in the bar
cache. These are the screens instead: pure functions over one symbol's OHLCV frame, returning
a scored candidate or ``None``. No model, no look-ahead, and comparable across days.

Rules that matter:

* **No look-ahead.** A screen reads bars up to and including the last row only. The funnel
  tests assert that appending future bars does not change the decision at bar *t*.
* **Levels, not opinions.** Entry is the last close; stop is a structure level (swing low, base
  low, 2 ATR); target is a 2R projection. R:R is therefore always >= 2 by construction, and the
  policy gate re-checks it.
* **A setup is a hypothesis.** Its score is a ranking device, not a probability. The honest
  win rate comes from `setup_stats` (precomputed), not from the screen.
"""

from __future__ import annotations

import logging
import pandas as pd
log = logging.getLogger("axiom.engine.setups")

#: Inverse-ETF map for a bearish expression (§8.3: never short-sell).
INVERSE_MAP = {
    "SPY": "SH",
    "QQQ": "PSQ",
    "IWM": "RWM",
    "DIA": "DOG",
    "TLT": "TBF",
    "GLD": "GLL",
    "XLK": "REW",
    "XLE": "ERY",
    "XLF": "SEF",
}

MIN_BARS = 220


def _col(df: pd.DataFrame, *names: str) -> pd.Series | None:
    for name in names:
        if name in df.columns:
            return pd.to_numeric(df[name], errors="coerce")
    return None


def _sma(series: pd.Series, n: int) -> pd.Series:
    return series.rolling(n, min_periods=n).mean()


def _atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    high = _col(df, "High", "high")
    low = _col(df, "Low", "low")
    close = _col(df, "Close", "close")
    if high is None or low is None or close is None:
        return pd.Series(dtype=float)
    prev = close.shift(1)
    tr = pd.concat([high - low, (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
    return tr.rolling(n, min_periods=max(2, n // 2)).mean()


def _rsi(series: pd.Series, n: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(n, min_periods=n).mean()
    loss = (-delta.clip(upper=0)).rolling(n, min_periods=n).mean()
    rs = gain / loss.replace(0, pd.NA)
    return 100 - (100 / (1 + rs))


def _last(series: pd.Series, offset: int = 1) -> float | None:
    try:
        value = series.iloc[-offset]
        return None if pd.isna(value) else float(value)
    except (IndexError, ValueError):
        return None


def _candidate(
    symbol: str,
    setup: str,
    df: pd.DataFrame,
    *,
    stop: float,
    target: float | None = None,
    target_mult: float = 2.0,
    score: float = 0.0,
    features: dict | None = None,
    instrument: str = "stock",
) -> dict | None:
    close_series = _col(df, "Close", "close")
    close = _last(close_series) if close_series is not None else None
    atr = _last(_atr(df))
    if not close or not stop or stop >= close:
        return None
    # The ATR band (Q2-3): a stop closer than one ATR is noise, so the minimum distance is enforced
    # as a risk rule (the position is sized from it either way); a stop beyond four ATR is rejected
    # rather than reshaped, because that is a position the desk cannot size.
    if atr and atr > 0:
        distance = (close - stop) / atr
        if distance > 4.0:
            return None
        if distance < 1.0:
            stop = close - 1.0 * atr
    risk = close - stop
    entry = close
    if target is None or target <= entry:
        target = entry + target_mult * risk
    rr = (target - entry) / risk if risk else None
    if rr is None or rr < 2.0:
        # A structural target that does not clear the policy's minimum R:R is not a candidate.
        # The gate would refuse it; reshaping the target to 2R is what this review removed.
        return None
    return {
        "symbol": symbol.upper(),
        "setup_type": setup,
        "side": "long",
        "instrument": instrument,
        "entry": round(entry, 2),
        "stop": round(stop, 2),
        "target": round(target, 2),
        "rr": round(rr, 2),
        "stop_atr": round((entry - stop) / atr, 2) if atr else None,
        "atr": round(atr, 3) if atr else None,
        "score": round(float(score), 3),
        "features": features or {},
        "horizon_days": 15,
        "thesis": "",
        "invalidation": f"daily close below {round(stop, 2)}",
    }


# --------------------------------------------------------------------------- screens


def pullback_in_uptrend(symbol: str, df: pd.DataFrame) -> dict | None:
    """Trend up, short-term dip: the highest-quality swing setup for a 1-10 trade/week pace."""
    if df is None or len(df) < MIN_BARS:
        return None
    close = _col(df, "Close", "close")
    low = _col(df, "Low", "low")
    if close is None or low is None:
        return None
    c = _last(close)
    s50, s200 = _last(_sma(close, 50)), _last(_sma(close, 200))
    rsi2 = _last(_rsi(close, 2))
    high20 = _last(close.rolling(20, min_periods=10).max())
    if not (c and s50 and s200 and high20):
        return None
    if not (c > s50 > s200):
        return None
    pullback = (high20 - c) / high20 if high20 else 0.0
    if not (pullback >= 0.02 or (rsi2 is not None and rsi2 < 12)):
        return None
    swing_low = _last(low.rolling(5, min_periods=3).min())
    if not swing_low:
        return None
    score = 1.0 + min(pullback * 10, 0.6) + (0.3 if rsi2 is not None and rsi2 < 5 else 0.0)
    return _candidate(
        symbol,
        "pullback_in_uptrend",
        df,
        stop=round(swing_low * 0.995, 2),
        target=high20,  # the prior swing high is the structural target (Q2-3)
        score=score,
        features={"rsi2": round(rsi2, 1) if rsi2 is not None else None, "pullback_pct": round(pullback * 100, 2)},
    )


def breakout_base(symbol: str, df: pd.DataFrame) -> dict | None:
    """A tight base at the highs with volume drying up — the classic continuation entry."""
    if df is None or len(df) < MIN_BARS:
        return None
    close = _col(df, "Close", "close")
    high = _col(df, "High", "high")
    low = _col(df, "Low", "low")
    volume = _col(df, "Volume", "volume")
    if close is None or high is None or low is None:
        return None
    c = _last(close)
    hi20, lo20 = _last(high.rolling(20, min_periods=10).max()), _last(low.rolling(20, min_periods=10).min())
    atr = _last(_atr(df))
    if not (c and hi20 and lo20 and atr):
        return None
    if (hi20 - lo20) / atr > 6.0:  # too wide to be a base
        return None
    if (hi20 - c) / c > 0.03:  # not near the high
        return None
    dry_up = None
    if volume is not None:
        avg = _last(volume.rolling(20, min_periods=10).mean())
        last_vol = _last(volume)
        if avg and last_vol:
            dry_up = last_vol / avg
            if dry_up > 1.1:  # volume should be drying up, not surging
                return None
    score = 1.1 + (0.3 if dry_up is not None and dry_up < 0.7 else 0.0)
    return _candidate(
        symbol,
        "breakout_base",
        df,
        stop=round(lo20 * 0.995, 2),
        # measured move: twice the height of the base projected from the breakout
        target=round(c + 2 * (hi20 - lo20), 2),
        score=score,
        features={"range_atr": round((hi20 - lo20) / atr, 2), "volume_ratio": round(dry_up, 2) if dry_up else None},
    )


def relative_strength_leader(symbol: str, df: pd.DataFrame, spy: pd.DataFrame | None = None) -> dict | None:
    """Top-decile strength near a 52-week high; the trend-following alternative to a dip buy."""
    if df is None or len(df) < MIN_BARS:
        return None
    close = _col(df, "Close", "close")
    low = _col(df, "Low", "low")
    if close is None or low is None:
        return None
    c = _last(close)
    if not c:
        return None
    high52 = _last(close.rolling(252, min_periods=200).max())
    if not high52 or (high52 - c) / c > 0.06:
        return None
    ret63 = (c / _last(close, 64)) - 1 if _last(close, 64) else None
    rs = None
    if ret63 is not None and spy is not None and len(spy) > 64:
        spy_close = _col(spy, "Close", "close")
        spy_ret = (_last(spy_close) / _last(spy_close, 64)) - 1 if spy_close is not None and _last(spy_close, 64) else None
        if spy_ret is not None:
            rs = ret63 - spy_ret
    if rs is not None and rs <= 0:
        return None
    swing_low = _last(low.rolling(20, min_periods=10).min())
    if not swing_low:
        return None
    return _candidate(
        symbol,
        "relative_strength_leader",
        df,
        stop=round(swing_low * 0.995, 2),
        target=high52,  # the 52-week high is the structural objective
        score=1.2 + min((rs or 0.0) * 3, 0.8),
        features={"rs_63d": round(rs * 100, 2) if rs is not None else None, "from_high_pct": round((high52 - c) / c * 100, 2)},
    )


def sector_rotation(symbol: str, df: pd.DataFrame, spy: pd.DataFrame | None = None) -> dict | None:
    """A sector ETF whose relative strength versus SPY is turning up (satellite bucket)."""
    if df is None or len(df) < 120:
        return None
    close = _col(df, "Close", "close")
    low = _col(df, "Low", "low")
    if close is None or low is None or spy is None:
        return None
    spy_close = _col(spy, "Close", "close")
    if spy_close is None or len(spy_close) < 120:
        return None
    c, s = _last(close), _last(spy_close)
    c21, s21 = _last(close, 22), _last(spy_close, 22)
    c63, s63 = _last(close, 64), _last(spy_close, 64)
    if not all([c, s, c21, s21, c63, s63]):
        return None
    rs21 = (c / c21 - 1) - (s / s21 - 1)
    rs63 = (c / c63 - 1) - (s / s63 - 1)
    if not (rs21 > 0 and rs21 > rs63 / 3):
        return None
    swing_low = _last(low.rolling(20, min_periods=10).min())
    if not swing_low:
        return None
    return _candidate(
        symbol,
        "sector_rotation",
        df,
        stop=round(swing_low * 0.995, 2),
        score=1.0 + min(rs21 * 5, 0.7),
        features={"rs_21d": round(rs21 * 100, 2), "rs_63d": round(rs63 * 100, 2)},
    )


def mean_reversion_oversold_quality(symbol: str, df: pd.DataFrame) -> dict | None:
    """A quality name stretched below its 20-day mean but above its 200-day (buy the dip)."""
    if df is None or len(df) < MIN_BARS:
        return None
    close = _col(df, "Close", "close")
    low = _col(df, "Low", "low")
    if close is None or low is None:
        return None
    c = _last(close)
    s200 = _last(_sma(close, 200))
    if not c or not s200 or c <= s200:
        return None
    mean20 = _last(_sma(close, 20))
    std20 = _last(close.rolling(20, min_periods=10).std())
    if not mean20 or not std20:
        return None
    z = (c - mean20) / std20
    if z > -1.5:
        return None
    swing_low = _last(low.rolling(10, min_periods=5).min())
    if not swing_low:
        return None
    return _candidate(
        symbol,
        "mean_reversion_oversold_quality",
        df,
        stop=round(swing_low * 0.99, 2),
        score=0.9 + min(abs(z) * 0.2, 0.5),
        features={"z_20d": round(z, 2)},
    )


def speculative_momentum(symbol: str, df: pd.DataFrame) -> dict | None:
    """High-relative-strength momentum for the 5-10% speculative sleeve. Tight risk only."""
    if df is None or len(df) < 120:
        return None
    close = _col(df, "Close", "close")
    low = _col(df, "Low", "low")
    volume = _col(df, "Volume", "volume")
    if close is None or low is None:
        return None
    c = _last(close)
    c21 = _last(close, 22)
    if not c or not c21:
        return None
    ret21 = c / c21 - 1
    if ret21 < 0.10:
        return None
    if volume is not None:
        avg = _last(volume.rolling(20, min_periods=10).mean())
        last = _last(volume)
        if avg and last and last < avg * 1.2:  # needs expansion
            return None
    swing_low = _last(low.rolling(10, min_periods=5).min())
    if not swing_low:
        return None
    return _candidate(
        symbol,
        "speculative_momentum",
        df,
        stop=round(swing_low * 0.99, 2),
        score=0.8 + min(ret21, 1.0),
        features={"ret_21d": round(ret21 * 100, 2)},
    )


def bearish_expression(symbol: str, df: pd.DataFrame) -> dict | None:
    """A downtrend, expressed as the inverse ETF rather than a short sale (§8.3).

    Deliberately **unpriced**: the inverse ETF has its own quote and its own ATR, so inventing
    entry/stop levels for it here would be fabricating data (an inverse ETF trades near $20,
    not at the underlying's price). The result is a *suggestion* that the brief must price from
    the inverse ETF's own bars, and the funnel only turns it into a candidate when those bars
    are in the universe.
    """
    inverse = INVERSE_MAP.get(symbol.upper())
    if not inverse or df is None or len(df) < MIN_BARS:
        return None
    close = _col(df, "Close", "close")
    if close is None:
        return None
    c = _last(close)
    s50, s200 = _last(_sma(close, 50)), _last(_sma(close, 200))
    if not (c and s50 and s200) or not (c < s50 < s200):
        return None
    return {
        "symbol": inverse,
        "underlying": symbol.upper(),
        "setup_type": "bearish_expression",
        "side": "long",
        "instrument": "inverse_etf",
        "short_via": "inverse_etf",
        "needs_levels": True,
        "horizon_days": 10,
        "score": 0.9,
        "entry": None,
        "stop": None,
        "target": None,
        "rr": None,
        "features": {
            "underlying": symbol.upper(),
            "note": "inverse ETF: needs its own levels; decay makes this a short hold",
        },
        "thesis": f"{symbol.upper()} is below its 50- and 200-day; express bearish exposure via {inverse}",
        "invalidation": f"{symbol.upper()} reclaims its 50-day",
    }


SCREENS = {
    "pullback_in_uptrend": pullback_in_uptrend,
    "breakout_base": breakout_base,
    "relative_strength_leader": relative_strength_leader,
    "sector_rotation": sector_rotation,
    "mean_reversion_oversold_quality": mean_reversion_oversold_quality,
    "speculative_momentum": speculative_momentum,
    "bearish_expression": bearish_expression,
}


def evaluate_symbol(symbol: str, df: pd.DataFrame, *, spy: pd.DataFrame | None = None, setups: list[str] | None = None) -> list[dict]:
    """Run every screen (or the caller's subset) over one symbol and keep all hits."""
    out: list[dict] = []
    for name in setups or list(SCREENS):
        fn = SCREENS.get(name)
        if fn is None:
            continue
        try:
            if name in ("relative_strength_leader", "sector_rotation"):
                hit = fn(symbol, df, spy)
            else:
                hit = fn(symbol, df)
        except Exception as exc:  # noqa: BLE001 — one bad frame must not stop the funnel
            log.debug("screen %s failed for %s: %s", name, symbol, exc)
            hit = None
        if hit:
            out.append(hit)
    return out
