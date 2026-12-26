"""The technical snapshot: one tool that answers "what is the tape doing?".

The research agent can compute indicators ad hoc through backtests, but there was no single
call that returned the *state* of a symbol — trend vs range, momentum, participation, where
price sits in its own distribution, and the levels that matter. That gap is why technical
analysis in a brief read like prose with numbers sprinkled on it.

This tool returns a compact, JSON-safe snapshot:

* ``regime`` — trend / range / transition, ADX, choppiness, realized volatility
* ``indicators`` — a curated set, each with its percentile in the last year and a plain state
* ``levels`` — support/resistance from swing structure, ATR, and distance to each
* ``scorecard`` — five -1..+1 reads (trend, momentum, mean reversion, participation, volatility)

Every value comes from the cached daily bars; nothing is invented. With fewer bars than an
indicator needs, that row is ``null`` rather than a warm-up artefact.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from ...engine import indicators as ind
from ._base import _cache, _clean, _first, _load, _num

#: How much history the snapshot reads. 252 bars is the percentile window; two years leaves
#: room for the longest warm-up (mass index, coppock) without reading the whole cache.
_LOOKBACK_DAYS = 760


def _val(series: pd.Series, index: int = -1) -> float | None:
    try:
        value = float(series.iloc[index])
    except (IndexError, TypeError, ValueError):
        return None
    return None if not np.isfinite(value) else value


def _pct_rank(series: pd.Series) -> float | None:
    clean = series.dropna()
    if len(clean) < 20:
        return None
    latest = clean.iloc[-1]
    return round(100.0 * float((clean <= latest).mean()), 1)


def _state(value: float | None, low: float, high: float, labels: tuple[str, str, str]) -> str | None:
    """Map a bounded oscillator onto 'oversold / neutral / overbought'-style labels."""
    if value is None:
        return None
    if value <= low:
        return labels[0]
    if value >= high:
        return labels[2]
    return labels[1]


def _regime(df: pd.DataFrame) -> dict[str, Any]:
    adx_s, plus_di, minus_di = ind.directional_movement(df)
    chop = ind.choppiness(df)
    close = df["Close"]
    vol = ind.rolling_volatility(close)
    adx_now, chop_now = _val(adx_s), _val(chop)
    di_plus, di_minus = _val(plus_di), _val(minus_di)
    trend = "unknown"
    if adx_now is not None and chop_now is not None:
        if adx_now >= 25 and chop_now < 50:
            trend = "trending"
        elif adx_now < 20 or chop_now >= 60:
            trend = "ranging"
        else:
            trend = "transition"
    direction = "flat"
    if di_plus is not None and di_minus is not None:
        direction = "up" if di_plus > di_minus else "down"
    return {
        "trend": trend,
        "direction": direction,
        "adx": _round(adx_now),
        "plus_di": _round(di_plus),
        "minus_di": _round(di_minus),
        "choppiness": _round(chop_now),
        "volatility_pct": _round(_val(vol) * 100.0 if _val(vol) is not None else None),
        "volatility_percentile": _pct_rank(vol),
    }


def _levels(df: pd.DataFrame) -> dict[str, Any]:
    closes = df["Close"]
    close = float(closes.iloc[-1])
    atr_now = _val(ind.atr(df))
    support = _val(df["Low"].rolling(20, min_periods=20).min().shift(1))
    resistance = _val(df["High"].rolling(20, min_periods=20).max().shift(1))
    swing_low = _val(df["Low"].rolling(60, min_periods=60).min().shift(1))
    swing_high = _val(df["High"].rolling(60, min_periods=60).max().shift(1))

    def _dist(level: float | None) -> float | None:
        if level is None or not close:
            return None
        return round(100.0 * (level / close - 1.0), 2)

    return {
        "close": _round(close),
        "sma_20": _round(_val(ind.sma(closes, 20))),
        "sma_50": _round(_val(ind.sma(closes, 50))),
        "sma_200": _round(_val(ind.sma(closes, 200))),
        "atr": _round(atr_now),
        "atr_pct": _round(100.0 * atr_now / close) if atr_now and close else None,
        "support_20d": _round(support),
        "resistance_20d": _round(resistance),
        "support_60d": _round(swing_low),
        "resistance_60d": _round(swing_high),
        "dist_to_support_pct": _dist(support),
        "dist_to_resistance_pct": _dist(resistance),
        # A stop inside one ATR is noise; the reflection prompt in outcomes.py names this
        # exact failure. Surfacing the number lets the model size it deliberately.
        "one_atr_below": _round(close - atr_now) if atr_now else None,
        "two_atr_below": _round(close - 2 * atr_now) if atr_now else None,
    }


def _indicator_rows(df: pd.DataFrame) -> list[dict[str, Any]]:
    close = df["Close"]
    rsi_s = ind.rsi(close)
    macd_line, macd_signal, macd_hist = ind.macd(close)
    stoch_k, stoch_d = ind.stochastic(df)
    srsi_k, srsi_d = ind.stoch_rsi(close)
    bb_up, bb_mid, bb_low = ind.bollinger(close)
    kc_up, kc_mid, kc_low = ind.keltner(df)
    adx_s, plus_di, minus_di = ind.directional_movement(df)
    aroon_up, aroon_down = ind.aroon(df)
    ppo_line, ppo_sig, ppo_hist = ind.ppo(close)
    vtx_plus, vtx_minus = ind.vortex(df)
    elder_bull, elder_bear = ind.elder_ray(df)
    don_up, don_low = ind.donchian(close)
    trix_s = ind.trix(close)
    obv_s = ind.obv(df)
    mfi_s = ind.mfi(df)
    cmf = ind.chaikin_money_flow(df)
    fi = ind.force_index(df)
    vw = ind.vwap(df)
    ulc = ind.ulcer_index(close)
    atr_n = ind.natr(df)
    copp = ind.coppock(close)
    mass = ind.mass_index(df)
    fisher = ind.fisher_transform(df)
    dpo_s = ind.dpo(close)
    slope = ind.linreg_slope(close)
    cmo = ind.chande_momentum(close)
    zs = ind.zscore(close)
    bb_width = (bb_up - bb_low) / bb_mid.replace(0, np.nan) * 100

    rows = [
        ("rsi_14", _val(rsi_s), _state(_val(rsi_s), 30, 70, ("oversold", "neutral", "overbought"))),
        ("stoch_k", _val(stoch_k), _state(_val(stoch_k), 20, 80, ("oversold", "neutral", "overbought"))),
        ("stoch_d", _val(stoch_d), None),
        ("stoch_rsi_k", _val(srsi_k), _state(_val(srsi_k), 20, 80, ("oversold", "neutral", "overbought"))),
        ("stoch_rsi_d", _val(srsi_d), None),
        ("macd", _val(macd_line), None),
        ("macd_signal", _val(macd_signal), None),
        ("macd_hist", _val(macd_hist), "positive" if (_val(macd_hist) or 0) > 0 else "negative"),
        ("ppo_hist", _val(ppo_hist), None),
        ("adx_14", _val(adx_s), None),
        ("plus_di", _val(plus_di), None),
        ("minus_di", _val(minus_di), None),
        ("aroon_up", _val(aroon_up), None),
        ("aroon_down", _val(aroon_down), None),
        ("vortex_plus", _val(vtx_plus), None),
        ("vortex_minus", _val(vtx_minus), None),
        ("trix", _val(trix_s), None),
        ("cmo_14", _val(cmo), _state(_val(cmo), -50, 50, ("oversold", "neutral", "overbought"))),
        ("bb_percent_b", _bb_percent_b(df, bb_up, bb_low), None),
        ("bb_width_pct", _val(bb_width), None),
        ("keltner_position", _keltner_position(df, kc_up, kc_low), None),
        ("donchian_upper", _val(don_up), None),
        ("donchian_lower", _val(don_low), None),
        ("mfi_14", _val(mfi_s), _state(_val(mfi_s), 20, 80, ("oversold", "neutral", "overbought"))),
        ("obv_slope_20", _slope_pct(obv_s), None),
        ("cmf_20", _val(cmf), None),
        ("force_index", _val(fi), None),
        ("vwap_20", _val(vw), None),
        ("ulcer_14", _val(ulc), None),
        ("natr_14", _val(atr_n), None),
        ("coppock", _val(copp), None),
        ("mass_index", _val(mass), None),
        ("fisher", _val(fisher), None),
        ("dpo", _val(dpo_s), None),
        ("linreg_slope_20", _val(slope), None),
        ("zscore_20", _val(zs), None),
        ("elder_bull", _val(elder_bull), None),
        ("elder_bear", _val(elder_bear), None),
        ("mom_63", _pct_change(close, 63), None),
        ("mom_252", _pct_change(close, 252), None),
        ("realized_vol_20", _val(ind.rolling_volatility(close)) * 100.0
         if _val(ind.rolling_volatility(close)) is not None else None, None),
    ]
    out = []
    for name, value, state in rows:
        if value is None:
            out.append({"name": name, "value": None, "pct_1y": None, "state": None})
            continue
        series = _series_for(name, locals())
        out.append(
            {
                "name": name,
                "value": _round(value, 2),
                "pct_1y": _pct_rank(series) if isinstance(series, pd.Series) else None,
                "state": state,
            }
        )
    return out


def _bb_percent_b(df: pd.DataFrame, upper: pd.Series, lower: pd.Series) -> float | None:
    span = (upper - lower).iloc[-1]
    if not np.isfinite(span) or span == 0:
        return None
    return float((df["Close"].iloc[-1] - lower.iloc[-1]) / span)


def _keltner_position(df: pd.DataFrame, upper: pd.Series, lower: pd.Series) -> float | None:
    span = (upper - lower).iloc[-1]
    if not np.isfinite(span) or span == 0:
        return None
    return float((df["Close"].iloc[-1] - lower.iloc[-1]) / span)


def _slope_pct(series: pd.Series, period: int = 20) -> float | None:
    clean = series.dropna()
    if len(clean) < period + 1 or clean.iloc[-period] == 0:
        return None
    return float(100.0 * (clean.iloc[-1] / clean.iloc[-period] - 1.0))


def _pct_change(series: pd.Series, period: int) -> float | None:
    clean = series.dropna()
    if len(clean) <= period:
        return None
    base = clean.iloc[-period - 1]
    if base == 0:
        return None
    return float(100.0 * (clean.iloc[-1] / base - 1.0))


def _series_for(name: str, local: dict[str, Any]) -> pd.Series | None:
    """The raw series behind a row, so `pct_1y` is that indicator's own distribution."""
    mapping = {
        "rsi_14": "rsi_s", "stoch_k": "stoch_k", "stoch_d": "stoch_d",
        "stoch_rsi_k": "srsi_k", "stoch_rsi_d": "srsi_d",
        "macd": "macd_line", "macd_signal": "macd_signal", "macd_hist": "macd_hist",
        "ppo_hist": "ppo_hist", "adx_14": "adx_s", "plus_di": "plus_di", "minus_di": "minus_di",
        "aroon_up": "aroon_up", "aroon_down": "aroon_down", "vortex_plus": "vtx_plus",
        "vortex_minus": "vtx_minus", "trix": "trix_s", "cmo_14": "cmo",
        "bb_percent_b": None, "bb_width_pct": "bb_width", "keltner_position": None,
        "donchian_upper": "don_up", "donchian_lower": "don_low", "mfi_14": "mfi_s",
        "obv_slope_20": "obv_s", "cmf_20": "cmf", "force_index": "fi", "vwap_20": "vw",
        "ulcer_14": "ulc", "natr_14": "atr_n", "coppock": "copp", "mass_index": "mass",
        "fisher": "fisher", "dpo": "dpo_s", "linreg_slope_20": "slope", "zscore_20": "zs",
        "elder_bull": "elder_bull", "elder_bear": "elder_bear",
        "realized_vol_20": None,
    }
    key = mapping.get(name)
    value = local.get(key) if key else None
    return value if isinstance(value, pd.Series) else None


def _round(value: float | None, digits: int = 2) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number, digits) if np.isfinite(number) else None


def _scorecard(rows: dict[str, dict[str, Any]], regime: dict[str, Any], levels: dict[str, Any]) -> dict[str, Any]:
    """Five -1..+1 reads. Each is a blend of indicators that measure the same thing."""

    def get(name: str) -> float | None:
        return rows.get(name, {}).get("value")

    def clamp(value: float) -> float:
        return round(max(-1.0, min(1.0, value)), 2)

    rsi = get("rsi_14")
    macd_hist = get("macd_hist")
    adx = regime.get("adx")
    direction = regime.get("direction")

    trend = 0.0
    if direction == "up":
        trend += 0.6
    elif direction == "down":
        trend -= 0.6
    if adx is not None:
        trend *= min(1.0, max(0.2, adx / 40.0))
    macd_bias = 0.3 if (macd_hist or 0) > 0 else -0.3
    trend = clamp(trend + macd_bias)

    momentum = 0.0
    for key, weight in (("mom_63", 0.5), ("trix", 0.2), ("cmo_14", 0.15), ("coppock", 0.15)):
        value = get(key)
        if value is None:
            continue
        momentum += weight * (1.0 if value > 0 else -1.0)
    momentum = clamp(momentum)

    mean_reversion = 0.0
    if rsi is not None:
        mean_reversion += (50.0 - rsi) / 50.0
    z = get("zscore_20")
    if z is not None:
        mean_reversion += -z / 2.0
    mean_reversion = clamp(mean_reversion)

    participation = 0.0
    for key, weight in (("obv_slope_20", 0.5), ("cmf_20", 0.3), ("force_index", 0.2)):
        value = get(key)
        if value is None:
            continue
        participation += weight * (1.0 if value > 0 else -1.0)
    participation = clamp(participation)

    vol_pct = regime.get("volatility_percentile")
    volatility = 0.0
    if vol_pct is not None:
        volatility = clamp((vol_pct - 50.0) / 50.0)

    return {
        "trend": trend,
        "momentum": momentum,
        "mean_reversion": mean_reversion,
        "participation": participation,
        "volatility": volatility,
        "note": (
            "Each value is -1..+1. mean_reversion is positive when price is stretched to the "
            "downside (a bounce candidate), not a bullish trend call."
        ),
    }


def _live_partial_bar(symbol: str, df: pd.DataFrame) -> dict[str, Any] | None:
    """Today's live quote as a partial daily bar, when the cache stops before today.

    A daily backtest must use completed bars, but "why did it fall today?" is a question about
    the current session. This overlay lets the technicals see the gap while the report labels it
    partial; the backtest deliberately does not use it.
    """
    from ...data import market_hours
    from ...data.fetcher import get_quotes

    now = datetime.now(market_hours.EASTERN)
    today = now.date()
    if not market_hours.is_market_open(now):
        return None
    if df is not None and not df.empty and df.index[-1].date() >= today:
        return None
    try:
        quote = (get_quotes([symbol]) or [{}])[0]
    except Exception:  # noqa: BLE001 — a quote failure must leave the snapshot on daily bars
        return None
    price = _num(quote.get("price")) or _num(quote.get("last"))
    if price is None:
        return None
    open_ = _num(quote.get("open")) or price
    high = _num(quote.get("day_high")) or max(open_, price)
    low = _num(quote.get("day_low")) or min(open_, price)
    volume = _num(quote.get("volume"))
    return {
        "date": today.isoformat(),
        "open": open_,
        "high": high,
        "low": low,
        "close": price,
        "volume": volume if volume and volume > 0 else None,
        "source": "live_quote",
    }


def technicals_snapshot(symbol: str, as_of: str | None = None, refresh: bool = True, live: bool = True) -> dict[str, Any]:
    """Compute the snapshot from the local bar cache (refreshing a stale live window)."""
    sym = (symbol or "").strip().upper()
    if not sym:
        raise ValueError("'symbol' is required")
    from ...data.market_hours import EASTERN

    end = as_of or datetime.now(EASTERN).date().isoformat()
    start = (date.fromisoformat(end[:10]) - timedelta(days=_LOOKBACK_DAYS)).isoformat()
    df = _load(sym, start, end, refresh=refresh and not as_of)
    if as_of:
        df = df[df.index <= pd.Timestamp(end)]
    if df is None or len(df) < 30:
        raise ValueError(f"Not enough history for '{sym}' to compute a snapshot")

    partial = _live_partial_bar(sym, df) if (live and not as_of) else None
    if partial:
        row = pd.DataFrame(
            [
                {
                    "Open": partial["open"],
                    "High": partial["high"],
                    "Low": partial["low"],
                    "Close": partial["close"],
                    "Volume": partial["volume"],
                }
            ],
            index=[pd.Timestamp(partial["date"])],
        )
        df = pd.concat([df, row])

    regime = _regime(df)
    levels = _levels(df)
    rows = _indicator_rows(df)
    by_name = {row["name"]: row for row in rows}
    warnings = []
    if len(df) < 252:
        warnings.append("fewer than 252 bars: percentile columns are narrative, not statistical")
    if regime["adx"] is None:
        warnings.append("ADX unavailable (insufficient history)")
    if partial:
        warnings.append(
            "last bar is today's partial live quote (volume and indicators can change intraday); "
            "a daily backtest uses completed bars only"
        )
    meta = _cache().get_meta(sym)

    return _clean(
        {
            "ok": True,
            "symbol": sym,
            "as_of": end[:10],
            "last_bar": str(df.index[-1].date()),
            "completed_through": (
                str(df.index[-2].date()) if partial and len(df) >= 2 else str(df.index[-1].date())
            ),
            "bars": int(len(df)),
            "partial_bar": partial,
            "bar_provenance": {
                "last_fetch_source": meta.get("source"),
                "last_fetch": meta.get("last_fetch"),
                "basis": "cached daily OHLCV; a live quote overlay is identified separately",
            },
            "regime": regime,
            "levels": levels,
            "indicators": rows,
            "scorecard": _scorecard(by_name, regime, levels),
            "warnings": warnings,
            "note": (
                "Read regime before indicators: an oscillator's threshold means something "
                "different in a trend than in a range. Percentiles are against this symbol's "
                "own last year, not against other symbols."
            ),
        }
    )


def t_technicals_snapshot(params: dict) -> dict:
    """Technical state of one symbol: regime, indicators with percentile context, levels."""
    symbol = str(_first(params, "symbol", default="")).strip()
    as_of = str(_first(params, "as_of", default="") or "").strip() or None
    try:
        return technicals_snapshot(symbol, as_of=as_of)
    except Exception as exc:  # noqa: BLE001 - a snapshot is never worth raising over
        return {"ok": False, "symbol": symbol.upper(), "error": str(exc)}


__all__ = ["t_technicals_snapshot", "technicals_snapshot"]
