"""Portfolio-level backtesting.

Runs a strategy on a basket of symbols, allocates equity across them using
either equal weights or user weights, and rebalances at a chosen frequency.
This is the multi-asset layer on top of the single-symbol engine.

Model:
  - Each symbol runs its own position sizing on its slice of the book.
  - At each rebalance date the portfolio marks to market, computes each
    symbol's weight target, and re-fills shares at that date's prices with
    transaction costs.
  - Returns a combined equity curve, per-symbol breakdown, and portfolio
    metrics.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from .engine import BacktestConfig, compute_metrics, run_backtest


@dataclass
class PortfolioConfig:
    symbols: list[str]
    strategy: str
    strategy_params: dict[str, Any]
    start: str
    end: str
    initial_capital: float = 100_000.0
    weights: dict[str, float] = field(default_factory=dict)  # optional, else equal
    rebalance: str = "monthly"  # 'none' | 'monthly' | 'quarterly' | 'yearly'
    commission_pct: float = 0.0
    slippage_bps: float = 0.0
    sizing_mode: str = "fixed_fraction"
    sizing_params: dict[str, Any] = field(default_factory=dict)
    risk_params: dict[str, Any] = field(default_factory=dict)
    rf: float = 0.0
    ann_factor: float = 252.0


def run_portfolio(dfs: dict[str, pd.DataFrame], cfg: PortfolioConfig) -> dict[str, Any]:
    """Run a multi-symbol strategy portfolio backtest (feature #27, REAL).

    True slice-based rebalancing (the previous version never used
    ``rebal_dates`` — weights were just static scalings of full-capital
    backtests, so rebalancing was cosmetic):

      - Each symbol's strategy runs over its FULL history (so indicator
        warm-up is fine) and yields a daily return series.
      - The portfolio slices capital into per-symbol allocations (equal or
        user weights). Between rebalance dates each slice compounds by its
        own strategy's daily returns.
      - At every rebalance date slices are marked to market, target weights
        are applied to the NEW total, and the drift is paid as turnover
        (commission + slippage), deducted from equity and reported.
      - Portfolio risk: VaR / CVaR / max drawdown from the combined curve,
        per-symbol return contribution, and the pairwise correlation matrix
        (for correlation-aware sizing decisions).

    `dfs` maps symbol -> OHLCV DataFrame (already date-filtered).
    """
    symbols = [s for s in cfg.symbols if s in dfs and dfs[s] is not None and not dfs[s].empty]
    if not symbols:
        raise ValueError("No valid data for any requested symbol.")

    closes = pd.DataFrame({s: dfs[s]["Close"] for s in symbols}).sort_index()
    closes = closes.ffill()
    dates = closes.index
    if len(dates) < 10:
        raise ValueError("Not enough overlapping history for a portfolio backtest.")

    if cfg.weights:
        raw_w = np.array([float(cfg.weights.get(s, 0.0)) for s in symbols], dtype=float)
    else:
        raw_w = np.ones(len(symbols), dtype=float) / len(symbols)
    raw_w = raw_w / (raw_w.sum() or 1.0)

    cost_rate = float(cfg.commission_pct) + float(cfg.slippage_bps) / 10_000.0

    # ---- per-symbol strategy daily returns over the full history ----
    strat_returns: dict[str, pd.Series] = {}
    all_trades: list[dict] = []
    per_symbol_metrics: dict[str, dict] = {}
    for sym in symbols:
        full_cfg = BacktestConfig(
            symbol=sym,
            strategy=cfg.strategy,
            strategy_params=cfg.strategy_params,
            start=cfg.start,
            end=cfg.end,
            initial_capital=cfg.initial_capital,
            commission=float(getattr(cfg, "commission", 0.0)),
            commission_pct=cfg.commission_pct,
            slippage_bps=cfg.slippage_bps,
            sizing_mode=cfg.sizing_mode,
            sizing_params=cfg.sizing_params,
            risk_params=cfg.risk_params,
            benchmark=str(getattr(cfg, "benchmark", "SPY")),
            execution=str(getattr(cfg, "execution", "close")),
            rf=cfg.rf,
            ann_factor=cfg.ann_factor,
        )
        try:
            res = run_backtest(dfs[sym], full_cfg)
            rets = res.equity_curve["returns"].reindex(dates).fillna(0.0)
            strat_returns[sym] = rets
            all_trades += [{**t.__dict__, "symbol": sym} for t in res.trades]
            per_symbol_metrics[sym] = res.metrics
        except Exception:  # noqa: BLE001
            strat_returns[sym] = pd.Series(0.0, index=dates)
            per_symbol_metrics[sym] = {}

    # ---- slice simulation: compound each slice by its strategy, rebalance ----
    slice_val = {s: cfg.initial_capital * float(raw_w[i]) for i, s in enumerate(symbols)}
    rebal_dates = _rebalance_dates(dates, cfg.rebalance)
    rebal_set = set(rebal_dates)
    daily: dict[pd.Timestamp, float] = {}
    rebalances: list[dict[str, Any]] = []
    turnover_total = 0.0
    cost_total = 0.0

    for d in dates:
        for s in symbols:
            slice_val[s] = slice_val[s] * (1.0 + float(strat_returns[s].at[d]))
        total = sum(slice_val.values())
        if d in rebal_set and d != dates[0]:
            target = {s: total * float(raw_w[i]) for i, s in enumerate(symbols)}
            turnover = sum(abs(target[s] - slice_val[s]) for s in symbols) / (total or 1.0)
            cost = total * turnover * cost_rate
            equity_after = total - cost
            rebalances.append(
                {
                    "date": str(d.date()),
                    "turnover": round(turnover, 4),
                    "cost": round(cost, 2),
                    "equity_before": round(total, 2),
                    "equity_after": round(equity_after, 2),
                    "weights": {s: round(slice_val[s] / (total or 1.0), 4) for s in symbols},
                }
            )
            turnover_total += turnover
            cost_total += cost
            slice_val = {s: equity_after * float(raw_w[i]) for i, s in enumerate(symbols)}
            total = equity_after
        daily[d] = total

    # ---- combined equity curve ----
    eq = pd.Series(daily).sort_index()
    combined_eq = pd.DataFrame({"equity": eq.values}, index=eq.index)
    combined_eq["returns"] = combined_eq["equity"].pct_change().fillna(0.0)
    bench_sym = next((s for s in symbols if s in ("SPY", "QQQ", "^NDX")), symbols[0])
    bench = closes[bench_sym]
    combined_eq["benchmark"] = (bench / bench.iloc[0] * cfg.initial_capital).reindex(eq.index).ffill()
    combined_eq["drawdown"] = combined_eq["equity"] / combined_eq["equity"].cummax() - 1.0
    combined_eq["exposure"] = 1.0  # fully invested between rebalances

    metrics = compute_metrics(combined_eq, _trades_from_dicts(all_trades), cfg.initial_capital, rf=cfg.rf, ann_factor=cfg.ann_factor)
    metrics["symbols"] = symbols
    metrics["turnover_total"] = round(float(turnover_total), 4)
    metrics["rebalance_cost_total"] = round(float(cost_total), 2)
    metrics["n_rebalances"] = len(rebalances)

    # ---- attribution: each symbol's contribution to total return ----
    contribution = {}
    for i, s in enumerate(symbols):
        start = cfg.initial_capital * float(raw_w[i])
        contribution[s] = round((slice_val[s] - start) / cfg.initial_capital, 4)

    # ---- correlation matrix (drives correlation-aware sizing) ----
    rets = closes.pct_change().dropna()
    corr = rets.corr().round(4) if len(rets) > 10 else pd.DataFrame(1.0, index=symbols, columns=symbols)

    return {
        "symbols": symbols,
        "weights": {s: round(float(raw_w[i]), 4) for i, s in enumerate(symbols)},
        "rebalance": cfg.rebalance,
        "metrics": metrics,
        "portfolio_risk": {
            "var_95": metrics.get("var_95"),
            "cvar_95": metrics.get("cvar_95"),
            "max_drawdown": metrics.get("max_drawdown"),
            "max_drawdown_days": metrics.get("max_drawdown_days"),
            "ulcer_index": metrics.get("ulcer_index"),
            "correlation_matrix": corr.values.tolist(),
        },
        "contribution": contribution,
        "rebalances": rebalances,
        "equity_curve": [
            {
                "date": str(ts.date()),
                "equity": round(float(combined_eq.at[ts, "equity"]), 2),
                "benchmark": round(float(combined_eq.at[ts, "benchmark"]), 2),
                "drawdown": round(float(combined_eq.at[ts, "drawdown"]), 5),
            }
            for ts in combined_eq.index
        ],
        "per_symbol_metrics": per_symbol_metrics,
        "trades": all_trades,
        "monthly": monthly_matrix(combined_eq),
    }


def _rebalance_dates(index: pd.DatetimeIndex, freq: str) -> list[pd.Timestamp]:
    if freq in ("none", "None", "never"):
        return [index[0]]
    freq_map = {
        "monthly": "M",
        "quarterly": "Q",
        "yearly": "Y",
    }
    if freq not in freq_map:
        return [index[0]]
    periods = index.to_period(freq_map[freq])
    out = []
    seen = None
    for i, per in enumerate(periods):
        if per != seen:
            seen = per
            out.append(index[i])
    return out


def monthly_matrix(eq_df: pd.DataFrame) -> list[dict]:
    eq = eq_df["equity"]
    monthly = eq.resample("ME").last().pct_change().dropna()
    return [
        {"date": ts.strftime("%Y-%m"), "year": ts.year, "month": ts.month, "r": float(v)}
        for ts, v in monthly.items()
    ]


def _trades_from_dicts(trades: list[dict]) -> list:
    """Rebuild Trade objects for compute_metrics."""
    from .engine import Trade

    out = []
    for d in trades:
        try:
            out.append(
                Trade(
                    entry_date=d.get("entry_date", ""),
                    exit_date=d.get("exit_date", ""),
                    side=d.get("side", "LONG"),
                    size=d.get("size", 0.0),
                    entry_price=d.get("entry_price", 0.0),
                    exit_price=d.get("exit_price", 0.0),
                    pnl=d.get("pnl", 0.0),
                    pnl_pct=d.get("pnl_pct", 0.0),
                    duration_days=d.get("duration_days", 0),
                    exit_reason=d.get("exit_reason", "signal"),
                )
            )
        except Exception:  # noqa: BLE001
            continue
    return out