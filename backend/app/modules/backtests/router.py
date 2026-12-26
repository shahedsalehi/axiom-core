"""Backtest / analytics endpoints, moved verbatim out of app/main.py (wave W2-D).

Covers the backtest/analytics family:

    POST /api/backtest[/...]  (intraday, options, walkforward, multiframe,
    sweep, scenarios, signal-quality, kelly, recovery, curvefit, traintest,
    ml-signals, walkforward-refit, walkforward-heatmap, significance, pbo,
    ensemble, stress, dividends, regimes)
    POST /api/montecarlo      POST /api/retirement
    POST /api/screener        POST /api/compare

Domain logic lives in ``app.analytics`` / ``app.engine.*`` and is imported
rather than copied. Shared helpers that stayed in the monolith (``get_data``,
``cache``, ``load_universe_dfs``, ``_record_user_experiment``,
``_intraday_ann_factor`` in ``app/main.py``) are imported lazily inside
handlers to avoid circular imports; everything else imports at module level.
"""

import logging
import re
from datetime import date

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from typing import Any

from ... import analytics
from ...data.fetcher import fetch_intraday
from ...engine.engine import BacktestConfig, run_backtest
from ...engine.screener import compare as run_compare
from ...engine.screener import screen as run_screen
from ...schemas import (
    BacktestRequest,
    CompareRequest,
    EnsembleRequest,
    MonteCarloRequest,
    ParamSweepRequest,
    RegimesRequest,
    RetirementRequest,
    ScenarioReplayRequest,
    ScreenerRequest,
    SignificanceRequest,
    StressTestRequest,
    TrainTestRequest,
    WalkForwardHeatmapRequest,
    WalkForwardRefitRequest,
    WalkForwardRequest,
)

log = logging.getLogger("axiom")

router = APIRouter(prefix="/api")


class IntradayBacktestRequest(BaseModel):
    symbol: str
    interval: str = "15m"
    period: str = "5d"
    strategy: str = "sma_cross"
    strategy_params: dict[str, Any] = Field(default_factory=dict)
    initial_capital: float = 100_000.0
    commission_pct: float = 0.0
    slippage_bps: float = 0.0
    max_rows: int | None = None


class OptionsBacktestRequest(BaseModel):
    symbol: str
    strategy: str = "covered_call"
    tenor_dte: int = 30
    target_delta: float = 0.30
    spread_width_pct: float = 0.10
    capital: float = 100_000.0
    allocation_pct: float = 10.0
    start: str | None = None
    end: str | None = None


@router.post("/backtest/intraday")
def api_backtest_intraday(req: IntradayBacktestRequest):
    """Intraday backtest (#9): run a strategy on 1m-1h bars from Yahoo."""
    from ...main import _intraday_ann_factor, cache

    try:
        df = fetch_intraday(
            req.symbol, period=req.period, interval=req.interval, max_rows=req.max_rows, cache=cache
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if df is None or len(df) < 5:
        raise HTTPException(status_code=404, detail=f"No intraday data for {req.symbol}.")
    cfg = BacktestConfig(
        symbol=req.symbol,
        strategy=req.strategy,
        strategy_params=req.strategy_params,
        start=str(df.index[0]),
        end=str(df.index[-1]),
        initial_capital=req.initial_capital,
        commission_pct=req.commission_pct,
        slippage_bps=req.slippage_bps,
        # #28: intraday bars/year so Sharpe/vol annualize correctly (not 252)
        ann_factor=_intraday_ann_factor(req.interval),
    )
    try:
        result = run_backtest(df, cfg)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    eq = result.equity_curve
    return {
        "symbol": result.symbol,
        "strategy": result.strategy,
        "interval": req.interval,
        "period": req.period,
        "rows": len(df),
        "metrics": result.metrics,
        "equity_curve": [
            {
                "date": str(ts),
                "equity": round(float(eq.at[ts, "equity"]), 2),
                "benchmark": round(float(eq.at[ts, "benchmark"]), 2),
            }
            for ts in eq.index
        ],
        "trades": [t.__dict__ for t in result.trades],
    }


@router.post("/backtest/options")
def api_backtest_options(req: OptionsBacktestRequest):
    """Options strategy backtester (#40) on a synthetic historical surface (#39)."""
    from ...main import _record_user_experiment, get_data
    from ...options.strategies import backtest_options_strategy
    from ...options.synthetic import reconstruct_history

    df = get_data(req.symbol, req.start or "2010-01-01", req.end or "2026-12-31", auto_fetch=True)
    df = df.copy()
    df.attrs["symbol"] = req.symbol.upper()
    try:
        surface = reconstruct_history(df)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        result = backtest_options_strategy(
            surface,
            req.strategy,
            tenor_dte=req.tenor_dte,
            target_delta=req.target_delta,
            spread_width_pct=req.spread_width_pct,
            capital=req.capital,
            allocation_pct=req.allocation_pct,
            start=req.start,
            end=req.end,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _record_user_experiment(
        "options_backtest",
        {"symbol": req.symbol, "strategy": req.strategy, "strategy_params": {}},
        result,
    )
    return result


@router.post("/backtest")
def api_backtest(req: BacktestRequest):
    """Full single-symbol backtest: equity curve, trades, monthly/yearly stats.
    Body is a BacktestRequest (symbol, strategy, strategy_params, date range,
    capital, commissions, slippage, sizing/risk, benchmark, rf).
    An explicit benchmark must have a valid daily close for every strategy session.
    Invalid strategy closes or opens required by next-open mode return HTTP 400.
    Returns {symbol, benchmark_symbol, data_coverage, strategy, metrics,
    equity_curve, trades, monthly, yearly, underwater, regimes, signals, log}."""
    from ...main import _record_user_experiment, cache, get_data

    strategy_symbol = req.symbol.strip().upper()
    requested_benchmark = req.benchmark.strip().upper()
    if requested_benchmark and not re.fullmatch(r"[A-Z0-9^][A-Z0-9.^=-]{0,23}", requested_benchmark):
        raise HTTPException(status_code=400, detail="Invalid benchmark ticker.")
    benchmark_symbol = requested_benchmark or strategy_symbol
    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    benchmark_bars = None
    benchmark_close = None
    if benchmark_symbol != strategy_symbol:
        benchmark_bars = get_data(benchmark_symbol, req.start, req.end, auto_fetch=True)
        if "Close" not in benchmark_bars:
            raise HTTPException(status_code=400, detail=f"Benchmark {benchmark_symbol} has no close prices.")
        benchmark_close = benchmark_bars["Close"]
    cfg = BacktestConfig(
        symbol=req.symbol,
        strategy=req.strategy,
        strategy_params=req.strategy_params,
        start=req.start,
        end=req.end,
        initial_capital=req.initial_capital,
        commission=req.commission,
        commission_pct=req.commission_pct,
        slippage_bps=req.slippage_bps,
        sizing_mode=req.sizing_mode,
        sizing_params=req.sizing_params,
        risk_params=req.risk_params,
        benchmark=benchmark_symbol,
        execution=req.execution,
        rf=req.rf,
        ann_factor=req.ann_factor,
    )
    try:
        result = run_backtest(df, cfg, benchmark_close=benchmark_close)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    eq = result.equity_curve
    coverage = {"strategy": cache.describe_daily_window(strategy_symbol, df, req.start, req.end)}
    if benchmark_bars is not None:
        used_sessions = benchmark_bars.index.tz_localize(None).normalize().isin(
            df.index.tz_localize(None).normalize()
        )
        coverage["benchmark"] = cache.describe_daily_window(
            benchmark_symbol, benchmark_bars.loc[used_sessions], req.start, req.end
        )
    payload = {
        "symbol": result.symbol,
        "benchmark_symbol": benchmark_symbol,
        "data_coverage": coverage,
        "strategy": result.strategy,
        "metrics": result.metrics,
        "equity_curve": [
            {
                "date": str(ts.date()),
                "equity": round(float(eq.at[ts, "equity"]), 2),
                "benchmark": round(float(eq.at[ts, "benchmark"]), 2),
                "drawdown": round(float(eq.at[ts, "drawdown"]), 5),
                "exposure": round(float(eq.at[ts, "exposure"]), 4),
            }
            for ts in eq.index
        ],
        "trades": [t.__dict__ for t in result.trades],
        "monthly": result.monthly,
        "yearly": result.yearly,
        "underwater": result.underwater,
        "regimes": result.regimes,
        "signals": (
            result.signals.round(4).fillna(0.0).to_dict()
            if result.signals is not None
            else {}
        ),
        "log": result.log,
    }
    _record_user_experiment(
        "backtest",
        {
            "symbol": req.symbol,
            "strategy": req.strategy,
            "strategy_params": req.strategy_params,
            "benchmark": benchmark_symbol,
        },
        payload,
    )
    return payload


@router.post("/backtest/walkforward")
def api_walkforward(req: WalkForwardRequest):
    """Walk-forward robustness: run the strategy on n_windows rolling windows.
    Body {symbol, strategy, strategy_params, n_windows, overlap, ...};
    returns {n_windows, windows: [{start, end, metric}], summary}."""
    from ...main import _record_user_experiment, cache

    df = cache.load(req.symbol, start=req.start, end=req.end)
    if df is None or df.empty:
        raise HTTPException(status_code=404, detail=f"No cached data for {req.symbol}.")
    cfg = BacktestConfig(
        symbol=req.symbol,
        strategy=req.strategy,
        strategy_params=req.strategy_params,
        start=req.start,
        end=req.end,
        initial_capital=req.initial_capital,
        commission_pct=req.commission_pct,
        slippage_bps=req.slippage_bps,
    )
    try:
        result = analytics.walk_forward(df, cfg, n_windows=req.n_windows, overlap=req.overlap)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _record_user_experiment(
        "walk_forward",
        {"symbol": req.symbol, "strategy": req.strategy, "strategy_params": req.strategy_params},
        result,
    )
    return result


@router.post("/backtest/multiframe")
def api_multiframe(req: WalkForwardRequest):
    """Multi-timeframe ensemble (#12)."""
    from ...main import _record_user_experiment, cache

    df = cache.load(req.symbol, start=req.start, end=req.end)
    if df is None or df.empty:
        raise HTTPException(status_code=404, detail=f"No cached data for {req.symbol}.")
    cfg = BacktestConfig(
        symbol=req.symbol,
        strategy=req.strategy,
        strategy_params=req.strategy_params,
        start=req.start,
        end=req.end,
        initial_capital=req.initial_capital,
        commission_pct=req.commission_pct,
        slippage_bps=req.slippage_bps,
    )
    try:
        result = analytics.multi_timeframe_ensemble(df, cfg)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _record_user_experiment(
        "backtest",
        {"symbol": req.symbol, "strategy": req.strategy, "strategy_params": req.strategy_params},
        result,
    )
    return result


@router.post("/backtest/sweep")
def api_sweep(req: ParamSweepRequest):
    """Parameter sweep: backtest a strategy across one parameter's values.
    Body {param_key, values, primary, ...}; returns {param, values,
    result_column, table: [{param_key, ...metrics}], best}."""
    from ...main import _record_user_experiment, cache

    df = cache.load(req.symbol, start=req.start, end=req.end)
    if df is None or df.empty:
        raise HTTPException(status_code=404, detail=f"No cached data for {req.symbol}.")
    cfg = BacktestConfig(
        symbol=req.symbol,
        strategy=req.strategy,
        strategy_params=req.strategy_params,
        start=req.start,
        end=req.end,
        initial_capital=req.initial_capital,
        commission_pct=req.commission_pct,
        slippage_bps=req.slippage_bps,
    )
    try:
        result = analytics.parameter_sweep(
            df, cfg, req.param_key, req.values, primary=req.primary
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _record_user_experiment(
        "parameter_sweep",
        {"symbol": req.symbol, "strategy": req.strategy, "strategy_params": req.strategy_params},
        result,
    )
    return result


@router.post("/backtest/scenarios")
def api_scenarios(req: ScenarioReplayRequest):
    """Scenario replay (#14): historical windows + hypothetical shocks,
    each diffed against the full-sample baseline."""
    from ...main import get_data

    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    cfg = BacktestConfig(
        symbol=req.symbol,
        strategy=req.strategy,
        strategy_params=req.strategy_params,
        start=req.start,
        end=req.end,
        initial_capital=req.initial_capital,
    )
    try:
        return analytics.scenario_replay(df, cfg, scenarios=req.scenarios)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/backtest/signal-quality")
def api_signal_quality(req: BacktestRequest):
    """Signal diagnostics (#13/#15): IC vs forward returns, hit rate by horizon,
    long/short leg quality, rolling-Sharpe alpha decay."""
    from ...main import get_data

    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    cfg = BacktestConfig(
        symbol=req.symbol, strategy=req.strategy, strategy_params=req.strategy_params,
        start=req.start, end=req.end, initial_capital=req.initial_capital,
        commission_pct=req.commission_pct, slippage_bps=req.slippage_bps,
        rf=req.rf, ann_factor=req.ann_factor,
    )
    try:
        return analytics.signal_diagnostics(df, cfg)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/backtest/kelly")
def api_kelly(req: BacktestRequest):
    """Kelly position sizer + risk of ruin (#23)."""
    from ...main import get_data

    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    cfg = BacktestConfig(
        symbol=req.symbol, strategy=req.strategy, strategy_params=req.strategy_params,
        start=req.start, end=req.end, initial_capital=req.initial_capital,
        commission_pct=req.commission_pct, slippage_bps=req.slippage_bps,
        rf=req.rf, ann_factor=req.ann_factor,
    )
    try:
        res = run_backtest(df, cfg)
        return analytics.kelly_sizing(res.trades)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/backtest/recovery")
def api_recovery(req: BacktestRequest):
    """Drawdown recovery distribution (#26): time-to-recover + current drawdown."""
    from ...main import get_data

    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    cfg = BacktestConfig(
        symbol=req.symbol, strategy=req.strategy, strategy_params=req.strategy_params,
        start=req.start, end=req.end, initial_capital=req.initial_capital,
        commission_pct=req.commission_pct, slippage_bps=req.slippage_bps,
        rf=req.rf, ann_factor=req.ann_factor,
    )
    try:
        return analytics.drawdown_recovery(df, cfg)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/backtest/curvefit")
def api_curvefit(req: TrainTestRequest):
    """Curve-fit diagnostics (#13): parameter surface flatness (PBSI-like),
    spike detection, trade leverage, and OOS train/test verdict."""
    from ...main import get_data

    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    cfg = BacktestConfig(
        symbol=req.symbol,
        strategy=req.strategy,
        strategy_params=req.strategy_params,
        start=req.start,
        end=req.end,
        initial_capital=req.initial_capital,
        commission_pct=req.commission_pct,
        slippage_bps=req.slippage_bps,
    )
    try:
        return analytics.curve_fit_diagnostics(
            df, cfg, req.param_key, req.values, primary=req.primary
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/backtest/traintest")
def api_traintest(req: TrainTestRequest):
    """Proper out-of-sample protocol: sweep on the train slice, hold-out test.
    Body {param_key, values, train_frac, primary, ...}; returns best_value,
    train_ranking, test_metrics, oos_ratio, stable and an overfit verdict."""
    from ...main import _record_user_experiment, get_data

    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    cfg = BacktestConfig(
        symbol=req.symbol,
        strategy=req.strategy,
        strategy_params=req.strategy_params,
        start=req.start,
        end=req.end,
        initial_capital=req.initial_capital,
        commission_pct=req.commission_pct,
        slippage_bps=req.slippage_bps,
    )
    try:
        result = analytics.train_test_protocol(
            df, cfg, req.param_key, req.values, primary=req.primary, train_frac=req.train_frac
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _record_user_experiment(
        "train_test",
        {"symbol": req.symbol, "strategy": req.strategy, "strategy_params": req.strategy_params},
        result,
    )
    return result


@router.post("/backtest/ml-signals")
def api_ml_signals(req: BacktestRequest):
    """Walk-forward ML signal (#11): coverage, long/short split, and the
    strategy's backtest — the numpy logistic model re-fit on past bars only."""
    from ...main import get_data

    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    cfg = BacktestConfig(
        symbol=req.symbol, strategy=req.strategy, strategy_params=req.strategy_params,
        start=req.start, end=req.end, initial_capital=req.initial_capital,
        commission_pct=req.commission_pct, slippage_bps=req.slippage_bps,
        rf=req.rf, ann_factor=req.ann_factor,
    )
    try:
        from ...engine.ml import FEATURE_NAMES

        res = run_backtest(df, cfg)
        sig = res.signals
        n = max(len(sig), 1)
        return {
            "symbol": cfg.symbol,
            "strategy": cfg.strategy,
            "features": FEATURE_NAMES,
            "metrics": res.metrics,
            "coverage": {
                "long_share": round(float((sig > 0).mean()), 4),
                "short_share": round(float((sig < 0).mean()), 4),
                "flat_share": round(float((sig == 0).mean()), 4),
                "n_active_days": int((sig.abs() > 0).sum()),
                "n_bars": int(n),
            },
            "note": "Model is a numpy logistic regression re-fit on a rolling window of PAST bars (no look-ahead).",
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/backtest/walkforward-refit")
def api_walkforward_refit(req: WalkForwardRefitRequest):
    """Refit on expanding training data and evaluate on consecutive holdouts.

    The initial fit uses train_frac of the bars. Holdouts use at least 20 bars.
    The summary reports requested, planned and completed holdout counts."""
    from ...main import _record_user_experiment, get_data

    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    cfg = BacktestConfig(
        symbol=req.symbol,
        strategy=req.strategy,
        strategy_params=req.strategy_params,
        start=req.start,
        end=req.end,
        initial_capital=req.initial_capital,
        commission_pct=req.commission_pct,
        slippage_bps=req.slippage_bps,
    )
    try:
        result = analytics.walk_forward_refit(
            df, cfg, req.param_key, req.values,
            n_windows=req.n_windows, train_frac=req.train_frac, primary=req.primary,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _record_user_experiment(
        "walk_forward_refit",
        {"symbol": req.symbol, "strategy": req.strategy, "param_key": req.param_key},
        result,
    )
    return result


@router.post("/backtest/walkforward-heatmap")
def api_walkforward_heatmap(req: WalkForwardHeatmapRequest):
    """Walk-forward × parameter heatmap (#70): Sharpe surface per window."""
    from ...main import get_data

    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    cfg = BacktestConfig(
        symbol=req.symbol,
        strategy=req.strategy,
        strategy_params=req.strategy_params,
        start=req.start,
        end=req.end,
        initial_capital=req.initial_capital,
        commission_pct=req.commission_pct,
        slippage_bps=req.slippage_bps,
    )
    try:
        return analytics.walk_forward_heatmap(
            df, cfg, req.param_key, req.values,
            n_windows=req.n_windows, primary=req.primary,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/backtest/significance")
def api_significance(req: SignificanceRequest):
    """Statistical significance toolkit (#14): Sharpe t-stat, bootstrap CI,
    deflated Sharpe, multiple-testing corrected p-values."""
    from ...main import get_data

    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    cfg = BacktestConfig(
        symbol=req.symbol, strategy=req.strategy, strategy_params=req.strategy_params,
        start=req.start, end=req.end, initial_capital=req.initial_capital,
        commission_pct=req.commission_pct, slippage_bps=req.slippage_bps,
        rf=req.rf, ann_factor=req.ann_factor,
    )
    try:
        res = run_backtest(df, cfg)
        return analytics.significance_toolkit(
            res.equity_curve["returns"], trades=res.trades,
            n_trials=req.n_trials, n_boot=req.n_boot, rf=req.rf, ann_factor=req.ann_factor,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/backtest/pbo")
def api_pbo(req: TrainTestRequest):
    """Backtest overfitting probability (#14), CSCV-lite over the param grid."""
    from ...main import get_data

    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    cfg = BacktestConfig(
        symbol=req.symbol,
        strategy=req.strategy,
        strategy_params=req.strategy_params,
        start=req.start,
        end=req.end,
        initial_capital=req.initial_capital,
        commission_pct=req.commission_pct,
        slippage_bps=req.slippage_bps,
    )
    try:
        return analytics.backtest_overfitting_probability(df, cfg, req.param_key, req.values)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/backtest/ensemble")
def api_ensemble(req: EnsembleRequest):
    """Multi-strategy ensemble combiner (#12): equal / inverse-vol / consensus."""
    from ...main import get_data

    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    cfg = BacktestConfig(
        symbol=req.symbol,
        strategy=req.strategies[0].get("strategy", "sma_cross"),
        strategy_params=req.strategies[0].get("strategy_params", {}),
        start=req.start,
        end=req.end,
        initial_capital=req.initial_capital,
        commission_pct=req.commission_pct,
        slippage_bps=req.slippage_bps,
        rf=req.rf,
        ann_factor=req.ann_factor,
    )
    try:
        return analytics.strategy_ensemble(df, cfg, req.strategies, method=req.method)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/backtest/stress")
def api_stress(req: StressTestRequest):
    """Scenario stress sliders (#25): vol/fee/slippage/crash what-if on a backtest."""
    from ...main import get_data

    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    cfg = BacktestConfig(
        symbol=req.symbol, strategy=req.strategy, strategy_params=req.strategy_params,
        start=req.start, end=req.end, initial_capital=req.initial_capital,
        commission_pct=req.commission_pct, slippage_bps=req.slippage_bps,
    )
    try:
        return analytics.stress_test(
            df, cfg,
            vol_multiplier=req.vol_multiplier,
            fee_multiplier=req.fee_multiplier,
            slippage_multiplier=req.slippage_multiplier,
            crash_pct=req.crash_pct,
            crash_days=req.crash_days,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/backtest/dividends")
def api_dividends(req: BacktestRequest):
    """Compare raw-price backtest equity with implied dividends held as cash."""
    from ...main import get_data

    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    cfg = BacktestConfig(
        symbol=req.symbol, strategy=req.strategy, strategy_params=req.strategy_params,
        start=req.start, end=req.end, initial_capital=req.initial_capital,
        commission=req.commission, commission_pct=req.commission_pct, slippage_bps=req.slippage_bps,
        sizing_mode=req.sizing_mode, sizing_params=req.sizing_params, risk_params=req.risk_params,
        execution=req.execution,
        rf=req.rf, ann_factor=req.ann_factor,
    )
    try:
        return analytics.dividend_analysis(df, cfg)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/backtest/regimes")
def api_regimes(req: RegimesRequest):
    """HMM regime detection (#53): Gaussian-HMM states over returns+vol with
    per-regime strategy performance and a state transition matrix."""
    from ...main import get_data

    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    cfg = BacktestConfig(
        symbol=req.symbol, strategy=req.strategy, strategy_params=req.strategy_params,
        start=req.start, end=req.end, initial_capital=req.initial_capital,
        commission_pct=req.commission_pct, slippage_bps=req.slippage_bps,
    )
    try:
        return analytics.hmm_regime_analysis(
            df, cfg, n_states=req.n_states, lookback=req.lookback
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/montecarlo")
def api_montecarlo(req: MonteCarloRequest):
    """Bootstrap Monte Carlo on the strategy's daily returns.
    Body {n_sims, horizon_days, initial_capital, ...}; returns terminal and
    drawdown percentiles, mean/median/std final equity, prob_profit and
    prob_loss_gt_20pct."""
    from ...main import get_data

    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    cfg = BacktestConfig(
        symbol=req.symbol,
        strategy=req.strategy,
        strategy_params=req.strategy_params,
        start=req.start,
        end=req.end,
        initial_capital=req.initial_capital,
    )
    res = run_backtest(df, cfg)
    rets = res.equity_curve["returns"]
    return analytics.monte_carlo(
        rets, n_sims=req.n_sims, horizon_days=req.horizon_days,
        initial_capital=req.initial_capital,
    )


@router.post("/retirement")
def api_retirement(req: RetirementRequest):
    """Retirement goal solver (#15): required return / DCA + bootstrap MC
    probability using the symbol's long-run return distribution."""
    from ...main import get_data

    df = get_data(req.symbol, req.start, req.end, auto_fetch=True)
    rets = df["Close"].pct_change().dropna()
    return analytics.retirement_solver(
        rets,
        goal_amount=req.goal_amount,
        years=req.years,
        initial_capital=req.initial_capital,
        monthly_contribution=req.monthly_contribution,
        n_sims=req.n_sims,
        target_annual_return=req.target_annual_return,
    )


@router.post("/screener")
def api_screen(req: ScreenerRequest):
    """Factor screen over cached symbols: momentum, trend, RSI, fundamentals.
    Body {symbols?, lookback}; returns {rows, count} with momentum (1m/3m/1y),
    volatility, 200-MA trend and fundamental factors from cached profiles."""
    from ...main import cache, load_universe_dfs

    syms = req.symbols or cache.cached_symbols()
    dfs = load_universe_dfs(syms, "2015-01-01", date.today().isoformat(), auto_fetch=False)
    fundamentals = {}
    try:
        from ...data.fetcher import get_profile
        from ...data.profile_cache import ProfileCache

        pc = ProfileCache()
        for sym in list(dfs.keys()):
            prof = pc.get(sym)
            if prof is None:
                try:
                    prof = get_profile(sym, with_fundamentals=True, with_sector=True)
                    if prof:
                        pc.set(sym, prof)
                except Exception:  # noqa: BLE001
                    prof = None
            if prof:
                fundamentals[sym] = prof
    except Exception as exc:  # noqa: BLE001
        log.warning("fundamentals enrichment failed: %s", exc)
    return run_screen(dfs, lookback=req.lookback, fundamentals=fundamentals)


@router.post("/compare")
def api_compare(req: CompareRequest):
    """Compare strategies over symbols: ranked rows, best combo and a matrix.
    Body {symbols, strategies?, primary, ...}; returns {strategies, symbols,
    rows, primary, best, matrix}."""
    from ...main import load_universe_dfs

    if not req.symbols:
        raise HTTPException(status_code=400, detail="Provide symbols.")
    dfs = load_universe_dfs(req.symbols, req.start, req.end, auto_fetch=True)
    if not dfs:
        raise HTTPException(status_code=404, detail="No data for the requested symbols.")
    base = BacktestConfig(
        symbol=req.symbols[0],
        strategy=(req.strategies or ["sma_cross"])[0],
        strategy_params={},
        start=req.start,
        end=req.end,
        initial_capital=req.initial_capital,
        commission_pct=req.commission_pct,
        slippage_bps=req.slippage_bps,
        sizing_mode=req.sizing_mode,
        sizing_params=req.sizing_params,
        risk_params=req.risk_params,
    )
    try:
        return run_compare(
            dfs, base, req.symbols, strategies=req.strategies or None, primary=req.primary
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
