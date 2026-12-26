"""Verified data snapshot grounding (G2).

Provides `verified_snapshot` and `verified_snapshot_block` for prompt
injection. All numbers come from the cached history (LocalCache / fetcher)
and are rounded to 4 dp.  NEVER raises — returns {} / "" on failure.
"""

from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any

import pandas as pd

try:
    from ..engine.indicators import rsi as _ind_rsi  # type: ignore
    from ..engine.indicators import sma as _ind_sma  # type: ignore
    from ..engine.indicators import rolling_volatility as _ind_vol  # type: ignore
except Exception:  # noqa: BLE001
    _ind_sma = None  # type: ignore
    _ind_rsi = None  # type: ignore
    _ind_vol = None  # type: ignore

try:
    from ..data.local_cache import LocalCache as _BaseLocalCache  # noqa: F401
    LocalCache = _BaseLocalCache  # exposed for patching via app.agent.snapshot.LocalCache
except Exception:  # noqa: BLE001
    LocalCache = None  # type: ignore
    _BaseLocalCache = None  # type: ignore


def _round4(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    # pandas NA
    try:
        if pd.isna(f):
            return None
    except Exception:
        pass
    return round(f, 4)


def _sma(series: pd.Series, period: int) -> pd.Series:
    if _ind_sma is not None:
        try:
            return _ind_sma(series, period)
        except Exception:
            pass
    return series.rolling(period, min_periods=period).mean()


def _rsi(series: pd.Series, period: int = 14) -> pd.Series:
    if _ind_rsi is not None:
        try:
            s = _ind_rsi(series, period)
            # _ind_rsi returns NaN for pure up trends (zero loss -> NaN); fix that case with fallback
            if s is not None and len(s):
                try:
                    last = s.iloc[-1]
                    if not pd.isna(last):
                        return s
                except Exception:
                    return s
        except Exception:
            pass
    # fallback fixed Wilder (handles zero loss -> RSI 100)

    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    # division by zero yields inf -> RSI 100; 0/0 yields NaN -> fill 50
    rs = avg_gain / avg_loss
    rsi = 100 - (100 / (1 + rs))
    # flat series case: both avg zero => rsi NaN -> neutral 50, but keep warmup NaNs
    try:
        flat = (avg_gain == 0) & (avg_loss == 0) & rsi.isna()
        # only fill where we have enough history (not warmup) -> where period met
        rsi = rsi.mask(flat, 50)
    except Exception:
        pass
    return rsi


def _vol20(series: pd.Series, period: int = 20) -> float | None:
    try:
        if _ind_vol is not None:
            s = _ind_vol(series, period)
            if s is not None and len(s):
                v = s.iloc[-1]
                try:
                    if pd.isna(v):
                        return None
                except Exception:
                    pass
                # indicators returns decimal; convert to pct
                return float(v) * 100.0
    except Exception:
        pass
    # fallback: std of daily returns * sqrt(252) * 100
    try:
        ret = series.pct_change()
        vol = ret.rolling(period, min_periods=period).std() * math.sqrt(252) * 100.0
        v = vol.iloc[-1] if len(vol) else None
        if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
            return None
        try:
            if pd.isna(v):
                return None
        except Exception:
            pass
        return float(v)
    except Exception:
        return None


def verified_snapshot(symbol: str, lookback_bars: int = 250) -> dict:
    """Return a verified snapshot for ``symbol`` from cached history.

    Schema: {symbol, as_of, price, change_1d_pct, sma_20, sma_50,
             sma_200, rsi_14, vol_20d_pct, high_52w, low_52w}
    Rounded to 4 dp. NEVER raises — returns {} when data missing.
    """
    try:
        if not isinstance(symbol, str):
            return {}
        sym = symbol.strip().upper()
        if not sym:
            return {}
        # Load cached history - always import fresh so monkeypatch of app.data.local_cache.LocalCache works
        try:
            from ..data.local_cache import LocalCache as _LC  # type: ignore

            cache = _LC()
            df = cache.load(sym)
        except Exception:
            # fallback to module-level alias (supports patching app.agent.snapshot.LocalCache)
            try:
                _LC2 = globals().get("LocalCache")
                if _LC2 is None:
                    return {}
                cache = _LC2()
                df = cache.load(sym)
            except Exception:
                return {}
        if df is None or df.empty:
            return {}
        # slice lookback_bars
        try:
            if lookback_bars and len(df) > lookback_bars:
                df = df.iloc[-lookback_bars:]
        except Exception:
            pass
        if df is None or df.empty or "Close" not in df.columns:
            return {}
        close = df["Close"]
        # ensure sorted
        try:
            close = close.sort_index()
        except Exception:
            pass
        if close.empty:
            return {}
        # price and as_of
        try:
            price_raw = float(close.iloc[-1])
            if not math.isfinite(price_raw):
                return {}
        except Exception:
            return {}
        # as_of from index
        try:
            as_of_val = df.index.max()
            if isinstance(as_of_val, pd.Timestamp):
                as_of = as_of_val.date().isoformat()
            else:
                as_of = str(pd.to_datetime(as_of_val).date())
        except Exception:
            as_of = date.today().isoformat()

        # change 1d
        change_1d_pct = None
        try:
            if len(close) >= 2:
                prev = float(close.iloc[-2])
                if prev and math.isfinite(prev) and prev != 0:
                    change_1d_pct = float(close.iloc[-1] / prev - 1.0)
        except Exception:
            change_1d_pct = None

        # SMAs
        sma20 = sma50 = sma200 = None
        try:
            s20 = _sma(close, 20)
            v = s20.iloc[-1] if len(s20) else None
            sma20 = float(v) if v is not None and not pd.isna(v) else None  # type: ignore
        except Exception:
            sma20 = None
        try:
            s50 = _sma(close, 50)
            v = s50.iloc[-1] if len(s50) else None
            sma50 = float(v) if v is not None and not pd.isna(v) else None  # type: ignore
        except Exception:
            sma50 = None
        try:
            s200 = _sma(close, 200)
            v = s200.iloc[-1] if len(s200) else None
            sma200 = float(v) if v is not None and not pd.isna(v) else None  # type: ignore
        except Exception:
            sma200 = None

        # RSI14
        rsi14 = None
        try:
            rs = _rsi(close, 14)
            v = rs.iloc[-1] if len(rs) else None
            rsi14 = float(v) if v is not None and not pd.isna(v) else None  # type: ignore
        except Exception:
            rsi14 = None

        # vol 20d
        vol20 = None
        try:
            vol20 = _vol20(close, 20)
        except Exception:
            vol20 = None

        # 52w high/low: use High/Low if present else Close
        high52 = low52 = None
        try:
            # consider up to 252 trading days => last 252 rows or whole df if smaller
            window = df.tail(252) if len(df) > 252 else df
            if "High" in window.columns and window["High"].notna().any():
                high52 = float(window["High"].max())
            else:
                high52 = float(window["Close"].max())
            if "Low" in window.columns and window["Low"].notna().any():
                low52 = float(window["Low"].min())
            else:
                low52 = float(window["Close"].min())
        except Exception:
            high52 = low52 = None

        return {
            "symbol": sym,
            "as_of": as_of,
            "price": _round4(price_raw),
            "change_1d_pct": _round4(change_1d_pct),
            "sma_20": _round4(sma20),
            "sma_50": _round4(sma50),
            "sma_200": _round4(sma200),
            "rsi_14": _round4(rsi14),
            "vol_20d_pct": _round4(vol20),
            "high_52w": _round4(high52),
            "low_52w": _round4(low52),
        }
    except Exception:
        return {}


def verified_snapshot_block(symbols: list[str]) -> str:
    """Markdown block for prompt injection.

    Header:
      ## VERIFIED SNAPSHOT (as of <date>)
      Ground every price/indicator claim in these numbers. Any other number must cite a source.
      | symbol | price | chg1d | sma20 | sma50 | sma200 | rsi14 | vol20d | 52wH | 52wL |
    One row per symbol (skip failures). Returns "" if all fail. NEVER raises.
    """
    try:
        if not symbols:
            return ""
        rows: list[dict] = []
        as_of = None
        for sym in symbols:
            try:
                snap = verified_snapshot(str(sym))
                if not snap:
                    continue
                rows.append(snap)
                if as_of is None:
                    as_of = snap.get("as_of")
            except Exception:
                continue
        if not rows:
            return ""
        if not as_of:
            try:
                as_of = date.today().isoformat()
            except Exception:
                as_of = datetime.now().strftime("%Y-%m-%d")
        lines: list[str] = []
        lines.append(f"## VERIFIED SNAPSHOT (as of {as_of})")
        lines.append("Ground every price/indicator claim in these numbers. Any other number must cite a source.")
        lines.append("| symbol | price | chg1d | sma20 | sma50 | sma200 | rsi14 | vol20d | 52wH | 52wL |")
        lines.append("|---|---|---|---|---|---|---|---|---|---|")

        def _fmt(v: Any) -> str:
            if v is None:
                return "--"
            try:
                if isinstance(v, float):
                    # already rounded to 4 dp; format with 4 dp when finite
                    if math.isnan(v) or math.isinf(v):
                        return "--"
                    return f"{v:.4f}"
                # handle int etc
                f = float(v)
                if math.isnan(f) or math.isinf(f):
                    return "--"
                return f"{f:.4f}"
            except Exception:
                return str(v)

        for snap in rows:
            lines.append(
                "| {symbol} | {price} | {chg} | {sma20} | {sma50} | {sma200} | {rsi} | {vol} | {h52} | {l52} |".format(
                    symbol=snap.get("symbol", ""),
                    price=_fmt(snap.get("price")),
                    chg=_fmt(snap.get("change_1d_pct")),
                    sma20=_fmt(snap.get("sma_20")),
                    sma50=_fmt(snap.get("sma_50")),
                    sma200=_fmt(snap.get("sma_200")),
                    rsi=_fmt(snap.get("rsi_14")),
                    vol=_fmt(snap.get("vol_20d_pct")),
                    h52=_fmt(snap.get("high_52w")),
                    l52=_fmt(snap.get("low_52w")),
                )
            )
        return "\n".join(lines)
    except Exception:
        return ""
