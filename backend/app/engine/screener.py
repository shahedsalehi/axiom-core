"""Market screener and strategy comparison.

Screener ranks a set of cached symbols by simple, fast pre-computed factors
(momentum, trend, volatility, RSI, distance from 52-week high, volume).
Comparison runs one strategy across many symbols (or many strategies across
one symbol) and returns a ranking table.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from . import indicators as ta
from .engine import BacktestConfig, run_backtest


def build_diversified_basket(
    series_map: dict[str, pd.DataFrame],
    n: int = 5,
    lookback: int = 252,
    momentum_window: int = 252,
) -> dict[str, Any]:
    """Pick a low-correlation, high-momentum basket.

    Strategy: score every candidate by 1-year momentum, then greedily build the
    basket — always add the highest-momentum symbol that keeps the average
    pairwise correlation with the existing basket below a (relaxing) threshold.
    Stops once desired size is reached or the universe is exhausted.
    """
    names = [s for s, df in series_map.items() if df is not None and len(df) >= lookback + 20]
    if len(names) < 1:
        raise ValueError("Not enough cached history to construct a basket.")

    closes = pd.DataFrame({s: series_map[s]["Close"] for s in names}).sort_index()
    rets = closes.pct_change().tail(lookback).dropna()
    if len(rets) < 30:
        raise ValueError("Not enough overlapping history for correlation.")

    corr = rets.corr().fillna(0.0)
    mom = {
        s: float(closes[s].iloc[-1] / closes[s].iloc[-1 - momentum_window] - 1.0)
        if len(closes[s]) > momentum_window
        else 0.0
        for s in names
    }

    ranked = sorted(names, key=lambda s: mom.get(s, 0.0), reverse=True)
    if n >= len(names):
        chosen = ranked[:n]
        avg_corr = (corr.loc[chosen, chosen].values.sum() - len(chosen)) / (len(chosen) * (len(chosen) - 1)) if len(chosen) > 1 else 0.0
        return _basket_result(chosen, corr, mom, avg_corr)

    basket = [ranked[0]]
    threshold = 0.9
    # Candidate order by momentum for each addition.
    for candidate in ranked[1:]:
        if len(basket) >= n:
            break
        if candidate in basket:
            continue
        avg = float(corr.loc[candidate, basket].mean())
        if avg <= threshold:
            basket.append(candidate)
    # If we haven't filled the basket, relax threshold and add best remaining.
    if len(basket) < n:
        threshold = 1.0
        for candidate in ranked[1:]:
            if len(basket) >= n:
                break
            if candidate in basket:
                continue
            avg = float(corr.loc[candidate, basket].mean())
            if avg < threshold:
                basket.append(candidate)
    chosen = basket[:n]
    avg_corr = (
        (corr.loc[chosen, chosen].values.sum() - len(chosen)) / (len(chosen) * (len(chosen) - 1))
        if len(chosen) > 1 else 0.0
    )
    return _basket_result(chosen, corr, mom, avg_corr)


def _basket_result(chosen, corr, mom, avg_corr):
    return {
        "symbols": chosen,
        "count": len(chosen),
        "avg_corr": round(float(avg_corr), 4),
        "momentum": {s: round(float(mom[s]), 4) for s in chosen},
        "pairwise": [
            {"a": chosen[i], "b": chosen[j], "corr": round(float(corr.loc[chosen[i], chosen[j]]), 4)}
            for i in range(len(chosen)) for j in range(i + 1, len(chosen))
        ],
    }


def screen(series_map: dict[str, pd.DataFrame], lookback: int = 252, fundamentals: dict[str, dict] | None = None) -> dict[str, Any]:
    """Compute screening factors for each symbol's close series.

    ``fundamentals`` optionally maps symbol -> profile dict (from
    ``get_profile``) so the screen adds fundamental factors: market cap,
    trailing/forward P/E, price-to-book, dividend yield, beta, sector.
    """
    fundamentals = fundamentals or {}
    rows = []
    for sym, df in series_map.items():
        if df is None or len(df) < 60:
            continue
        close = df["Close"]
        r = {}
        last = float(close.iloc[-1])
        prev = float(close.iloc[-1 - lookback]) if len(close) > lookback else float(close.iloc[0])

        r["symbol"] = sym
        r["last"] = round(last, 2)
        if len(close) > lookback:
            r["momentum_1y"] = round((last / prev - 1.0), 4)
        else:
            r["momentum_1y"] = None
        m3 = _chg(close, 63)
        m1 = _chg(close, 21)
        r["momentum_3m"] = round(m3, 4) if m3 is not None else None
        r["momentum_1m"] = round(m1, 4) if m1 is not None else None
        rsi_last = float(ta.rsi(close, 14).iloc[-1]) if len(close) > 20 else None
        r["rsi_14"] = round(rsi_last, 2) if rsi_last is not None and math.isfinite(rsi_last) else None
        r["vol_20"] = round(float(close.pct_change().tail(20).std() * np.sqrt(252)), 4)
        hi_252 = close.tail(252).max()
        lo_252 = close.tail(252).min()
        r["above_200ma"] = bool(last > float(close.rolling(200).mean().iloc[-1])) if len(close) > 200 else None
        r["dist_from_high"] = round(last / max(hi_252, last) - 1.0, 4)
        r["dist_from_low"] = round(last / min(lo_252, last) - 1.0, 4)
        # Simple 50/200 MA crossover trend signal
        if len(close) > 210:
            ma50 = float(close.rolling(50).mean().iloc[-1])
            ma200 = float(close.rolling(200).mean().iloc[-1])
            r["trend"] = "bull" if ma50 > ma200 else "bear"
        else:
            r["trend"] = "flat"

        # Feature #60: fundamental factors from cached profiles (best-effort)
        prof = fundamentals.get(sym) or fundamentals.get(sym.upper()) or {}
        for key in ("market_cap", "trailing_pe", "forward_pe", "price_to_book",
                    "dividend_yield", "beta", "sector", "industry",
                    "shares_outstanding", "week_52_high", "week_52_low"):
            if key in prof and prof[key] is not None:
                v = prof[key]
                if isinstance(v, (int, float)):
                    fv = float(v)
                    if math.isfinite(fv):
                        r[key] = round(fv, 4)
                else:
                    r[key] = v
        if "market_cap" in r and r["market_cap"]:
            r["pe_market_cap"] = "large" if r["market_cap"] >= 10e9 else ("mid" if r["market_cap"] >= 2e9 else "small")
        rows.append(r)

    # default sort: momentum 1y descending
    rows.sort(key=lambda r: r.get("momentum_1y") or 0.0, reverse=True)
    return {"rows": rows, "count": len(rows)}


def compare(
    series_map: dict[str, pd.DataFrame],
    base_cfg: BacktestConfig,
    symbols: list[str],
    strategies: list[str] | None = None,
    primary: str = "sharpe",
) -> dict[str, Any]:
    """Run strategies over symbols and return a matrix + best combos."""
    strat_list = strategies or [base_cfg.strategy]
    symbols = [s for s in symbols if s in series_map]
    if not symbols or not strat_list:
        raise ValueError("No symbols or strategies to compare.")

    rows = []
    for sym in symbols:
        df = series_map[sym]
        for strat in strat_list:
            cfg = BacktestConfig(
                symbol=sym,
                strategy=strat,
                strategy_params=base_cfg.strategy_params,
                start=base_cfg.start,
                end=base_cfg.end,
                initial_capital=base_cfg.initial_capital,
                commission=base_cfg.commission,
                commission_pct=base_cfg.commission_pct,
                slippage_bps=base_cfg.slippage_bps,
                sizing_mode=base_cfg.sizing_mode,
                sizing_params=base_cfg.sizing_params,
                risk_params=base_cfg.risk_params,
                benchmark=base_cfg.benchmark,
                execution=base_cfg.execution,
                rf=base_cfg.rf,
                ann_factor=base_cfg.ann_factor,
            )
            try:
                res = run_backtest(df, cfg)
                rows.append({"symbol": sym, "strategy": strat, **res.metrics})
            except Exception as exc:  # noqa: BLE001
                rows.append({"symbol": sym, "strategy": strat, "error": str(exc)})

    df_out = pd.DataFrame(rows)
    if primary not in df_out.columns:
        raise ValueError(f"Primary metric '{primary}' not available in results.")
    df_out = df_out.dropna(subset=[primary])
    df_out = df_out.sort_values(primary, ascending=False)

    return {
        "strategies": strat_list,
        "symbols": symbols,
        "rows": _sanitize_records(df_out.to_dict(orient="records")),
        "primary": primary,
        "best": [
            _sanitize({s: row[s] for s in ("symbol", "strategy", primary) if s in row})
            for row in df_out.iloc[:1].to_dict(orient="records")
        ],
        "matrix": _to_matrix(df_out, strat_list, primary),
    }


def _sanitize_records(rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        out.append(_sanitize(r))
    return out


def _sanitize(d: dict) -> dict:
    clean = {}
    for k, v in d.items():
        if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
            clean[k] = None
        else:
            clean[k] = v
    return clean


def _chg(series: pd.Series, window: int) -> float | None:
    if len(series) <= window:
        return None
    return round(float(series.iloc[-1] / series.iloc[-1 - window] - 1.0), 4)


def _to_matrix(df: pd.DataFrame, strategies: list[str], primary: str) -> dict[str, Any]:
    """Return [symbol][strategy] -> primary value for the heatmap."""
    pivot = df.pivot(index="symbol", columns="strategy", values=primary)
    entries = []
    for sym in pivot.index:
        row = {}
        for s in strategies:
            v = None
            if s in pivot.columns:
                raw = pivot.at[sym, s]
                if raw == raw and raw not in (float("inf"), float("-inf")):
                    v = float(raw)
            row[s] = v
        entries.append(row)
    return {"rows": entries, "metric": primary, "symbols": list(pivot.index)}


def rank_by_sharpe(series_map: dict[str, pd.DataFrame], base_cfg) -> list[dict]:
    """Run a given strategy over all cached symbols and rank by Sharpe."""
    rows = []
    for sym, df in series_map.items():
        try:
            cfg = BacktestConfig(
                symbol=sym,
                strategy=base_cfg.strategy,
                strategy_params=base_cfg.strategy_params,
                start=base_cfg.start,
                end=base_cfg.end,
                initial_capital=base_cfg.initial_capital,
                commission=base_cfg.commission,
                commission_pct=base_cfg.commission_pct,
                slippage_bps=base_cfg.slippage_bps,
                sizing_mode=base_cfg.sizing_mode,
                sizing_params=base_cfg.sizing_params,
                risk_params=base_cfg.risk_params,
                benchmark=base_cfg.benchmark,
                execution=base_cfg.execution,
                rf=base_cfg.rf,
                ann_factor=base_cfg.ann_factor,
            )
            res = run_backtest(df, cfg)
            rows.append({"symbol": sym, **res.metrics})
        except Exception as exc:  # noqa: BLE001
            rows.append({"symbol": sym, "error": str(exc)})
    rows.sort(key=lambda r: r.get("sharpe", -999), reverse=True)
    return rows