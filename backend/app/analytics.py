"""Analytics: walk-forward analysis, correlations, rolling stats, monte carlo.

These modules extend the single-run backtest into the analysis a real
trading desk uses: robustness checks, parameter stability, and
diversification across a multi-asset universe.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from .engine.engine import BacktestConfig, compute_metrics, run_backtest


def walk_forward(
    df: pd.DataFrame,
    cfg: BacktestConfig,
    n_windows: int = 4,
    overlap: float = 0.0,
    train_frac: float = 0.5,
) -> dict[str, Any]:
    """Rolling out-of-sample evaluation with the SAME strategy params in every window.

    Each window is split into a **warm-up/train prefix** and a **test slice**:
    the backtest sees the prefix (so a 200-day MA or an ATR stop is warm), and the
    reported metrics are computed only on the test slice. ``train_frac`` used to be
    accepted and ignored, and each window restarted cold — a 60-bar SMA spent 24%
    of a 250-bar window flat, which looked like a weak strategy rather than a
    warm-up artefact.

    This holds parameters fixed; use :func:`walk_forward_refit` when the parameter
    should be selected on each train slice.
    """
    if df is None or len(df) < 20:
        raise ValueError("Not enough data for walk-forward analysis.")
    if n_windows < 1:
        raise ValueError("n_windows must be >= 1.")
    overlap = float(np.clip(overlap, 0.0, 0.99))
    train_frac = float(np.clip(train_frac, 0.0, 0.9))

    total = len(df)
    win_size = max(10, int(total / n_windows))
    step = max(1, int(win_size * (1.0 - overlap)))

    windows = []
    start = 0
    while start + win_size <= total:
        end = start + win_size
        train_bars = int(round(win_size * train_frac))
        # Keep a real test slice even when train_frac is high.
        train_bars = max(0, min(train_bars, win_size - 5))
        warm = df.iloc[start:end].copy()
        sub_cfg = BacktestConfig(
            symbol=cfg.symbol,
            strategy=cfg.strategy,
            strategy_params=cfg.strategy_params,
            start=str(warm.index[0].date()),
            end=str(warm.index[-1].date()),
            initial_capital=cfg.initial_capital,
            commission=cfg.commission,
            commission_pct=cfg.commission_pct,
            slippage_bps=cfg.slippage_bps,
            sizing_mode=cfg.sizing_mode,
            sizing_params=cfg.sizing_params,
            risk_params=cfg.risk_params,
            benchmark=cfg.benchmark,
            execution=cfg.execution,
            rf=cfg.rf,
            ann_factor=cfg.ann_factor,
        )
        res = run_backtest(warm, sub_cfg)

        test_index = warm.index[train_bars:]
        eq = res.equity_curve.loc[test_index].copy()
        if eq.empty or float(eq["equity"].iloc[0]) <= 0:
            start += step
            continue
        # Rebase the equity and benchmark curves at the test start so every
        # reported return is out-of-sample, while the warm-up still shaped the
        # position the slice starts with.
        base_eq = float(eq["equity"].iloc[0])
        eq["equity"] = eq["equity"] / base_eq * cfg.initial_capital
        bench = eq["benchmark"]
        if float(bench.iloc[0]) > 0:
            eq["benchmark"] = bench / float(bench.iloc[0]) * cfg.initial_capital
        eq["returns"] = eq["equity"].pct_change().fillna(0.0)
        eq["drawdown"] = eq["equity"] / eq["equity"].cummax() - 1.0
        test_start_date = str(test_index[0].date())
        trades = [t for t in res.trades if t.entry_date >= test_start_date]
        metrics = compute_metrics(
            eq, trades, cfg.initial_capital, rf=cfg.rf, ann_factor=cfg.ann_factor
        )
        windows.append(
            {
                "start": test_start_date,
                "end": str(test_index[-1].date()),
                "warmup_start": str(warm.index[0].date()),
                "train_bars": int(train_bars),
                "test_bars": int(len(test_index)),
                "metric": metrics,
            }
        )
        start += step

    if not windows:
        raise ValueError("No full windows could be formed for walk-forward.")

    sharpe = [w["metric"]["sharpe"] for w in windows]
    ret = [w["metric"]["total_return"] for w in windows]
    dd = [w["metric"]["max_drawdown"] for w in windows]

    return {
        "n_windows": len(windows),
        "windows": windows,
        "summary": {
            "sharpe_mean": float(np.mean(sharpe)),
            "sharpe_std": float(np.std(sharpe)),
            "sharpe_max": float(np.max(sharpe)),
            "sharpe_min": float(np.min(sharpe)),
            "return_mean": float(np.mean(ret)),
            "return_std": float(np.std(ret)),
            "max_dd_mean": float(np.mean(dd)),
            "positive_windows": int(sum(1 for s in sharpe if s > 0)),
            "positive_share": len(sharpe) and float(sum(1 for s in sharpe if s > 0)) / len(sharpe) or 0.0,
        },
    }


def train_test_protocol(
    df: pd.DataFrame,
    cfg: BacktestConfig,
    param_key: str,
    values: list[float],
    train_frac: float = 0.6,
    primary: str = "sharpe",
) -> dict[str, Any]:
    """Proper out-of-sample protocol.

    Splits the history into a training slice (older) and a test slice (newer).
    The parameter grid is swept on the training slice; the single best config
    (by `primary`) is then re-run unchanged on the held-out test slice, and its
    out-of-sample persistence (train vs test metrics) is reported with an
    overfitting indicator.
    """
    if df is None or len(df) < 40:
        raise ValueError("Not enough data for a train/test protocol (need >= 40 bars).")
    if not values:
        raise ValueError("Provide at least one parameter value.")
    train_frac = float(np.clip(train_frac, 0.3, 0.85))
    split = max(20, int(len(df) * train_frac))

    train_df = df.iloc[:split].copy()
    test_df = df.iloc[split:].copy()
    if len(test_df) < 20:
        raise ValueError("Test slice too small — reduce train fraction or use more data.")
    if len(train_df) < 20:
        raise ValueError("Train slice too small.")

    def make_cfg(slice_df: pd.DataFrame, p: dict) -> BacktestConfig:
        return BacktestConfig(
            symbol=cfg.symbol,
            strategy=cfg.strategy,
            strategy_params=p,
            start=str(slice_df.index[0].date()),
            end=str(slice_df.index[-1].date()),
            initial_capital=cfg.initial_capital,
            commission=cfg.commission,
            commission_pct=cfg.commission_pct,
            slippage_bps=cfg.slippage_bps,
            sizing_mode=cfg.sizing_mode,
            sizing_params=cfg.sizing_params,
            risk_params=cfg.risk_params,
            benchmark=cfg.benchmark,
            execution=cfg.execution,
            rf=cfg.rf,
            ann_factor=cfg.ann_factor,
        )

    # --- training sweep ---
    train_table = []
    for v in values:
        p = dict(cfg.strategy_params)
        p[param_key] = v
        try:
            m = run_backtest(train_df, _cfg_slice(train_df, cfg, p)).metrics
        except Exception as exc:  # noqa: BLE001
            m = {"error": str(exc)}
        train_table.append({param_key: v, **m})
    train_df_res = pd.DataFrame(train_table)
    usable = train_df_res.dropna(subset=[primary])
    if usable.empty:
        raise ValueError(f"None of the {param_key} values produced a usable {primary} on train.")
    usable = usable.sort_values(primary, ascending=False)
    best_row = usable.iloc[0]
    best_value = float(best_row[param_key])
    train_ranking = usable.to_dict(orient="records")

    # Hold-out evaluation with the best train config, unchanged.
    best_params = dict(cfg.strategy_params)
    best_params[param_key] = best_value
    test_result = run_backtest(test_df, _cfg_slice(test_df, cfg, best_params))
    test_metrics = test_result.metrics
    train_best = {k: _f(v) for k, v in best_row.to_dict().items()}

    tr = _f(train_best.get(primary))
    te = _f(test_metrics.get(primary))
    # A ratio is only evidence when the train window made money. Two negative
    # Sharpes give a positive ratio, which used to certify a strategy that lost
    # money in both windows as "Strong out-of-sample confirmation".
    if tr is None or te is None:
        oos_ratio = None
        stable = False
        verdict = "No comparable primary metric"
    elif tr <= 0:
        oos_ratio = None
        stable = False
        verdict = "Train window was not profitable — no out-of-sample confirmation"
    else:
        oos_ratio = te / tr
        stable = bool(oos_ratio >= 0.5)
        if oos_ratio >= 0.75:
            verdict = "Strong out-of-sample confirmation"
        elif oos_ratio >= 0.5:
            verdict = "Acceptable out-of-sample"
        else:
            verdict = "Weak — risk of overfit"

    return {
        "param_key": param_key,
        "train_frac": train_frac,
        "train_start": str(train_df.index[0].date()),
        "train_end": str(train_df.index[-1].date()),
        "test_start": str(test_df.index[0].date()),
        "test_end": str(test_df.index[-1].date()),
        "best_value": _f(best_value),
        "train_best": train_best,
        "train_ranking": _json_clean_list(train_ranking),
        "test_metrics": _json_clean(test_metrics),
        "oos_ratio": _f(oos_ratio),
        "stable": stable,
        "verdict": verdict,
    }


def scenario_replay(
    df: pd.DataFrame,
    cfg: BacktestConfig,
    scenarios: list[dict] | None = None,
    n_curve_points: int = 300,
) -> dict[str, Any]:
    """Scenario replay (feature #14).

    Re-runs the strategy on (a) named historical windows and (b) hypothetical
    shocks applied to recent data, then diffs each against the baseline.

    Scenario spec:
      {"id", "name", "type": "window"|"shock",
       "start": "YYYY-MM-DD", "end": "YYYY-MM-DD",   # window
       "shock_pct": -0.25, "shock_days": 60}          # shock (applied to the
                                                      # last `shock_days` bars
                                                      # of the slice)
    """
    if df is None or len(df) < 30:
        raise ValueError("Not enough data for scenario replay.")
    idx = pd.DatetimeIndex(df.index)
    full_start, full_end = idx[0], idx[-1]

    baseline_cfg = _cfg_slice(df, cfg, dict(cfg.strategy_params))
    baseline = run_backtest(df, baseline_cfg)
    baseline_metrics = baseline.metrics

    if scenarios is None:
        scenarios = [
            {"id": "covid", "name": "COVID crash (2020)", "type": "window", "start": "2020-02-01", "end": "2021-06-30"},
            {"id": "bear22", "name": "2022 bear market", "type": "window", "start": "2022-01-01", "end": "2022-12-31"},
            {"id": "bull", "name": "Recent bull run", "type": "window", "start": "2023-01-01", "end": str(full_end.date())},
            {"id": "crash25", "name": "Hypothetical -25% crash", "type": "shock", "shock_pct": -0.25, "shock_days": 45},
            {"id": "meltup", "name": "Hypothetical +40% melt-up", "type": "shock", "shock_pct": 0.40, "shock_days": 90},
            {"id": "whipsaw", "name": "Hypothetical ±20% whipsaw", "type": "shock", "shock_pct": 0.20, "shock_days": 60, "whipsaw": True},
        ]

    results = []
    for s in scenarios:
        try:
            if s.get("type") == "shock":
                start_dt = idx[-int(s.get("shock_days", 60)) * 2]
                sub = df.loc[start_dt:].copy()
                sub = _apply_shock(sub, s)
            else:
                s0 = pd.Timestamp(s.get("start") or full_start)
                s1 = pd.Timestamp(s.get("end") or full_end)
                sub = df.loc[s0:s1].copy()
            if sub is None or len(sub) < 10:
                continue
            sub_cfg = _cfg_slice(sub, cfg, dict(cfg.strategy_params))
            res = run_backtest(sub, sub_cfg)
            m = res.metrics
            eq = res.equity_curve
            n = max(1, len(eq) // n_curve_points)
            results.append(
                {
                    "id": s["id"],
                    "name": s["name"],
                    "type": s.get("type", "window"),
                    "start": str(sub.index[0].date()),
                    "end": str(sub.index[-1].date()),
                    "bars": len(sub),
                    "metrics": m,
                    "equity": [
                        {
                            "date": ts.strftime("%Y-%m-%d"),
                            "equity": round(float(eq.at[ts, "equity"]), 2),
                            "benchmark": round(float(eq.at[ts, "benchmark"]), 2),
                        }
                        for ts in eq.index[::n]
                    ],
                    "diff": {
                        "total_return": _f(m.get("total_return") and m.get("total_return") - (baseline_metrics.get("total_return") or 0)),
                        "sharpe": _f(m.get("sharpe") and m.get("sharpe") - (baseline_metrics.get("sharpe") or 0)),
                        "max_drawdown": _f(m.get("max_drawdown") and m.get("max_drawdown") - (baseline_metrics.get("max_drawdown") or 0)),
                        "trades": (m.get("num_trades") or 0) - (baseline_metrics.get("num_trades") or 0),
                    },
                }
            )
        except Exception:  # noqa: BLE001
            continue

    if not results:
        raise ValueError("No scenario could be replayed.")

    return {
        "symbol": cfg.symbol,
        "strategy": cfg.strategy,
        "baseline": {
            "start": str(full_start.date()),
            "end": str(full_end.date()),
            "metrics": baseline_metrics,
        },
        "scenarios": results,
    }


def _apply_shock(df: pd.DataFrame, s: dict) -> pd.DataFrame:
    """Apply a price shock to the tail of a frame (hypothetical replay).

    ``shock_pct`` is the total move over ``shock_days`` trading bars
    (linear ramp), then the path stays at the shocked level. With
    ``whipsaw`` the path is a V (down then back up), ending at baseline.
    """
    out = df.copy()
    n = min(int(s.get("shock_days", 60)), len(out))
    pct = float(s.get("shock_pct", -0.2))
    if n <= 0:
        return out
    ramp = np.linspace(0.0, 1.0, n)
    if s.get("whipsaw"):
        # V shape: down to ``pct`` at the midpoint, back to baseline by the end.
        # The previous expression reached -2*pct on the first half and then jumped
        # back to zero, injecting a single-bar move of ~64% for a 20% shock.
        path = np.where(
            ramp <= 0.5,
            pct * (ramp / 0.5),
            pct * (1.0 - (ramp - 0.5) / 0.5),
        )
        factor = 1.0 + path
    else:
        factor = 1.0 + pct * ramp
    idx = out.index[-n:]
    for col in ("Open", "High", "Low", "Close"):
        out.loc[idx, col] = out.loc[idx, col] * factor
    return out


def curve_fit_diagnostics(
    df: pd.DataFrame,
    cfg: BacktestConfig,
    param_key: str,
    values: list[float],
    primary: str = "sharpe",
) -> dict[str, Any]:
    """Curve-fit diagnostics (feature #13).

    Sweeps one parameter over the full sample and measures how *peaked* the
    metric surface is. Flat surfaces are robust; a single spike screams
    curve-fitting. Also runs the train/test OOS protocol for the same sweep
    and reports trade "leverage" stats (trades/yr, avg holding days) so the
    agent/UI can judge whether performance is driven by data-mining.
    """
    if df is None or len(df) < 40:
        raise ValueError("Not enough data for curve-fit diagnostics.")
    if not values:
        raise ValueError("Provide at least one parameter value.")

    surface = []
    for v in values:
        p = dict(cfg.strategy_params)
        p[param_key] = v
        try:
            res = run_backtest(df, _cfg_slice(df, cfg, p))
            m = res.metrics
            surface.append(
                {
                    param_key: _f(v),
                    "sharpe": _f(m.get("sharpe")),
                    "sortino": _f(m.get("sortino")),
                    "total_return": _f(m.get("total_return")),
                    "cagr": _f(m.get("cagr")),
                    "max_drawdown": _f(m.get("max_drawdown")),
                    "win_rate": _f(m.get("win_rate")),
                    "num_trades": _f(m.get("num_trades")),
                    "trades": len(res.trades),
                }
            )
        except Exception:  # noqa: BLE001
            surface.append({param_key: _f(v), "sharpe": None})

    usable = [r for r in surface if r.get("sharpe") is not None]
    if not usable:
        raise ValueError("No parameter value produced a usable metric.")

    sharps = np.array([r["sharpe"] for r in usable])
    peak = float(sharps.max())
    med = float(np.median(sharps))
    std = float(sharps.std())
    cv = float(std / abs(med)) if abs(med) > 1e-9 else None
    pbsi_z = float((peak - med) / std) if std > 1e-12 else None
    best_idx = int(sharps.argmax())
    best_value = _f(usable[best_idx][param_key])
    pos_frac = float(np.mean(sharps > 0))

    # spike detection: best must beat the second-best by a clear margin
    others = sharps.copy()
    others[best_idx] = np.nan
    second = float(np.nanmax(others)) if np.isfinite(others).any() else None
    spike_ratio = (peak / second) if second is not None and second > 0 else None
    spiked = bool(spike_ratio is not None and spike_ratio >= 1.5)

    # OOS protocol for the same sweep -> overfit verdict
    try:
        oos = train_test_protocol(df, cfg, param_key, values, primary=primary)
        oos_block = {
            "oos_ratio": oos.get("oos_ratio"),
            "stable": oos.get("stable"),
            "verdict": oos.get("verdict"),
            "train_sharpe": _f(oos.get("train_best", {}).get("sharpe")),
            "test_sharpe": _f(oos.get("test_metrics", {}).get("sharpe")),
        }
    except Exception:  # noqa: BLE001
        oos_block = {"oos_ratio": None, "stable": None, "verdict": None}

    # leverage stats from the best config's full-sample run
    p_best = dict(cfg.strategy_params)
    p_best[param_key] = best_value
    try:
        res_best = run_backtest(df, _cfg_slice(df, cfg, p_best))
        trades = res_best.trades
        n_trades = len(trades)
        span_days = (df.index[-1] - df.index[0]).days or 1
        years = max(span_days / 365.25, 0.25)
        hold_days = [t.duration_days for t in trades] or [0]
        leverage = {
            "total_trades": n_trades,
            "trades_per_year": round(n_trades / years, 1),
            "avg_holding_days": round(float(np.mean(hold_days)), 1),
            "max_holding_days": int(max(hold_days)),
            "exposure_bars": int(float(res_best.equity_curve["exposure"].clip(0, 1).mean() * len(df))),
        }
    except Exception:  # noqa: BLE001
        leverage = {}

    verdict = (
        "Flat, robust surface"
        if (cv is not None and cv < 0.3 and not spiked)
        else ("Peaked — likely curve-fitted"
              if spiked else "Moderately peaked")
    )

    return {
        "symbol": cfg.symbol,
        "strategy": cfg.strategy,
        "param_key": param_key,
        "trials": len(usable),
        "surface": usable,
        "peak_sharpe": round(peak, 4),
        "median_sharpe": round(med, 4),
        "sharpe_std": round(std, 4),
        "sharpe_cv": round(cv, 4) if cv is not None else None,
        "pbsi_z": round(pbsi_z, 3) if pbsi_z is not None else None,
        "pos_frac": round(pos_frac, 4),
        "spike_ratio": round(spike_ratio, 3) if spike_ratio is not None else None,
        "spiked": spiked,
        "best_value": best_value,
        "leverage": leverage,
        "oos": oos_block,
        "verdict": verdict,
    }


def _json_clean_list(rows: list[dict]) -> list[dict]:
    return [_json_clean(r) for r in rows]


def _cfg_slice(slice_df: pd.DataFrame, cfg: BacktestConfig, p: dict) -> BacktestConfig:
    """Build a backtest config pinned to a sub-slice's own date range."""
    return BacktestConfig(
        symbol=cfg.symbol,
        strategy=cfg.strategy,
        strategy_params=p,
        start=str(slice_df.index[0].date()),
        end=str(slice_df.index[-1].date()),
        initial_capital=cfg.initial_capital,
        commission=cfg.commission,
        commission_pct=cfg.commission_pct,
        slippage_bps=cfg.slippage_bps,
        sizing_mode=cfg.sizing_mode,
        sizing_params=cfg.sizing_params,
        risk_params=cfg.risk_params,
        benchmark=cfg.benchmark,
        execution=cfg.execution,
        rf=cfg.rf,
        ann_factor=cfg.ann_factor,
    )


def _json_clean(d: dict) -> dict:
    """Recursively convert NaN/Pandas types to JSON-safe values."""
    out = {}
    for k, v in d.items():
        try:
            if isinstance(v, dict):
                out[k] = _json_clean(v)
            elif isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
                out[k] = None
            else:
                out[k] = v
        except Exception:  # noqa: BLE001
            out[k] = None
    return out


def parameter_sweep(
    df: pd.DataFrame,
    cfg: BacktestConfig,
    param_key: str,
    values: list[float],
    primary: str = "sharpe",
) -> dict[str, Any]:
    """Run the strategy across a range for one parameter and return a table
    of results for parameter-optimization / stability analysis."""
    if not values:
        raise ValueError("Provide at least one parameter value.")
    # validate the param actually exists on this strategy (avoids silently
    # sweeping a no-op key and reporting a bogus 'best')
    try:
        from .engine.strategies import get_strategy as _gs

        schema = _gs(cfg.strategy).params_schema or []
        if param_key not in {s["key"] for s in schema}:
            raise ValueError(
                f"'{param_key}' is not a parameter of strategy '{cfg.strategy}'."
            )
    except ValueError:
        raise
    except Exception:  # noqa: BLE001
        pass  # unknown strategy handled downstream

    out = []
    for v in values:
        p = dict(cfg.strategy_params)
        p[param_key] = v
        test = BacktestConfig(
            symbol=cfg.symbol,
            strategy=cfg.strategy,
            strategy_params=p,
            start=cfg.start,
            end=cfg.end,
            initial_capital=cfg.initial_capital,
            commission=cfg.commission,
            commission_pct=cfg.commission_pct,
            slippage_bps=cfg.slippage_bps,
            sizing_mode=cfg.sizing_mode,
            sizing_params=cfg.sizing_params,
            risk_params=cfg.risk_params,
            benchmark=cfg.benchmark,
            execution=cfg.execution,
            rf=cfg.rf,
            ann_factor=cfg.ann_factor,
        )
        try:
            metrics = run_backtest(df, test).metrics
        except Exception as exc:  # noqa: BLE001
            # a single invalid value (e.g. negative window) shouldn't kill the
            # whole sweep — skip it and record an error row
            out.append({param_key: v, "error": str(exc)})
            continue
        out.append({param_key: _f(v), **_json_clean(metrics)})
    df_res = pd.DataFrame(out)
    table = [_json_clean(r) for r in df_res.to_dict(orient="records")]
    # `best` is the row with the highest primary metric. Every row can be an error row
    # (one invalid value such as a negative window, repeated), in which case the primary
    # column does not exist at all — `sort_values` raised KeyError, which the route does
    # not catch, so the client got a 500 for a perfectly explicable sweep. A NaN primary
    # (a metric the backtest could not compute) must not win either, and must never leak
    # into the response as NaN: `_f` maps both to None.
    best = None
    if len(df_res) and primary in df_res.columns:
        ranked = df_res[df_res[primary].notna()]
        if len(ranked):
            ranked = ranked.sort_values(primary, ascending=False)
            best = _f(ranked.iloc[0].get(param_key))
    return {
        "param": param_key,
        "values": values,
        "result_column": primary,
        "table": table,
        "best": best,
    }


def compute_correlations(returns_dict: dict[str, pd.Series]) -> dict[str, Any]:
    """Build a correlation matrix across multiple assets' return series."""
    if not returns_dict:
        return {"symbols": [], "matrix": [], "returns": {}}
    frame = pd.DataFrame(returns_dict).dropna()
    corr = frame.corr() if len(frame) > 1 else pd.DataFrame([[1.0]])
    return {
        "symbols": list(frame.columns),
        "matrix": corr.round(4).values.tolist(),
        "labels": list(frame.columns),
        "returns": {k: s.to_dict() for k, s in frame.items()},
    }


def rolling_correlations(
    returns_dict: dict[str, pd.Series], window: int = 63, step: int = 5
) -> dict[str, Any]:
    """Time series of pair correlations on a rolling window (feature #28).

    Returns the correlation between the first two symbols over time plus the
    full pairwise history so the UI can chart stability without recomputing.
    Uses 1-month (21d) averaged windows for stability; step controls how often
    samples are taken.
    """
    if len(returns_dict) < 2:
        return {"symbols": list(returns_dict), "pairs": [], "series": [], "error": None}
    frame = pd.DataFrame(returns_dict).dropna()
    if len(frame) < window:
        window = max(2, len(frame) // 2)
    roll = frame.rolling(window).corr().dropna()
    pairs = []
    symbols = list(frame.columns)
    idx = roll.index
    for i, a in enumerate(symbols):
        rows_a = roll.loc[idx.get_level_values(idx.nlevels - 1) == a]
        for b in symbols[i + 1:]:
            if b not in rows_a.columns:
                continue
            xs = rows_a[b].dropna()
            if xs.empty:
                continue
            xs = xs[::step]
            pairs.append(
                {
                    "a": a,
                    "b": b,
                    "dates": [
                        (d[0] if isinstance(d, tuple) else d).strftime("%Y-%m-%d")
                        for d in xs.index
                    ],
                    "values": [None if v != v else round(float(v), 4) for v in xs.values],
                }
            )
    return {"symbols": symbols, "pairs": pairs, "window": window, "error": None}


def monte_carlo(returns: pd.Series, n_sims: int = 500, horizon_days: int = 252,
                initial_capital: float = 100_000.0) -> dict[str, Any]:
    """Bootstrap Monte Carlo over historical returns to estimate the
    distribution of terminal equity / drawdown risk."""
    if returns is None or len(returns) < 5:
        return {"paths": [], "percentiles": {}, "error": "Insufficient returns."}
    if n_sims < 1:
        return {"paths": [], "percentiles": {}, "error": "n_sims must be >= 1."}
    if horizon_days < 1:
        return {"paths": [], "percentiles": {}, "error": "horizon_days must be >= 1."}
    if initial_capital <= 0:
        return {"paths": [], "percentiles": {}, "error": "initial_capital must be > 0."}
    r = returns.dropna().to_numpy()
    if len(r) == 0 or r.std() == 0:
        return {"paths": [], "percentiles": {}}

    paths = np.zeros((horizon_days + 1, n_sims))
    paths[0] = initial_capital
    drawdowns = np.zeros(n_sims)
    rng = np.random.default_rng(42)
    for s in range(n_sims):
        sample = rng.choice(r, size=horizon_days, replace=True)
        eq = initial_capital * np.cumprod(1 + sample)
        eq = np.r_[initial_capital, eq]
        paths[:, s] = eq
        peak = np.maximum.accumulate(eq)
        # Worst drawdown ALONG the path, not the drawdown at the last bar. The
        # terminal-only version reported 0.0 for any path that fell and recovered,
        # which is most of them.
        dd = (eq - peak) / np.where(peak > 0, peak, np.nan)
        drawdowns[s] = float(np.nanmin(dd)) if np.isfinite(dd).any() else 0.0

    finals = paths[-1]
    pcts = [int(p) for p in (5, 25, 50, 75, 95)]
    terminal = {str(p): float(np.percentile(finals, p)) for p in pcts}
    return {
        "initial_capital": initial_capital,
        "n_sims": n_sims,
        "horizon_days": horizon_days,
        "terminal_percentiles": terminal,
        "mean_final": float(np.mean(finals)),
        "median_final": float(np.median(finals)),
        "std_final": float(np.std(finals)),
        "prob_profit": float(np.mean(finals > initial_capital)),
        "prob_loss_gt_20pct": float(np.mean(finals < initial_capital * 0.8)),
        "drawdown_percentiles": {
            str(p): float(np.percentile(drawdowns, p)) for p in pcts
        },
    }


def pdf_return(returns: pd.Series, bins: int = 50, **_) -> dict[str, Any]:
    returns = returns.dropna()
    hist, edges = np.histogram(returns, bins=bins)
    midpoints = ((edges[:-1] + edges[1:]) / 2.0).astype(float).tolist()
    return {
        "bins": midpoints,
        "counts": hist.astype(int).tolist(),
    }


def _is_empty(s):
    return s is None or len(s) == 0 or s.std() == 0


def _f(v):
    try:
        return float(v) if v == v else None
    except (TypeError, ValueError):
        return None


def _resample_ohlcv(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    """Aggregate a daily OHLCV frame to a coarser calendar rule (feature #12)."""
    out = df.resample(rule).agg(
        {
            "Open": "first",
            "High": "max",
            "Low": "min",
            "Close": "last",
            "Volume": "sum",
        }
    )
    return out.dropna(subset=["Close"])


def multi_timeframe_ensemble(
    df: pd.DataFrame,
    cfg: BacktestConfig,
    freqs: list[str] | None = None,
    start: str = "",
    end: str = "",
) -> dict[str, Any]:
    """Run the same strategy on several bar frequencies and ensemble the
    vote (feature #12).

    Every frequency gets its own backtest + metrics + trade log. The
    ensemble then aggregates the per-frame signal series (Long/Short/flat,
    forward-filled onto the daily calendar) and combines them with a
    majority vote, producing a joint equity curve and combined metrics.
    """
    if df is None or len(df) < 20:
        raise ValueError("Not enough data for multi-timeframe ensemble.")
    freqs = freqs or ["1D", "5D", "1W", "ME"]

    frames = []
    daily_index = df.index
    daily_close = df["Close"]

    for rule in freqs:
        try:
            sub = _resample_ohlcv(df, rule)
        except Exception:  # noqa: BLE001
            continue
        if len(sub) < 5:
            continue
        # Each frequency needs its own annualization: scoring a weekly bar series
        # with 252 overstates its Sharpe by sqrt(252/52).
        bars_per_year = {
            "1D": float(cfg.ann_factor or 252.0),
            "5D": float(cfg.ann_factor or 252.0) / 5.0,
            "1W": 52.0,
            "ME": 12.0,
            "M": 12.0,
        }.get(rule.upper(), float(cfg.ann_factor or 252.0))
        sub_cfg = BacktestConfig(
            symbol=cfg.symbol,
            strategy=cfg.strategy,
            strategy_params=dict(cfg.strategy_params),
            start=cfg.start,
            end=cfg.end,
            initial_capital=cfg.initial_capital,
            commission=cfg.commission,
            commission_pct=cfg.commission_pct,
            slippage_bps=cfg.slippage_bps,
            sizing_mode=cfg.sizing_mode,
            sizing_params=dict(cfg.sizing_params),
            risk_params=dict(cfg.risk_params),
            benchmark=cfg.benchmark,
            execution=cfg.execution,
            rf=cfg.rf,
            ann_factor=bars_per_year,
        )
        res = run_backtest(sub, sub_cfg)
        sig = res.signals
        if sig is None or len(sig) == 0:
            sig = pd.Series(0.0, index=sub.index)
        sig = sig.reindex(sub.index).fillna(0.0)
        equity = res.equity_curve
        frames.append(
            {
                "freq": rule,
                "bars": len(sub),
                "trades": len(res.trades),
                "metrics": res.metrics,
                "dates": [d.strftime("%Y-%m-%d") for d in sub.index],
                "signals": [None if v != v else float(v) for v in sig.values],
                "equity": [
                    {"date": ts.strftime("%Y-%m-%d"), "equity": round(float(equity.at[ts, "equity"]), 2)}
                    for ts in equity.index
                ],
            }
        )

    if not frames:
        raise ValueError("No valid frames could be computed from the data.")

    vote = _ensemble_votes(frames, daily_index)

    # build the daily ensemble equity curve from the voted position
    pos = pd.Series(vote["signals"], index=daily_index)
    strat_ret = (pos.shift(1) * daily_close.pct_change().fillna(0.0)).fillna(0.0)
    equity = cfg.initial_capital * (1.0 + strat_ret).cumprod()
    eq_df = pd.DataFrame(
        {
            "equity": equity,
            "benchmark": daily_close / daily_close.iloc[0] * cfg.initial_capital,
        },
        index=daily_index,
    )
    eq_df["returns"] = eq_df["equity"].pct_change().fillna(0.0)
    eq_df["drawdown"] = eq_df["equity"] / eq_df["equity"].cummax() - 1.0
    eq_df["exposure"] = pos.shift(1).fillna(0.0).abs()
    metrics = compute_metrics(eq_df, [], cfg.initial_capital)

    return {
        "symbol": cfg.symbol,
        "strategy": cfg.strategy,
        "freqs": [f["freq"] for f in frames],
        "frames": frames,
        "vote": vote,
        "metrics": metrics,
        "equity_curve": [
            {
                "date": str(ts.date()),
                "equity": round(float(eq_df.at[ts, "equity"]), 2),
                "benchmark": round(float(eq_df.at[ts, "benchmark"]), 2),
            }
            for ts in eq_df.index
        ],
    }


def _ensemble_votes(
    frames: list[dict], daily_index: pd.DatetimeIndex
) -> dict[str, Any]:
    """Combine per-frequency signals into a daily majority vote.

    Each frame holds `dates` (bar end dates) and `signals` (position of the
    strategy when that bar closed). Signals are forward-filled onto the
    daily calendar of the underlying series; on each calendar day the vote
    counts long vs short across frames and the majority side wins.
    """
    daily = pd.DatetimeIndex(daily_index)
    series_per_frame: list[pd.Series] = []
    for f in frames:
        if not f.get("dates") or f.get("signals") is None:
            continue
        idx = pd.to_datetime(pd.Index(f["dates"]))
        s = pd.Series(f["signals"], index=idx)
        # align to daily calendar: keep last known value until it changes
        s = s.reindex(daily).ffill().fillna(0.0)
        series_per_frame.append(s)

    n = len(series_per_frame)
    if n == 0:
        return {
            "daily": [d.strftime("%Y-%m-%d") for d in daily],
            "signals": [0.0] * len(daily),
            "agreement": [0] * len(daily),
            "frames_active": [0] * len(daily),
            "mean_position": [0.0] * len(daily),
        }

    matrix = pd.concat(series_per_frame, axis=1)
    longs = (matrix > 0).sum(axis=1)
    shorts = (matrix < 0).sum(axis=1)
    signal = np.where(
        longs > shorts,
        1.0,
        np.where(shorts > longs, -1.0, 0.0),
    )
    agreement = np.maximum(longs, shorts).to_numpy()
    active = matrix.ne(0).sum(axis=1).to_numpy()
    means = matrix.apply(
        lambda row: float(row[row != 0].mean()),
        axis=1,
    )
    return {
        "daily": [d.strftime("%Y-%m-%d") for d in daily],
        "signals": [float(v) for v in signal],
        "agreement": [int(v) for v in agreement],
        "frames_active": [int(v) for v in active],
        "mean_position": [round(float(v), 3) if v == v else None for v in means],
    }
def retirement_solver(
    returns: pd.Series,
    goal_amount: float,
    years: float,
    initial_capital: float = 0.0,
    monthly_contribution: float = 0.0,
    n_sims: int = 1000,
    target_annual_return: float | None = None,
) -> dict[str, Any]:
    """Retirement goal solver (feature #15).

    Answers from the user's historical return series:
      1. required annual return to reach ``goal_amount`` in ``years`` given
         the current portfolio and monthly contributions (closed-form solve);
      2. required monthly contribution given an assumed annual return;
      3. probability of reaching the goal under bootstrap Monte Carlo
         (sampling the real monthly returns) with DCA contributions.
    """
    if returns is None or len(returns) < 3:
        return {"error": "Insufficient returns."}
    monthly = (1.0 + returns.dropna()).resample("ME").prod() - 1.0
    r = monthly.dropna().to_numpy()
    if len(r) < 3 or abs(float(np.std(r))) < 1e-12:
        return {"error": "Insufficient monthly returns."}

    n_months = int(round(years * 12))
    if n_months < 1:
        return {"error": "years must be >= 1/12."}
    growth = float(np.exp(np.mean(np.log1p(r)) * 12.0) - 1.0)  # historical drift

    def future_value(g: float, contrib: float) -> float:
        """Value after ``n_months`` at ANNUAL rate ``g`` compounded monthly."""
        if abs(g) < 1e-9:
            return initial_capital + contrib * n_months
        gm = (1.0 + g) ** (1.0 / 12.0) - 1.0
        ann = (1.0 + gm) ** n_months
        return initial_capital * ann + contrib * (ann - 1.0) / gm

    # 1) required annual return given contributions
    required_return = None
    lo, hi = -0.5, 0.5
    f_lo = future_value(lo, float(monthly_contribution)) - goal_amount
    f_hi = future_value(hi, float(monthly_contribution)) - goal_amount
    if f_lo * f_hi <= 0:
        for _ in range(80):
            mid = 0.5 * (lo + hi)
            f = future_value(mid, float(monthly_contribution)) - goal_amount
            if f * f_lo <= 0:
                hi = mid
            else:
                lo = mid
                f_lo = f
        required_return = 0.5 * (lo + hi)

    # 2) required monthly contribution given a return
    assume = float(target_annual_return) if target_annual_return is not None else (
        required_return if required_return is not None else growth
    )
    if abs(assume) < 1e-9:
        # Zero assumed growth: the required contribution is just the shortfall spread
        # evenly over the horizon. This branch used to assign `required_monthly` — a
        # typo — while the return below reads `required_month`, so asking for the plan
        # with a ~0 assumed return raised UnboundLocalError instead of answering.
        required_month = max((goal_amount - initial_capital) / n_months, 0.0)
    else:
        gm = (1.0 + assume) ** (1.0 / 12.0) - 1.0
        ann = (1.0 + gm) ** n_months
        required_month = max((goal_amount - initial_capital * ann) * gm / (ann - 1.0), 0.0)

    # 3) bootstrap MC with monthly DCA
    rng = np.random.default_rng(2025)
    finals = np.zeros(n_sims)
    paths = np.zeros((min(n_sims, 250), n_months + 1))
    for s in range(n_sims):
        draws = rng.choice(r, size=n_months, replace=True)
        bal = float(initial_capital)
        trail = [bal]
        for mr in draws:
            bal = bal * (1.0 + float(mr)) + float(monthly_contribution)
            trail.append(bal)
        finals[s] = bal
        if s < len(paths):
            paths[s] = np.asarray(trail)

    pcts = [5, 25, 50, 75, 95]
    percentiles = {str(p): round(float(np.percentile(finals, p)), 2) for p in pcts}
    return {
        "goal_amount": goal_amount,
        "years": years,
        "monthly_contribution": monthly_contribution,
        "historical_annual_growth": round(growth, 4),
        "required_annual_return": round(required_return, 4) if required_return is not None else None,
        "required_return_achievable": required_return is not None and required_return <= 0.35,
        "required_monthly_contribution": round(required_month, 2),
        "prob_goal": round(float(np.mean(finals >= goal_amount)), 4),
        "percentiles": percentiles,
        "paths": [
            [round(float(v), 2) for v in row]
            for row in paths[:: max(1, len(paths) // 20)]
        ],
        "dates": list(range(n_months + 1)),
        "n_sims": n_sims,
    }


def signal_diagnostics(
    df: pd.DataFrame,
    cfg: BacktestConfig,
    horizons: list[int] | None = None,
) -> dict[str, Any]:
    """Signal quality analysis (feature #15): information coefficient of the
    strategy's signal vs forward returns, per-horizon hit rate and decay,
    long-vs-short leg quality, plus rolling Sharpe windows (alpha decay, #13)."""
    if df is None or len(df) < 40:
        raise ValueError("Not enough data for signal diagnostics.")
    horizons = horizons or [1, 5, 10, 20]
    res = run_backtest(df, cfg)
    sig = res.signals.reindex(df.index).fillna(0.0)
    close = df["Close"]
    rets = close.pct_change().fillna(0.0)

    # signal must be known before the bar it acts on (no look-ahead)
    sig_lag = sig.shift(1).fillna(0.0)

    ic_by_h = {}
    hit_by_h = {}
    for h in horizons:
        fwd = close.shift(-h) / close - 1.0
        valid = sig_lag.abs() > 0
        x = sig_lag[valid]
        y = fwd[valid]
        if len(x) > 5 and x.std() > 0 and y.std() > 0:
            ic = float(x.corr(y))  # Pearson IC (signal ~ next-h-bar return)
            ic_by_h[h] = round(ic, 4)
            hit_by_h[h] = round(float(((np.sign(x) * y) > 0).mean()), 4) if len(x) else None
        else:
            ic_by_h[h] = None
            hit_by_h[h] = None

    # long vs short leg quality (hit rate + avg return when signal long/short)
    legs = {}
    for side, mask, side_sign in (("long", sig_lag > 0, 1.0), ("short", sig_lag < 0, -1.0)):
        fwd1 = close.shift(-1) / close - 1.0
        r = fwd1[mask].dropna()
        edge = r * side_sign
        legs[side] = {
            "n": int(len(r)),
            "avg_1d_ret": round(float(r.mean()), 5) if len(r) else None,
            "avg_edge_ret": round(float(edge.mean()), 5) if len(edge) else None,
            # A profitable short has a NEGATIVE forward return, so the hit rate
            # must be measured on the side-adjusted return.
            "hit_rate": round(float((edge > 0).mean()), 4) if len(edge) else None,
        }

    # alpha decay: rolling Sharpe over 6/12/24 month windows vs lifetime
    strat_ret = sig_lag * rets
    strat_ret = strat_ret.replace(0.0, np.nan).dropna() if (strat_ret == 0).all() else strat_ret
    windows = {"6m": 126, "12m": 252, "24m": 504}
    rolling = {}
    lifetime = float(strat_ret.mean() / strat_ret.std() * np.sqrt(cfg.ann_factor)) if strat_ret.std() > 0 else None
    for label, n in windows.items():
        rs = strat_ret.rolling(n).apply(lambda r: r.mean() / r.std() * np.sqrt(cfg.ann_factor) if r.std() > 0 else 0.0, raw=True).dropna()
        rolling[label] = {
            "recent": round(float(rs.iloc[-1]), 3) if len(rs) else None,
            "mean": round(float(rs.mean()), 3) if len(rs) else None,
        }
    recent_12m = rolling.get("12m", {}).get("recent")
    decayed = bool(lifetime is not None and recent_12m is not None and (lifetime - recent_12m) > 0.3)
    return {
        "symbol": cfg.symbol,
        "strategy": cfg.strategy,
        "horizons": horizons,
        "ic": ic_by_h,
        "hit_rate": hit_by_h,
        "legs": legs,
        "rolling_sharpe": rolling,
        "lifetime_sharpe": round(lifetime, 3) if lifetime is not None else None,
        "decayed_flag": decayed,
        "verdict": (
            "Signal decaying — recent 12m Sharpe well below lifetime"
            if decayed else "Signal stable (no decay detected)"
        ),
    }


def kelly_sizing(trades: list, mc_sims: int = 2000, risk_pcts: list[float] | None = None) -> dict[str, Any]:
    """Kelly position sizer + risk of ruin (feature #23). From a trade list:
    win rate, avg win/loss, full/fractional Kelly f*, and a Monte Carlo resample
    of the trade sequence to estimate ruin probability at risk-per-trade 0.5-5%."""
    if not trades:
        return {"error": "No trades to size from."}
    risk_pcts = risk_pcts or [0.5, 1.0, 2.0, 3.0, 5.0]
    pnls = np.array([t.pnl for t in trades], dtype=float)
    wins = pnls[pnls > 0]
    losses = pnls[pnls < 0]
    win_rate = len(wins) / len(pnls) if len(pnls) else 0.0
    avg_win = float(wins.mean()) if len(wins) else 0.0
    avg_loss = float(abs(losses.mean())) if len(losses) else 0.0
    b = avg_win / avg_loss if avg_loss > 0 else None

    # Kelly f* (long-run growth-optimal fraction of capital per trade)
    p = win_rate
    if b and p < 1.0:
        f_full = p - (1 - p) / b
        f_half = f_full / 2
        f_quarter = f_full / 4
    else:
        f_full = f_half = f_quarter = None
    f_fracs = {"full": f_full, "half": f_half, "quarter": f_quarter}

    # Monte Carlo resample of the trade sequence (with replacement), fraction of
    # capital risked per trade -> ruin probability (equity falls below 50% of start)
    rng = np.random.default_rng(11)
    start = 1.0
    ruin_by_risk = {}
    for rp in risk_pcts:
        frac = rp / 100.0
        ruined = 0
        for _ in range(mc_sims):
            eq = start
            for pnl in rng.choice(pnls, size=len(pnls), replace=True):
                # risk a fraction of equity per trade; pnl_ratio = pnl / abs(avg_loss)
                risk_unit = frac * eq
                eq += risk_unit * (pnl / avg_loss) if avg_loss > 0 else 0.0
                if eq <= 0.5:
                    ruined += 1
                    break
        ruin_by_risk[str(rp)] = round(ruined / mc_sims, 4)

    # consecutive-loss risk: max run of losing trades
    max_consec = cur = 0
    for pnl in pnls:
        if pnl <= 0:
            cur += 1
            max_consec = max(max_consec, cur)
        else:
            cur = 0
    return {
        "n_trades": len(pnls),
        "win_rate": round(win_rate, 4),
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "avg_payoff_ratio_b": round(b, 3) if b is not None else None,
        "kelly": {k: (round(v, 4) if v is not None else None) for k, v in f_fracs.items()},
        "kelly_pct": {k: (round(v * 100, 2) if v is not None else None) for k, v in f_fracs.items()},
        "ruin_probability_by_risk_pct": ruin_by_risk,
        "max_consecutive_losses": max_consec,
        "guidance": (
            "Size at the fractional Kelly level (full Kelly is aggressive). "
            "If ruin probability at 1-2% risk is high, reduce size or drop the strategy."
        ),
    }


def drawdown_recovery(df: pd.DataFrame, cfg: BacktestConfig) -> dict[str, Any]:
    """Drawdown recovery (feature #26): empirical time-to-recover distribution
    from a backtest's drawdown episodes + the current drawdown depth."""
    if df is None or len(df) < 30:
        raise ValueError("Not enough data for drawdown recovery.")
    res = run_backtest(df, cfg)
    eq = res.equity_curve
    dd = eq["drawdown"]
    # walk episodes: find underwater start, trough, and recovery
    underwater = False
    start_i = 0
    episodes = []
    for i in range(len(dd)):
        v = float(dd.iloc[i])
        if not underwater and v < -1e-9:
            underwater = True
            start_i = i
        elif underwater and v >= -1e-9:
            underwater = False
            # Depth is the trough DURING the episode, not the value at the bar it
            # recovers on (which is ~0 by definition).
            depth = float(dd.iloc[start_i : i + 1].min())
            episodes.append({"start": str(dd.index[start_i].date()), "end": str(dd.index[i].date()), "depth_pct": round(depth * 100, 2), "recovery_days": int((dd.index[i] - dd.index[start_i]).days)})
        elif not underwater and v < -1e-9:
            pass
    # open episode (still underwater)
    if underwater:
        depth = float(dd.iloc[start_i:].min())
        episodes.append({"start": str(dd.index[start_i].date()), "end": None, "depth_pct": round(depth * 100, 2), "recovery_days": None})

    recovered = [e["recovery_days"] for e in episodes if e["recovery_days"] is not None]
    stats = {}
    if recovered:
        arr = np.array(recovered, dtype=float)
        stats = {"median_days": int(np.median(arr)), "p75_days": int(np.percentile(arr, 75)), "p95_days": int(np.percentile(arr, 95)), "n_episodes": len(arr)}
    current_dd = round(float(dd.min()) * 100, 2) if len(dd) else 0.0
    return {"episodes": episodes, "stats": stats, "current_max_drawdown_pct": current_dd,
            "note": "time-to-recover is calendar days from peak to new high (closed episodes only)."}


def walk_forward_refit(
    df: pd.DataFrame,
    cfg: BacktestConfig,
    param_key: str,
    values: list[float],
    n_windows: int = 4,
    train_frac: float = 0.6,
    primary: str = "sharpe",
) -> dict[str, Any]:
    """Real walk-forward optimization (feature #16).

    Unlike ``walk_forward`` (which reuses the same params everywhere), this
    RE-FITS one parameter on the TRAIN slice preceding each test window, then
    evaluates that config on the untouched TEST slice (out-of-sample). Reports
    per-window parameter drift and OOS persistence. The initial training
    prefix uses ``train_frac`` of the bars. The remaining bars form consecutive
    test windows, with training expanding to include each finished window.
    """
    if df is None or len(df) < 60:
        raise ValueError("Not enough data for walk-forward refit (need >= 60 bars).")
    if not values:
        raise ValueError("Provide at least one parameter value.")
    if not 0.3 <= train_frac <= 0.9:
        raise ValueError("train_frac must be between 0.3 and 0.9.")
    if not df.index.is_monotonic_increasing or not df.index.is_unique:
        raise ValueError("Walk-forward refit requires ordered, unique bars.")
    n_windows = int(np.clip(n_windows, 2, 12))

    total = len(df)
    first_test = int(total * train_frac)
    remaining = total - first_test
    planned_windows = min(n_windows, remaining // 20)
    if first_test < 20 or planned_windows == 0:
        raise ValueError("The training fraction must leave at least 20 bars each for training and testing.")
    test_size, remainder = divmod(remaining, planned_windows)

    windows = []
    for i in range(planned_windows):
        test_start = first_test + i * test_size + min(i, remainder)
        test_end = test_start + test_size + int(i < remainder)
        train_df = df.iloc[:test_start].copy()
        test_df = df.iloc[test_start:test_end].copy()

        # ---- refit on the train slice (growing window) ----
        best_value: float | None = None
        best_primary: float | None = None
        for v in values:
            p = dict(cfg.strategy_params)
            p[param_key] = v
            try:
                m = run_backtest(train_df, _cfg_slice(train_df, cfg, p)).metrics
                score = _f(m.get(primary))
            except Exception:  # noqa: BLE001
                score = None
            if score is not None and (best_primary is None or score > best_primary):
                best_primary = score
                best_value = float(v)
        if best_value is None:
            continue

        # ---- evaluate the refit config on the unseen test slice ----
        p_best = dict(cfg.strategy_params)
        p_best[param_key] = best_value
        try:
            test_res = run_backtest(test_df, _cfg_slice(test_df, cfg, p_best))
        except Exception:  # noqa: BLE001
            continue
        test_primary = _f(test_res.metrics.get(primary))

        windows.append(
            {
                "window": i + 1,
                "train_start": str(train_df.index[0].date()),
                "train_end": str(train_df.index[-1].date()),
                "test_start": str(test_df.index[0].date()),
                "test_end": str(test_df.index[-1].date()),
                "best_value": _f(best_value),
                "train_primary": _f(best_primary),
                "test_primary": _f(test_primary),
                "test_metrics": _json_clean(test_res.metrics),
            }
        )

    if not windows:
        raise ValueError("No walk-forward window could be fit (need longer train history).")

    best_vals = [w["best_value"] for w in windows if w["best_value"] is not None]
    test_sharpes = [w["test_primary"] for w in windows if w["test_primary"] is not None]
    train_sharpes = [w["train_primary"] for w in windows if w["train_primary"] is not None]

    # OOS persistence = correlation between train-edge and test-edge across windows
    persistence = None
    if len(train_sharpes) >= 3 and len(test_sharpes) == len(train_sharpes):
        arr_t = np.array(train_sharpes)
        arr_e = np.array(test_sharpes)
        if arr_t.std() > 1e-12 and arr_e.std() > 1e-12:
            persistence = float(np.corrcoef(arr_t, arr_e)[0, 1])

    summary = {
        "param_mean": round(float(np.mean(best_vals)), 4) if best_vals else None,
        "param_std": round(float(np.std(best_vals)), 4) if best_vals else None,
        "param_min": round(float(np.min(best_vals)), 4) if best_vals else None,
        "param_max": round(float(np.max(best_vals)), 4) if best_vals else None,
        "oos_primary_mean": round(float(np.mean(test_sharpes)), 4) if test_sharpes else None,
        "oos_primary_min": round(float(np.min(test_sharpes)), 4) if test_sharpes else None,
        "positive_oos_share": round(float(np.mean([s > 0 for s in test_sharpes])), 4) if test_sharpes else None,
        "persistence_corr": round(persistence, 4) if persistence is not None else None,
        "n_windows": len(windows),
        "requested_windows": n_windows,
        "planned_windows": planned_windows,
    }
    drift = (float(np.std(best_vals)) / (abs(float(np.mean(best_vals))) + 1e-12)) if best_vals else None
    stable_params = drift is not None and drift < 0.3
    oos_pos = (summary["positive_oos_share"] or 0) >= 0.5
    pers_ok = persistence is None or persistence > 0.3
    if len(windows) < 2:
        verdict = "Only one out-of-sample window completed. More data is needed to assess stability."
    elif stable_params and oos_pos and pers_ok:
        verdict = "Robust: params stable and edge persists out-of-sample"
    elif stable_params and oos_pos and not pers_ok:
        verdict = "Edge holds OOS but weak persistence across windows — verify before trusting"
    elif oos_pos:
        verdict = "Edge holds OOS but params drift — re-fit frequently"
    else:
        verdict = "Weak — train edge does not persist out-of-sample (overfit risk)"
    summary["param_cv"] = round(drift, 4) if drift is not None else None
    return {
        "symbol": cfg.symbol,
        "strategy": cfg.strategy,
        "param_key": param_key,
        "primary": primary,
        "train_frac": train_frac,
        "windows": windows,
        "summary": summary,
        "verdict": verdict,
    }


def walk_forward_heatmap(
    df: pd.DataFrame,
    cfg: BacktestConfig,
    param_key: str,
    values: list[float],
    n_windows: int = 4,
    primary: str = "sharpe",
) -> dict[str, Any]:
    """Walk-forward × parameter heatmap (feature #70).

    Sweeps one parameter inside EVERY walk-forward window and returns a
    matrix of ``primary`` (Sharpe) per window so the UI can chart where the
    best parameter sits over time — and how peaked the surface is per window.
    """
    if df is None or len(df) < 60:
        raise ValueError("Not enough data for a walk-forward heatmap.")
    if not values:
        raise ValueError("Provide at least one parameter value.")
    n_windows = int(np.clip(n_windows, 2, 12))

    total = len(df)
    test_size = max(20, int(total / n_windows))
    windows = []
    for i in range(n_windows):
        s0 = i * test_size
        s1 = total if i == n_windows - 1 else (i + 1) * test_size
        sub = df.iloc[s0:s1].copy()
        if len(sub) < 15:
            continue
        row = []
        for v in values:
            p = dict(cfg.strategy_params)
            p[param_key] = v
            try:
                m = run_backtest(sub, _cfg_slice(sub, cfg, p)).metrics
                row.append(_f(m.get(primary)))
            except Exception:  # noqa: BLE001
                row.append(None)
        best_v = None
        best_s = None
        for v, s in zip(values, row):
            if s is not None and (best_s is None or s > best_s):
                best_s = s
                best_v = float(v)
        windows.append(
            {
                "start": str(sub.index[0].date()),
                "end": str(sub.index[-1].date()),
                "values": row,
                "best_value": best_v,
                "best_score": round(best_s, 4) if best_s is not None else None,
                "max": round(float(max(s for s in row if s is not None)), 4) if any(s is not None for s in row) else None,
                "min": round(float(min(s for s in row if s is not None)), 4) if any(s is not None for s in row) else None,
            }
        )

    if not windows:
        raise ValueError("No window could be evaluated.")
    return {
        "symbol": cfg.symbol,
        "strategy": cfg.strategy,
        "param_key": param_key,
        "primary": primary,
        "values": values,
        "windows": windows,
        "best_value_overall": float(max(w["best_value"] for w in windows if w["best_value"] is not None)),
    }


def significance_toolkit(
    returns: pd.Series,
    trades: list | None = None,
    n_trials: int = 1,
    rf: float = 0.0,
    ann_factor: float = 252.0,
    n_boot: int = 500,
) -> dict[str, Any]:
    """Statistical significance toolkit (feature #14).

    From a strategy's daily return series: Sharpe t-statistic, bootstrap
    confidence intervals, the DEFLATED Sharpe ratio (Bailey & López de Prado)
    that penalizes the number of configurations tried, plus multiple-testing
    corrected p-values. ``n_trials`` should be the total number of backtests /
    parameter combos explored before picking this one.
    """
    rets = returns.dropna().to_numpy()
    if len(rets) < 30 or rets.std() == 0:
        return {"error": "Insufficient or degenerate returns."}

    try:
        from scipy.stats import norm
    except Exception:  # noqa: BLE001
        norm = None

    ann_mean = float(rets.mean() * ann_factor)
    q = float(ann_factor) if ann_factor and ann_factor > 0 else 252.0
    sr = float(rets.mean() / rets.std() * np.sqrt(q))
    sr_per = sr / np.sqrt(q)  # per-period Sharpe, which is what Lo's SE expects
    skew3 = float(((rets - rets.mean()) ** 3).mean() / rets.std() ** 3)
    kurt4 = float(((rets - rets.mean()) ** 4).mean() / rets.std() ** 4)

    # Lo (2002) standard error of the Sharpe ratio. The formula is per-period in
    # both SR and T; feeding it an annualized SR divided by daily T understated the
    # SE by ~sqrt(252) and made everything look significant.
    se_per = float(
        np.sqrt(
            (1 + 0.5 * sr_per ** 2 - skew3 * sr_per + (kurt4 - 1) / 4.0 * sr_per ** 2)
            / (len(rets) - 1)
        )
    )
    se = se_per * np.sqrt(q)
    t_stat = sr / se if se > 0 else 0.0
    p_value = float(2 * (1 - norm.cdf(abs(t_stat)))) if norm is not None else None

    # bootstrap percentile CI for Sharpe
    rng = np.random.default_rng(2026)
    boot_sr = np.zeros(n_boot)
    for b in range(n_boot):
        s = rng.choice(rets, size=len(rets), replace=True)
        if s.std() > 0:
            boot_sr[b] = float(s.mean() / s.std() * np.sqrt(ann_factor))
    ci_low, ci_high = (float(np.percentile(boot_sr, 5)), float(np.percentile(boot_sr, 95))) if n_boot else (None, None)

    # Deflated Sharpe (Bailey & López de Prado 2014). Expected maxima are in
    # per-period Sharpe units, matching the variance term.
    gamma = 0.5772
    n = max(int(n_trials), 1)
    if n <= 1 or norm is None:
        emax = 0.0
    else:
        emax = (1 - gamma) * norm.ppf(1 - 1.0 / n) + gamma * norm.ppf(1 - 1.0 / (n * np.e))
    var_sr = (1 - skew3 * sr_per + (kurt4 - 1) / 4.0 * sr_per ** 2) / max(len(rets) - 1, 1)
    if var_sr > 0 and norm is not None:
        dsr = float(norm.cdf((sr_per - emax) / np.sqrt(var_sr)))
    else:
        dsr = (1.0 if sr_per > emax else 0.0)
    expected_max_sharpe = float(emax) * np.sqrt(q)

    # multiple-testing corrected p-values
    p_bonf = min(p_value * n, 1.0) if p_value is not None else None
    p_sidak = (1 - (1 - p_value) ** n) if p_value is not None else None

    trades_used = trades is not None and len(trades) > 0
    return {
        "n_bars": int(len(rets)),
        "n_trials": n,
        "annual_return": round(ann_mean, 4),
        "sharpe": round(sr, 4),
        "sharpe_se": round(se, 4),
        "sharpe_t_stat": round(t_stat, 3),
        "p_value": round(p_value, 4) if p_value is not None else None,
        "significant": bool(p_value is not None and p_value < 0.05),
        "sharpe_ci_90": {"low": round(ci_low, 4), "high": round(ci_high, 4)} if ci_low is not None else None,
        "expected_max_sharpe_at_trials": round(expected_max_sharpe, 4),
        "deflated_sharpe": round(dsr, 4),
        "dsr_significant": bool(dsr > 0.95),
        "p_bonferroni": round(p_bonf, 4) if p_bonf is not None else None,
        "p_sidak": round(p_sidak, 4) if p_sidak is not None else None,
        "skew": round(skew3, 4),
        "excess_kurtosis": round(kurt4 - 3, 4),
        "has_trades": trades_used,
        "guidance": (
            "Sharpe is statistically significant even after penalizing the search"
            if dsr > 0.95 and (p_value or 1) < 0.05
            else ("Not significant after multiple-testing correction — treat as noise"
                  if dsr <= 0.95 else "Borrowed significance — verify out-of-sample")
        ),
    }


def backtest_overfitting_probability(
    df: pd.DataFrame,
    cfg: BacktestConfig,
    param_key: str,
    values: list[float],
    n_splits: int = 16,
    ann_factor: float = 252.0,
) -> dict[str, Any]:
    """Probability of backtest overfitting (feature #14), CSCV-lite.

    Runs each parameter configuration over the full sample to get a returns
    matrix, then repeatedly splits it into complementary halves (in-sample vs
    out-of-sample). PBO = frequency with which the best IS config lands in the
    bottom half of the OOS ranking. High PBO => the 'best' config is a
    data-mining artifact.
    """
    if df is None or len(df) < 60:
        raise ValueError("Not enough data for PBO.")
    if not values:
        raise ValueError("Provide at least one parameter value.")
    n_splits = int(np.clip(n_splits, 4, 60))

    cols: dict[Any, pd.Series] = {}
    for v in values:
        p = dict(cfg.strategy_params)
        p[param_key] = v
        try:
            res = run_backtest(df, _cfg_slice(df, cfg, p))
            cols[v] = res.equity_curve["returns"]
        except Exception:  # noqa: BLE001
            continue
    if len(cols) < 2:
        raise ValueError("PBO needs at least 2 working parameter values.")

    frame = pd.DataFrame(cols).dropna()
    if len(frame) < 40:
        raise ValueError("Not enough overlapping bars for PBO.")
    T, m = frame.shape
    rng = np.random.default_rng(2026)
    full_idx = np.arange(T)

    def _sr(x: np.ndarray) -> float:
        if x.std() <= 1e-12:
            return 0.0
        return float(x.mean() / x.std() * np.sqrt(ann_factor))

    omegas: list[float] = []
    # CSCV splits into CONTIGUOUS blocks and holds out complementary blocks.
    # Random row selection destroyed serial dependence, so the "OOS" half was
    # interleaved with the IS half and PBO came out systematically optimistic.
    blocks = np.array_split(full_idx, n_splits)
    block_ids = np.arange(len(blocks))
    n_is = max(1, len(blocks) // 2)
    for _ in range(n_splits):
        chosen = rng.choice(block_ids, size=n_is, replace=False)
        sel = np.concatenate([blocks[i] for i in chosen])
        oos_idx = np.concatenate([blocks[i] for i in block_ids if i not in set(chosen.tolist())])
        is_arr = frame.to_numpy()[sel]
        oos_arr = frame.to_numpy()[oos_idx]
        is_sr = np.array([_sr(is_arr[:, j]) for j in range(m)])
        oos_sr = np.array([_sr(oos_arr[:, j]) for j in range(m)])
        best_is = int(np.nanargmax(is_sr))
        # relative rank omega: 0 = best in OOS, 1 = worst in OOS
        omega = float(np.mean(oos_sr > oos_sr[best_is]))
        omegas.append(omega)

    pbo = float(np.mean([o > 0.5 for o in omegas]))
    mean_omega = float(np.mean(omegas))
    return {
        "symbol": cfg.symbol,
        "strategy": cfg.strategy,
        "param_key": param_key,
        "n_configs": m,
        "tested_values": list(cols),
        "n_splits": n_splits,
        "n_bars": int(T),
        "pbo": round(pbo, 4),
        "mean_oos_rank": round(mean_omega, 4),
        "verdict": (
            "Low overfitting risk"
            if pbo < 0.35
            else ("Moderate overfitting risk"
                  if pbo < 0.6 else "High overfitting risk — best config is likely a data-mining artifact")
        ),
    }


def strategy_ensemble(
    df: pd.DataFrame,
    cfg: BacktestConfig,
    strategies: list[dict],
    method: str = "inverse_vol",
) -> dict[str, Any]:
    """Multi-strategy ensemble combiner (feature #12).

    Runs each strategy/config on the SAME data, builds a returns matrix,
    reports pairwise correlation, then combines with either equal weights,
    inverse-volatility (equal risk) weights, or a daily consensus vote of the
    underlying signals. Returns per-strategy metrics, the combined equity
    curve and combined metrics.
    """
    if df is None or len(df) < 40:
        raise ValueError("Not enough data for a strategy ensemble.")
    if not strategies:
        raise ValueError("Provide at least one strategy.")
    method = method if method in ("equal", "inverse_vol", "consensus") else "inverse_vol"


    daily_ret = df["Close"].pct_change().fillna(0.0)
    members = []
    labels = []
    for spec in strategies:
        sname = spec.get("strategy", cfg.strategy)
        sparams = spec.get("strategy_params") or {}
        label = spec.get("label") or f"{sname}/{','.join(str(sparams.get(k, '')) for k in sorted(sparams)) or 'default'}"
        try:
            sub_cfg = _cfg_slice(df, cfg, dict(sparams))
            sub_cfg.strategy = sname
            res = run_backtest(df, sub_cfg)
        except Exception:  # noqa: BLE001
            continue
        labels.append(label)
        members.append(
            {
                "label": label,
                "strategy": sname,
                "strategy_params": sparams,
                "metrics": res.metrics,
                "returns": res.equity_curve["returns"].reindex(df.index).fillna(0.0),
                "signal": res.signals.reindex(df.index).fillna(0.0) if res.signals is not None else None,
            }
        )

    if len(members) < 2:
        raise ValueError("Need at least 2 strategies that run successfully to build an ensemble.")

    ret_df = pd.concat([m["returns"] for m in members], axis=1)
    ret_df.columns = labels
    corr = ret_df.corr().round(4)

    vols = ret_df.std() * np.sqrt(cfg.ann_factor)
    if method == "inverse_vol":
        inv = 1.0 / vols.replace(0, np.nan)
        weights = (inv / inv.sum()).fillna(0.0)
    elif method == "consensus":
        weights = pd.Series(1.0 / len(members), index=labels)
    else:
        weights = pd.Series(1.0 / len(members), index=labels)

    if method == "consensus":
        pos = pd.concat(
            [m["signal"].fillna(0.0) for m in members], axis=1
        ).fillna(0.0)
        # weighted vote: sum of signed signals; positive = long, negative = short
        vote_raw = (pos * weights.to_numpy()).sum(axis=1)
        vote = np.sign(vote_raw)
        # The vote is formed from bar t's close, so it can only earn bar t+1's
        # return. Applying it to ``daily_ret`` at t was a one-bar look-ahead worth
        # ~24 points of phantom return on the test fixture.
        position = vote.shift(1).fillna(0.0)
        strat_ret = position * daily_ret
        agreement = (np.sign(pos) == np.sign(np.expand_dims(vote, 1))).sum(axis=1)
    else:
        combined = (ret_df * weights.to_numpy()).sum(axis=1)
        strat_ret = combined
        position = None

    equity = cfg.initial_capital * (1.0 + strat_ret.fillna(0.0)).cumprod()
    eq_df = pd.DataFrame({"equity": equity}, index=df.index)
    eq_df["benchmark"] = df["Close"] / df["Close"].iloc[0] * cfg.initial_capital
    eq_df["returns"] = eq_df["equity"].pct_change().fillna(0.0)
    eq_df["drawdown"] = eq_df["equity"] / eq_df["equity"].cummax() - 1.0
    eq_df["exposure"] = (position if position is not None else weights.sum()).astype(float).fillna(1.0) if position is not None else pd.Series(1.0, index=df.index)

    combined_metrics = compute_metrics(eq_df, [], cfg.initial_capital, rf=cfg.rf, ann_factor=cfg.ann_factor)

    return {
        "symbol": cfg.symbol,
        "method": method,
        "labels": labels,
        "members": [
            {"label": m["label"], "strategy": m["strategy"], "strategy_params": m["strategy_params"], "metrics": m["metrics"]}
            for m in members
        ],
        "weights": {lbl: round(float(weights[lbl]), 4) for lbl in labels},
        "vols_ann": {lbl: round(float(vols[lbl]), 4) for lbl in labels},
        "correlation": {"labels": labels, "matrix": corr.values.tolist()},
        "metrics": combined_metrics,
        "equity_curve": [
            {
                "date": str(ts.date()),
                "equity": round(float(eq_df.at[ts, "equity"]), 2),
                "benchmark": round(float(eq_df.at[ts, "benchmark"]), 2),
            }
            for ts in eq_df.index
        ],
        "agreement": (
            [round(float(v), 3) for v in agreement[:: max(1, len(agreement) // 250)]]
            if method == "consensus" else []
        ),
    }


def portfolio_construction(
    returns_dict: dict[str, pd.Series],
    rf: float = 0.0,
    ann_factor: float = 252.0,
    l2_gamma: float = 0.1,
) -> dict[str, Any]:
    """Portfolio construction engine (feature #24).

    From a dict of return series (strategies or assets): covariance shrinkage,
    then weight vectors for equal-weight, inverse-volatility, risk-parity and
    Markowitz max-Sharpe portfolios with a comparison table.
    """
    if not returns_dict:
        return {"error": "No return series provided."}
    frame = pd.DataFrame(returns_dict).dropna()
    if len(frame) < 30:
        return {"error": "Not enough overlapping history to build a portfolio."}
    names = list(frame.columns)
    n = len(names)

    mu = frame.mean().to_numpy() * ann_factor
    cov = frame.cov().to_numpy() * ann_factor
    # shrink toward the diagonal (equal-var target) to stabilize max-Sharpe
    target = np.diag(np.full(n, np.mean(np.diag(cov)) if np.diag(cov).size else 1.0))
    cov_shrunk = (1 - l2_gamma) * cov + l2_gamma * target

    def _wstats(w: np.ndarray) -> dict[str, float]:
        w = np.asarray(w, dtype=float)
        ret = float(w @ mu)
        vol = float(np.sqrt(max(w @ cov_shrunk @ w, 0.0)))
        sr = float((ret - rf) / vol) if vol > 0 else 0.0
        return {"return": round(ret, 4), "vol": round(vol, 4), "sharpe": round(sr, 4)}

    methods: dict[str, dict] = {}

    # equal weight
    w_eq = np.full(n, 1.0 / n)
    methods["equal"] = {"weights": w_eq.tolist(), **_wstats(w_eq)}

    # inverse-vol
    vols = np.sqrt(np.diag(cov_shrunk))
    if np.all(vols > 0):
        w_iv = (1.0 / vols) / (1.0 / vols).sum()
    else:
        w_iv = w_eq
    methods["inverse_vol"] = {"weights": w_iv.tolist(), **_wstats(w_iv)}

    # risk-parity (max sum log w s.t. w'Sig w <= 1, sum(w)=1)
    try:
        from scipy.optimize import minimize
    except Exception:  # noqa: BLE001
        minimize = None
    if minimize is not None:
        def _rp_obj(w):
            if np.any(w <= 0):
                return 1e6
            return -np.sum(np.log(w))
        cons = [
            {"type": "eq", "fun": lambda w: np.sum(w) - 1.0},
            {"type": "ineq", "fun": lambda w: 1.0 - w @ cov_shrunk @ w},
        ]
        res = minimize(
            _rp_obj, np.full(n, 1.0 / n), method="SLSQP",
            bounds=[(1e-4, 1.0)] * n, constraints=cons, options={"maxiter": 400, "ftol": 1e-10},
        )
        if res.success:
            w_rp = res.x / res.x.sum()
        else:
            w_rp = w_iv
        methods["risk_parity"] = {"weights": w_rp.tolist(), **_wstats(w_rp)}
    else:
        methods["risk_parity"] = {"weights": w_iv.tolist(), **_wstats(w_iv)}

    # Markowitz max-Sharpe (long-only)
    if minimize is not None:
        def _neg_sr(w):
            vol = float(np.sqrt(max(w @ cov_shrunk @ w, 1e-12)))
            return -(float(w @ mu) - rf) / vol
        cons = [{"type": "eq", "fun": lambda w: np.sum(w) - 1.0}]
        res = minimize(
            _neg_sr, w_iv, method="SLSQP",
            bounds=[(0.0, 1.0)] * n, constraints=cons, options={"maxiter": 400, "ftol": 1e-10},
        )
        w_ms = res.x / res.x.sum() if res.success else w_iv
    else:
        w_ms = w_iv
    methods["max_sharpe"] = {"weights": w_ms.tolist(), **_wstats(w_ms)}

    corr = frame.corr().round(4)
    best_method = max(methods, key=lambda k: methods[k]["sharpe"])
    return {
        "labels": names,
        "n": n,
        "covariance_shrunk": cov_shrunk.round(4).tolist(),
        "correlation": {"labels": names, "matrix": corr.values.tolist()},
        "annualized_returns": {names[i]: round(float(mu[i]), 4) for i in range(n)},
        "annualized_vols": {names[i]: round(float(np.sqrt(cov[i, i])), 4) for i in range(n)},
        "methods": {k: {"weights": {names[i]: round(float(w["weights"][i]), 4) for i in range(n)},
                        "return": w["return"], "vol": w["vol"], "sharpe": w["sharpe"]}
                   for k, w in methods.items()},
        "best_method": best_method,
        "l2_gamma": l2_gamma,
    }


def stress_test(
    df: pd.DataFrame,
    cfg: BacktestConfig,
    vol_multiplier: float = 1.0,
    fee_multiplier: float = 1.0,
    slippage_multiplier: float = 1.0,
    crash_pct: float = 0.0,
    crash_days: int = 0,
) -> dict[str, Any]:
    """Scenario stress sliders (feature #25).

    What-if on any backtest: volatility multiplier (re-scales the daily return
    path), fee & slippage multipliers (re-run with scaled costs), and an
    optional crash ramp. Each stressed run is diffed against the baseline so
    the UI can show 'what breaks it?' for every strategy.
    """
    if df is None or len(df) < 30:
        raise ValueError("Not enough data for stress testing.")

    def _run(sub: pd.DataFrame, base: BacktestConfig) -> dict:
        try:
            res = run_backtest(sub, base)
            return {"metrics": res.metrics, "equity": res.equity_curve}
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    baseline_cfg = _cfg_slice(df, cfg, dict(cfg.strategy_params))
    baseline = _run(df, baseline_cfg)
    base_metrics = baseline.get("metrics") or {}

    scenarios = []

    if abs(vol_multiplier - 1.0) > 1e-9:
        sub = _scale_vol(df, float(vol_multiplier))
        r = _run(sub, _cfg_slice(sub, cfg, dict(cfg.strategy_params)))
        if "metrics" in r:
            scenarios.append(("vol_x", f"Volatility × {vol_multiplier:g}", r))

    if abs(fee_multiplier - 1.0) > 1e-9:
        sub_cfg = _cfg_slice(df, cfg, dict(cfg.strategy_params))
        sub_cfg.commission_pct = float(cfg.commission_pct) * float(fee_multiplier)
        r = _run(df, sub_cfg)
        if "metrics" in r:
            scenarios.append(("fee_x", f"Fees × {fee_multiplier:g}", r))

    if abs(slippage_multiplier - 1.0) > 1e-9:
        sub_cfg = _cfg_slice(df, cfg, dict(cfg.strategy_params))
        sub_cfg.slippage_bps = float(cfg.slippage_bps) * float(slippage_multiplier)
        r = _run(df, sub_cfg)
        if "metrics" in r:
            scenarios.append(("slippage_x", f"Slippage × {slippage_multiplier:g}", r))

    if crash_pct and crash_days > 0:
        # ``crash_pct`` is a PERCENT (schema 0..100, UI default 25). ``_apply_shock``
        # takes a fraction, so 25 used to become a -2500% move and produced
        # negative prices plus a +10,000% "crash" return.
        sub = _apply_shock(
            df,
            {
                "id": "crash",
                "type": "shock",
                "shock_pct": -abs(float(crash_pct)) / 100.0,
                "shock_days": int(crash_days),
            },
        )
        r = _run(sub, _cfg_slice(sub, cfg, dict(cfg.strategy_params)))
        if "metrics" in r:
            scenarios.append(("crash", f"Crash −{crash_pct:g}% over {int(crash_days)}d", r))

    out = []
    for sid, name, r in scenarios:
        m = r["metrics"]
        out.append(
            {
                "id": sid,
                "name": name,
                "metrics": m,
                "diff": {
                    "total_return": _f((m.get("total_return") or 0) - (base_metrics.get("total_return") or 0)),
                    "sharpe": _f((m.get("sharpe") or 0) - (base_metrics.get("sharpe") or 0)),
                    "max_drawdown": _f((m.get("max_drawdown") or 0) - (base_metrics.get("max_drawdown") or 0)),
                    "annual_vol": _f((m.get("annual_vol") or 0) - (base_metrics.get("annual_vol") or 0)),
                },
            }
        )

    return {
        "symbol": cfg.symbol,
        "strategy": cfg.strategy,
        "inputs": {
            "vol_multiplier": vol_multiplier,
            "fee_multiplier": fee_multiplier,
            "slippage_multiplier": slippage_multiplier,
            "crash_pct": crash_pct,
            "crash_days": crash_days,
        },
        "baseline": base_metrics,
        "scenarios": out,
    }


def hmm_regime_analysis(
    df: pd.DataFrame,
    cfg: BacktestConfig,
    n_states: int = 3,
    lookback: int = 20,
) -> dict[str, Any]:
    """HMM regime detection (feature #53).

    Fits a numpy-only Gaussian HMM over daily log-returns + rolling realized
    vol, Viterbi-decodes a state series, and reports per-regime statistics
    PLUS per-regime strategy performance (from one full backtest, grouped by
    state) and the state transition matrix.
    """
    if df is None or len(df) < 80:
        raise ValueError("Not enough data for HMM regime detection.")
    n_states = int(np.clip(n_states, 2, 5))
    from .engine.regimes import GaussianHMM

    close = df["Close"]
    log_ret = np.log(close / close.shift(1)).fillna(0.0)
    vol = close.pct_change().rolling(int(lookback)).std().fillna(0.0)
    features = np.column_stack([log_ret.to_numpy(), vol.to_numpy()])

    hmm = GaussianHMM(n_states=n_states, seed=7).fit(features)
    states = hmm.predict(features)

    res = run_backtest(df, cfg)
    eq = res.equity_curve
    strat_ret = eq["returns"].to_numpy()
    bench_ret = close.pct_change().fillna(0.0).to_numpy()

    # per-state stats
    all_vol = [float(np.std(log_ret.to_numpy()[states == s])) * np.sqrt(cfg.ann_factor) for s in range(n_states)]
    med_vol = float(np.median(all_vol)) if all_vol else 0.0
    state_stats = []
    labels = {}
    for s in range(n_states):
        mask = states == s
        if mask.sum() == 0:
            continue
        sret = strat_ret[mask]
        bret = bench_ret[mask]
        vol_ann = all_vol[s]
        direction = "bull" if float(np.mean(bret)) > 0 else "bear"
        volflag = "hv" if vol_ann > med_vol * 1.15 else ("lv" if vol_ann < med_vol * 0.85 else "mv")
        labels[s] = f"{direction}/{volflag}"
        state_stats.append(
            {
                "state": s,
                "label": labels[s],
                "n_days": int(mask.sum()),
                "share": round(float(mask.mean()), 4),
                "market_avg_daily": round(float(np.mean(bret)), 6),
                "market_vol_ann": round(vol_ann, 4),
                "strat_avg_daily": round(float(np.mean(sret)), 6),
                "strat_vol_ann": round(float(np.std(sret)) * np.sqrt(cfg.ann_factor), 4),
                "strat_sharpe": round(float(np.mean(sret) / np.std(sret) * np.sqrt(cfg.ann_factor)), 3) if np.std(sret) > 0 else None,
            }
        )
    state_stats.sort(key=lambda r: r["share"], reverse=True)

    # contiguous episodes for the overlay
    episodes = []
    start = 0
    for i in range(1, len(states) + 1):
        if i == len(states) or states[i] != states[start]:
            episodes.append(
                {
                    "start": str(df.index[start].date()),
                    "end": str(df.index[i - 1].date()),
                    "state": int(states[start]),
                    "label": labels.get(int(states[start]), "?"),
                    "days": int(i - start),
                }
            )
            start = i

    return {
        "symbol": cfg.symbol,
        "strategy": cfg.strategy,
        "n_states": n_states,
        "features": ["log_return", f"vol_{lookback}d"],
        "state_stats": state_stats,
        "transition_matrix": [[round(float(v), 3) for v in row] for row in hmm.transition_matrix()],
        "episodes": episodes,
        "series": [
            {
                "date": str(ts.date()),
                "state": int(states[i]),
                "label": labels.get(int(states[i]), "?"),
            }
            for i, ts in enumerate(df.index)
        ],
        "note": "Regimes are HMM states over returns+vol; per-regime strategy stats come from one backtest grouped by state.",
    }


def gap_event_study(
    df: pd.DataFrame,
    gap_pct: float,
    *,
    threshold_pct: float | None = None,
    horizons: tuple[int, ...] = (1, 3, 5, 10),
    lookback_days: int | None = None,
) -> dict[str, Any]:
    """Forward returns after historical opening gaps at least as large as the current one.

    This is the honest way to "test today": a daily backtest cannot include an unfinished bar,
    but the current gap can be compared with every completed analog in the history. Returns the
    sample size and a Wilson interval with every win rate, because a 5-event "80% win rate" is
    not a signal. The event is entered at the event day's close (no look-ahead); the caller must
    say so.
    """
    if df is None or len(df) < 40:
        raise ValueError("Not enough history for a gap event study.")
    frame = df.dropna(subset=["Open", "Close"]).copy()
    if lookback_days:
        frame = frame.tail(max(40, int(lookback_days)))
    threshold = float(gap_pct if threshold_pct is None else threshold_pct)
    gaps = frame["Open"] / frame["Close"].shift(1) - 1.0
    if threshold < 0:
        mask = gaps <= threshold
    else:
        mask = gaps >= threshold
    # The last row may be today's partial bar; an event study needs a completed close.
    if len(frame) and str(frame.index[-1].date()) >= str(pd.Timestamp.today().date()):
        mask.iloc[-1] = False
    events = frame.index[mask.fillna(False)]
    out_horizons: dict[str, Any] = {}
    for horizon in horizons:
        fwd = frame["Close"].shift(-int(horizon)) / frame["Close"] - 1.0
        values = fwd.reindex(events).dropna()
        n = int(len(values))
        if n == 0:
            out_horizons[str(horizon)] = {"n": 0, "note": "no completed analog"}
            continue
        wins = int((values > 0).sum())
        try:
            from .portfolio.setups import wilson

            lo, hi = wilson(wins, n)
        except Exception:  # noqa: BLE001
            lo = hi = None
        out_horizons[str(horizon)] = {
            "n": n,
            "mean": round(float(values.mean()), 6),
            "median": round(float(values.median()), 6),
            "win_rate": round(wins / n, 4),
            "wilson_low": None if lo is None else round(float(lo), 4),
            "wilson_high": None if hi is None else round(float(hi), 4),
            "best": round(float(values.max()), 6),
            "worst": round(float(values.min()), 6),
        }
    sample = []
    for ts in list(events)[-10:]:
        row = {"date": str(pd.Timestamp(ts).date()), "gap_pct": round(float(gaps.loc[ts]), 6)}
        for horizon in horizons:
            fwd = frame["Close"].shift(-int(horizon)) / frame["Close"] - 1.0
            value = fwd.get(ts)
            row[f"fwd_{horizon}d"] = None if pd.isna(value) else round(float(value), 6)
        sample.append(row)
    return {
        "event_gap_pct": round(float(gap_pct), 6),
        "threshold_pct": round(threshold, 6),
        "n": int(len(events)),
        "horizons": out_horizons,
        "events": sample,
        "entry": "event-day close",
        "note": (
            "Historical analogs, not a forecast. A daily backtest cannot include today's "
            "unfinished bar; this compares the current gap with completed events. Quote n and "
            "the Wilson interval, never a bare win rate."
        ),
    }


def _scale_vol(df: pd.DataFrame, mult: float) -> pd.DataFrame:
    """Rescale the daily return path by a multiplier and rebuild the OHLC."""
    out = df.copy()
    rets = out["Close"].pct_change().fillna(0.0) * mult
    new_close = out["Close"].iloc[0] * (1.0 + rets).cumprod()
    factor = new_close / out["Close"]
    for col in ("Open", "High", "Low", "Close"):
        out[col] = out[col] * factor
    return out


def dividend_analysis(df: pd.DataFrame, cfg: BacktestConfig) -> dict[str, Any]:
    """Compare a raw-price simulation with the same trades plus implied dividend cash."""
    if df is None or len(df) < 30:
        raise ValueError("Not enough data for dividend analysis.")
    price_columns = ["Open", "High", "Low", "Close"]
    raw_columns = [f"{column}Raw" for column in price_columns]
    if "Close" not in df or not all(column in df for column in raw_columns):
        return {
            "error": "Raw prices are not cached for this symbol. Re-download the symbol with 'force refresh' to store the raw/adjusted dual basis.",
        }
    prices = df[[*raw_columns, "Close"]].apply(pd.to_numeric, errors="coerce")
    invalid = (~np.isfinite(prices) | (prices <= 0)).any(axis=1)
    if invalid.any():
        first = invalid.index[invalid][0].date()
        return {"error": f"Paired raw and adjusted prices are incomplete on {first}. Refresh the full window."}
    raw = df.copy()
    raw[price_columns] = prices[raw_columns].set_axis(price_columns, axis=1)
    ratio = prices["Close"] / raw["Close"]
    # The implied payout is relative to the prior raw close. Ignore rounding
    # noise and refuse drops that suggest inconsistent adjustment factors.
    implied_yield = 1.0 - ratio.shift(1) / ratio
    inconsistent = implied_yield < -1e-5
    if inconsistent.any():
        first = inconsistent.index[inconsistent][0].date()
        return {"error": f"The price adjustment factor decreases on {first}. Refresh the full window."}
    div_yield = implied_yield.where(implied_yield > 1e-5, 0.0)

    eq = run_backtest(raw, cfg).equity_curve
    cash_per_share = (raw["Close"].shift(1) * div_yield).fillna(0.0)
    # Shares held at the previous close determine entitlement. Keep dividend
    # proceeds in cash so both curves use exactly the same trades.
    dividend_cash = cash_per_share * eq["position"].shift(1, fill_value=0.0)
    total_eq = eq["equity"] + dividend_cash.cumsum()

    price_ret = float(eq["equity"].iloc[-1] / cfg.initial_capital - 1.0)
    tot_ret = float(total_eq.iloc[-1] / cfg.initial_capital - 1.0)
    yield_series = div_yield[div_yield > 0]
    ann_div_yield = float(yield_series.sum() / max((df.index[-1] - df.index[0]).days / 365.25, 0.25))

    div_dates = [str(ts.date()) for ts in div_yield.index[div_yield > 0]]
    return {
        "symbol": cfg.symbol,
        "strategy": cfg.strategy,
        "price_total_return": round(price_ret, 4),
        "total_return_with_dividends": round(tot_ret, 4),
        "dividend_contribution_pp": round(tot_ret - price_ret, 4),
        "dividend_share_of_return": round((tot_ret - price_ret) / tot_ret, 4) if abs(tot_ret) > 1e-9 else None,
        "annualized_dividend_yield": round(ann_div_yield, 4),
        "dividend_payouts": len(div_dates),
        "last_dividend_dates": div_dates[-10:],
        "equity_curve": [
            {
                "date": str(ts.date()),
                "price": round(float(eq["equity"].at[ts]), 2),
                "total": round(float(total_eq.at[ts]), 2),
                "benchmark": round(float(eq["benchmark"].at[ts]), 2),
            }
            for ts in eq.index[:: max(1, len(eq.index) // 400)]
        ],
    }
