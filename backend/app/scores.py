"""AI Stock Score -- a Kavout-Kai-style composite (1-99) per symbol.

The score blends four price/volume factors derived purely from daily OHLCV,
roughly bell-shaped and centered around 50 so it reads like a percentile.

FACTOR WEIGHTS (documented contract -- do not change silently):

    momentum   0.30   blended 20d / 60d return (0.7 / 0.3), logistic-normalized
    trend      0.25   close vs SMA20 / SMA50 position + SMA20/SMA50 slope
    volatility 0.25   inverse of 20d annualized realized vol (lower vol => higher)
    volume     0.20   20d avg volume vs 60d avg volume ratio (accumulation)
    --------
    total      1.00

Valuation is intentionally *not* included: it requires fundamental data that
is not present in OHLCV (the endpoint only has market data). A future layer can
fold a valuation sub-score in by re-weighting the four factors above.

Every output is stdlib-only and JSON-safe (plain floats, no NaN/Inf/None
surprises -- missing pieces are `None`, not NaN). All functions are pure:
no I/O, no global state.
"""

from __future__ import annotations

import math
from typing import Any

# --- documented factor weights -------------------------------------------
WEIGHTS: dict[str, float] = {
    "momentum": 0.30,
    "trend": 0.25,
    "volatility": 0.25,
    "volume": 0.20,
}

# --- tuning knobs --------------------------------------------------------
MIN_BARS = 61  # need >= 61 closes for the 60d return + SMA50
MOMENTUM_RET20_W = 0.7
MOMENTUM_RET60_W = 0.3
MOMENTUM_LOGISTIC_K = 14.0  # steepness of the momentum logistic map
TREND_SMA20_W = 0.30
TREND_SMA50_W = 0.30
TREND_SLOPE_W = 0.40
TREND_SPAN = 0.05  # pct deviation above/below an SMA that maps to a full +/- step
VOL_LO = 0.10  # annualized vol that maps to volatility score 100
VOL_HI = 0.80  # annualized vol that maps to volatility score 0
VOLUME_SPAN = 0.5  # vol-ratio deviation from 1.0 that maps to a 0/100 extreme


def _clip(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _sigmoid(x: float) -> float:
    # Numerically safe logistic; saturates to 0/1 for large |x|.
    try:
        return 1.0 / (1.0 + math.exp(-x))
    except OverflowError:
        return 1.0 if x > 0 else 0.0


def _series(ohlcv: list[dict], long_key: str, short_key: str) -> list[float]:
    """Extract a numeric series from OHLCV dicts, accepting either the long
    ({date, open, high, low, close, volume}) or the compact ({t,o,h,l,c,v})
    record convention. Non-finite / missing values are dropped."""
    out: list[float] = []
    for row in ohlcv or []:
        if not isinstance(row, dict):
            continue
        v = row.get(long_key, row.get(short_key))
        if v is None:
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(f):
            continue
        out.append(f)
    return out


def _mean(xs: list[float]) -> float | None:
    if not xs:
        return None
    return sum(xs) / len(xs)


def _sma(closes: list[float], n: int) -> float | None:
    if len(closes) < n:
        return None
    return sum(closes[-n:]) / n


def _pct_above_sma(closes: list[float], sma: float | None) -> float | None:
    if not closes or sma is None or sma <= 0:
        return None
    return closes[-1] / sma - 1.0


def _annualized_vol(closes: list[float], window: int = 20) -> float | None:
    """Annualized realized vol from the last `window` daily log-ish returns."""
    if len(closes) < window + 1:
        return None
    seg = closes[-(window + 1):]
    # A zero (or negative) price is bad data, not a -100% return: `cur / prev` on it
    # raises ZeroDivisionError and took the whole score table down with it. Skip the
    # pair instead, and report None when too few usable pairs remain.
    rets = [seg[i] / seg[i - 1] - 1.0 for i in range(1, len(seg)) if seg[i - 1] > 0]
    if not rets:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / max(len(rets) - 1, 1)
    std = math.sqrt(var)
    return std * math.sqrt(252.0)


def compute_symbol_score(symbol: str, ohlcv: list[dict]) -> dict[str, Any]:
    """Compute the AI stock score for one symbol from daily OHLCV bars.

    Args:
        symbol: uppercase ticker.
        ohlcv: list of dicts with either {date, open, high, low, close, volume}
            or {t, o, h, l, c, v} keys.

    Returns:
        {"symbol", "score", "momentum", "trend", "volatility", "volume",
         "factors"}. `score` is an int in [1, 99], or None when there is not
         enough data; the factor sub-scores are floats in [0, 100] (None when
         that factor could not be computed); `factors` holds the raw inputs.
         A non-positive latest close is refused (score None + a note) rather than
         scored, and a zero past close drops just that momentum leg.
    """
    closes = _series(ohlcv, "close", "c")
    volumes = _series(ohlcv, "volume", "v")

    result: dict[str, Any] = {
        "symbol": symbol,
        "score": None,
        "momentum": None,
        "trend": None,
        "volatility": None,
        "volume": None,
        "factors": {"n_bars": len(ohlcv or []), "n_closes": len(closes)},
    }

    if not closes:
        result["factors"]["note"] = "No close prices available."
        return result
    if len(closes) < MIN_BARS:
        result["factors"]["note"] = f"Need >= {MIN_BARS} daily closes (have {len(closes)})."
        return result

    closes = closes[-MIN_BARS:]
    factors: dict[str, Any] = {"n_bars": len(closes)}

    # A non-positive latest close is a fetch artefact (a halted or unadjusted row),
    # not a price. Every factor below is a ratio against it, so refuse rather than
    # emit a plausible-looking score built on nonsense.
    if closes[-1] <= 0:
        result["factors"] = {**factors, "note": "Latest close is not a positive price."}
        return result

    # ---- momentum: blended 20d / 60d return, logistic-normalized ----------
    # Each denominator is a PAST close and can be zero/negative independently of the
    # latest one; dividing by it raised ZeroDivisionError. A missing leg contributes
    # nothing instead of losing the whole symbol.
    ret20 = closes[-1] / closes[-21] - 1.0 if closes[-21] > 0 else None
    ret60 = closes[-1] / closes[-61] - 1.0 if closes[-61] > 0 else None
    momentum = None
    blended = None
    if ret20 is not None and ret60 is not None:
        blended = MOMENTUM_RET20_W * ret20 + MOMENTUM_RET60_W * ret60
        momentum = 100.0 * _sigmoid(blended * MOMENTUM_LOGISTIC_K)
    factors.update(
        {
            "ret_20": ret20,
            "ret_60": ret60,
            "blended_return": blended,
        }
    )

    # ---- trend: close vs SMA20 / SMA50, plus SMA20 vs SMA50 slope ----------
    sma20 = _sma(closes, 20)
    sma50 = _sma(closes, 50)
    rel20 = _pct_above_sma(closes, sma20)
    rel50 = _pct_above_sma(closes, sma50)
    slope = None
    if sma20 is not None and sma50 is not None and sma50 > 0:
        slope = sma20 / sma50 - 1.0
    comps: list[float] = []
    for raw in (rel20, rel50, slope):
        if raw is not None:
            comps.append(_clip(raw / TREND_SPAN, -1.0, 1.0))
    if len(comps) == 3:
        trend = 50.0 + 50.0 * (
            TREND_SMA20_W * comps[0] + TREND_SMA50_W * comps[1] + TREND_SLOPE_W * comps[2]
        )
    else:
        trend = None
    factors.update(
        {
            "close": closes[-1],
            "sma20": sma20,
            "sma50": sma50,
            "close_vs_sma20": rel20,
            "close_vs_sma50": rel50,
            "sma20_vs_sma50": slope,
        }
    )

    # ---- volatility: inverse annualized 20d realized vol ------------------
    ann_vol = _annualized_vol(closes, 20)
    if ann_vol is None:
        volatility = None
    else:
        volatility = 100.0 * _clip((VOL_HI - ann_vol) / (VOL_HI - VOL_LO), 0.0, 1.0)
    factors["ann_vol"] = ann_vol

    # ---- volume: 20d avg vs 60d avg ratio (accumulation) ------------------
    volume = None
    vol_ratio = None
    if len(volumes) >= 60:
        avg20 = _mean(volumes[-20:])
        avg60 = _mean(volumes[-60:])
        if avg20 is not None and avg60 and avg60 > 0:
            vol_ratio = avg20 / avg60
            volume = 50.0 + 50.0 * _clip((vol_ratio - 1.0) / VOLUME_SPAN, -1.0, 1.0)
    factors.update({"avg_vol_20": _mean(volumes[-20:]) if volumes else None,
                    "avg_vol_60": _mean(volumes[-60:]) if len(volumes) >= 60 else None,
                    "vol_ratio": vol_ratio})

    # ---- composite: weighted blend -> int 1-99 ----------------------------
    parts = [(WEIGHTS["momentum"], momentum),
             (WEIGHTS["trend"], trend),
             (WEIGHTS["volatility"], volatility),
             (WEIGHTS["volume"], volume)]
    usable = [(w, v) for w, v in parts if v is not None]
    score = None
    if usable:
        wsum = sum(w for w, _ in usable)
        composite = sum(w * v for w, v in usable) / wsum if wsum else None
        if composite is not None:
            score = int(round(_clip(composite, 1.0, 99.0)))
    result["score"] = score
    result["momentum"] = momentum
    result["trend"] = trend
    result["volatility"] = volatility
    result["volume"] = volume
    result["factors"] = factors
    return result


def score_table(symbols: list[str], ohlcv_map: dict[str, list[dict]]) -> dict[str, dict]:
    """Compute scores for many symbols at once.

    Args:
        symbols: tickers to include (their result is present even with no data).
        ohlcv_map: {symbol: list[OHLCV dicts]}; symbols missing from the map
            (or with no data) get ``score: None`` and are skipped gracefully.

    Returns:
        {symbol: compute_symbol_score(...)} keyed by symbol.
    """
    out: dict[str, dict] = {}
    for sym in symbols:
        rows = ohlcv_map.get(sym) if isinstance(ohlcv_map, dict) else None
        if not rows:
            out[sym] = {
                "symbol": sym,
                "score": None,
                "momentum": None,
                "trend": None,
                "volatility": None,
                "volume": None,
                "factors": {"n_bars": 0, "note": "No data available for symbol."},
            }
            continue
        try:
            out[sym] = compute_symbol_score(sym, rows)
        except Exception as exc:  # noqa: BLE001 — one bad symbol must not empty the table
            # The endpoint wraps the whole loop in one try/except, so a single
            # malformed series used to discard every other symbol's score. Report the
            # failure on the symbol that caused it and keep going.
            out[sym] = {
                "symbol": sym,
                "score": None,
                "momentum": None,
                "trend": None,
                "volatility": None,
                "volume": None,
                "factors": {
                    "n_bars": len(rows),
                    "note": f"Could not compute a score: {type(exc).__name__}: {exc}",
                },
            }
    return out
