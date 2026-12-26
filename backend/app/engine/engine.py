"""Core backtesting engine (event loop, daily bars).

Pipeline:
  1. Instantiate strategy, compute target signal series.
  2. For each bar (in chronological order):
       - mark-to-market equity
       - check risk kill-switch (max drawdown halt)
       - apply trade manager (stops / take profit)
       - compute target notional via sizer at the bar's close
       - fill the share delta at (price + slippage), pay commission
       - record trade open/close events
  3. Assemble equity curve, drawdown, benchmark curve, and metrics.

Notes on realism:
  - Signals computed with data up to and including the current close
    (i.e., same-bar execution at the close). A "shift by 1" mode is
    available via BacktestConfig.execution='next_open' for a stricter
    look-ahead-free execution.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from . import indicators as ta
from . import strategies as strat
from .risk import PositionSizer, TradeClock, TradeManager


@dataclass
class Trade:
    entry_date: str
    exit_date: str
    side: str  # 'LONG' | 'SHORT'
    size: float
    entry_price: float
    exit_price: float
    pnl: float
    pnl_pct: float
    duration_days: int
    exit_reason: str = "signal"


@dataclass
class BacktestConfig:
    symbol: str
    strategy: str
    strategy_params: dict[str, Any]
    start: str
    end: str
    initial_capital: float = 100_000.0
    commission: float = 0.0           # $ per share
    commission_pct: float = 0.0000     # fraction of notional (e.g. 0.001 = 10 bps)
    slippage_bps: float = 0.0          # 1.0 == 1 basis point
    sizing_mode: str = "fixed_fraction"
    sizing_params: dict[str, Any] = field(default_factory=dict)
    risk_params: dict[str, Any] = field(default_factory=dict)
    benchmark: str = "SPY"
    execution: str = "close"           # 'close' | 'next_open'
    rf: float = 0.0                    # risk-free rate (annual), used in Sharpe/Sortino (#28)
    ann_factor: float = 252.0          # bars per year — set 252 daily, 6552 for 15m, etc (#28)


@dataclass
class BacktestResult:
    symbol: str
    strategy: str
    equity_curve: pd.DataFrame
    trades: list[Trade]
    metrics: dict[str, Any]
    signals: pd.Series | None = None
    monthly: list[dict] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    yearly: list[dict] = field(default_factory=list)
    underwater: list[dict] = field(default_factory=list)
    regimes: list[dict] = field(default_factory=list)


def _execution_prices(df: pd.DataFrame, column: str, symbol: str) -> pd.Series:
    if column not in df:
        raise ValueError(f"{symbol} has no {column.lower()} price column for this backtest.")
    prices = pd.to_numeric(df[column], errors="coerce")
    invalid = prices.isna() | ~np.isfinite(prices) | (prices <= 0)
    if invalid.any():
        first = prices.index[invalid][0]
        raise ValueError(f"{symbol} has no valid {column.lower()} price at {first}.")
    return prices


def run_backtest(
    df: pd.DataFrame, cfg: BacktestConfig, *, benchmark_close: pd.Series | None = None
) -> BacktestResult:
    """Run on supplied bars, optionally comparing to independent daily closes."""
    if df is None or len(df) < 5:
        raise ValueError("Not enough data to backtest. Download data first.")

    close = _execution_prices(df, "Close", cfg.symbol)
    comparison = close
    if benchmark_close is not None:
        # Daily indexes carry provider-local session dates. Keep those dates even
        # when the two exchanges report in different timezones.
        sessions = df.index.tz_localize(None).normalize()
        benchmark_sessions = benchmark_close.index.tz_localize(None).normalize()
        if not benchmark_sessions.is_unique:
            raise ValueError(f"Benchmark {cfg.benchmark} contains duplicate session dates.")
        daily_closes = pd.Series(benchmark_close.to_numpy(), index=benchmark_sessions)
        comparison = pd.to_numeric(daily_closes.reindex(sessions), errors="coerce")
        invalid = ~np.isfinite(comparison) | (comparison <= 0)
        if invalid.any():
            first = sessions[invalid.to_numpy()][0].date()
            raise ValueError(f"Benchmark {cfg.benchmark} has no valid close for {first}.")
        comparison.index = df.index

    strategy = strat.get_strategy(cfg.strategy)(cfg.strategy_params)
    signal = strategy.generate_signals(df)
    signal = signal.reindex(df.index).fillna(0.0)

    atr = ta.atr(df, _atr_period(cfg))
    if cfg.execution == "next_open":
        # Decide on yesterday's close and fill at TODAY's open. Shifting the fill
        # price forward instead (Open.shift(-1)) marked equity with a price that
        # did not exist at that bar and dated every trade one bar early.
        exec_signal = signal.shift(1).fillna(0.0)
        act_price = _execution_prices(df, "Open", cfg.symbol)
        atr = atr.shift(1)
    else:
        exec_signal = signal
        act_price = close

    sizer = PositionSizer(
        {"mode": cfg.sizing_mode, **cfg.sizing_params}
    )
    clock = TradeClock(float(cfg.risk_params.get("max_drawdown_pct", 0.0)))
    manager = TradeManager(
        enabled=bool(cfg.risk_params.get("enabled", False)),
        stop_loss_pct=float(cfg.risk_params.get("stop_loss_pct", 0.0)),
        take_profit_pct=float(cfg.risk_params.get("take_profit_pct", 0.0)),
        trailing_stop_pct=float(cfg.risk_params.get("trailing_stop_pct", 0.0)),
        atr_stop_mult=float(cfg.risk_params.get("atr_stop_mult", 0.0)),
        time_exit_days=int(cfg.risk_params.get("time_exit_days", 0)),
        breakeven_r=float(cfg.risk_params.get("breakeven_r", 0.0)),
    )
    cooldown_bars = int(cfg.risk_params.get("cooldown_bars", 0))

    commission_pct = float(cfg.commission_pct)
    commission_per_share = float(cfg.commission)
    slippage = float(cfg.slippage_bps) / 10_000.0
    initial_capital = float(cfg.initial_capital)

    cash = initial_capital
    position_shares = 0.0
    entry_price: float | None = None
    entry_date: str | None = None
    entry_side: str | None = None
    cooldown_remaining = 0
    # Average-cost bookkeeping for the open leg. A trade record must reconcile
    # with the equity curve even when a strategy scales in/out, so realized P&L
    # from partial reductions is accumulated here.
    leg_shares = 0.0
    leg_vwap = 0.0
    leg_cost = 0.0
    leg_realized = 0.0
    leg_added = 0.0

    n = len(df)
    equity_arr = np.zeros(n)
    pos_arr = np.zeros(n)
    peak_arr = np.zeros(n)
    peak = initial_capital

    trades: list[Trade] = []
    logs: list[str] = []

    for i in range(n):
        ts = df.index[i]
        px = float(act_price.iloc[i])
        mark = float(close.iloc[i])
        # In next-open mode, the current close is unknown when making the fill.
        equity = cash + position_shares * px

        # kill-switch (with post-halt cooldown so we don't re-enter immediately)
        halted = clock.on_equity(equity)
        if halted:
            raw = 0.0
            if cooldown_bars > 0:
                cooldown_remaining = cooldown_bars
        else:
            raw = float(exec_signal.iloc[i])
            if cooldown_remaining > 0:
                cooldown_remaining -= 1
                if cooldown_remaining > 0:
                    raw = 0.0

        # stops (volatility-aware, time-based, breakeven, trailing)
        atr_i = float(atr.iloc[i]) if not pd.isna(atr.iloc[i]) else None
        days_held = 0
        if entry_date:
            try:
                days_held = int((ts - pd.Timestamp(entry_date)).days)
            except Exception:  # noqa: BLE001
                days_held = 0
        adj, force_exit = manager.evaluate(raw, entry_price, px, position_shares, atr=atr_i, days_held=days_held)
        if force_exit:
            adj = 0.0

        target_notional = sizer.target_exposure(adj, equity, px, atr_i)
        target_shares = target_notional / px if px else 0.0

        delta = target_shares - position_shares
        if abs(delta) > 1e-9:
            sign_d = 1.0 if delta > 0 else -1.0
            fill = px * (1.0 + slippage * sign_d)
            cost = (
                abs(delta) * commission_per_share
                + abs(delta) * fill * commission_pct
            )
            cash -= delta * fill + cost

            old_sign = _sign(position_shares)
            new_sign = _sign(target_shares)
            opening = old_sign == 0 and new_sign != 0
            closing = old_sign != 0 and new_sign == 0
            flipping = old_sign != 0 and new_sign != 0 and old_sign != new_sign
            adding = (
                old_sign != 0
                and new_sign == old_sign
                and abs(target_shares) > abs(position_shares)
            )

            if opening:
                leg_shares = abs(target_shares)
                leg_vwap = fill
                leg_cost = cost
                leg_realized = 0.0
                leg_added = abs(target_shares)
                entry_price = fill
                entry_date = ts.strftime("%Y-%m-%d")
                entry_side = "LONG" if target_shares > 0 else "SHORT"
                logs.append(
                    f"{entry_date} OPEN {entry_side} {abs(target_shares):.4f} @ {fill:.2f}"
                )
            elif adding:
                added = abs(delta)
                leg_vwap = (leg_vwap * leg_shares + fill * added) / (leg_shares + added)
                leg_shares += added
                leg_added += added
                leg_cost += cost
                entry_price = leg_vwap
                logs.append(
                    f"{ts.strftime('%Y-%m-%d')} ADD {entry_side or ''} {added:.4f} @ {fill:.2f}"
                )
            else:
                # Reducing, closing, or flipping. Realized P&L is marked against
                # the leg's VWAP; on a flip the fill's cost is split between the
                # closing and opening sides.
                if flipping:
                    close_shares = abs(position_shares)
                    cost_close = cost * (close_shares / abs(delta)) if abs(delta) > 1e-9 else 0.0
                    cost_open = cost - cost_close
                else:
                    close_shares = abs(delta)
                    cost_close = cost
                    cost_open = 0.0
                leg_realized += old_sign * (fill - leg_vwap) * close_shares
                leg_cost += cost_close
                leg_shares = max(0.0, leg_shares - close_shares)

                if closing or flipping:
                    trades.append(
                        _make_trade(
                            entry_date or ts.strftime("%Y-%m-%d"),
                            ts.strftime("%Y-%m-%d"),
                            entry_side or ("LONG" if old_sign > 0 else "SHORT"),
                            leg_added,
                            leg_vwap,
                            fill,
                            leg_realized - leg_cost,
                        )
                    )
                    trades[-1].exit_reason = getattr(manager, "reason", "signal")
                    logs.append(
                        f"{ts.strftime('%Y-%m-%d')} CLOSE {entry_side or ''} {close_shares:.4f} @ {fill:.2f}"
                    )
                    entry_price = None
                    entry_date = None
                    entry_side = None
                    if flipping:
                        entry_price = fill
                        entry_date = ts.strftime("%Y-%m-%d")
                        entry_side = "LONG" if target_shares > 0 else "SHORT"
                        leg_shares = abs(target_shares)
                        leg_vwap = fill
                        leg_cost = cost_open
                        leg_realized = 0.0
                        leg_added = abs(target_shares)
                        logs.append(
                            f"{entry_date} OPEN {entry_side} {abs(target_shares):.4f} @ {fill:.2f}"
                        )
                else:
                    logs.append(
                        f"{ts.strftime('%Y-%m-%d')} REDUCE {entry_side or ''} {close_shares:.4f} @ {fill:.2f}"
                    )

            position_shares = target_shares

        equity = cash + position_shares * mark
        peak = max(peak, equity)
        equity_arr[i] = equity
        pos_arr[i] = position_shares
        peak_arr[i] = peak

    # close any position still open at the end of the test window
    if abs(position_shares) > 1e-9:
        last_ts = df.index[-1]
        last_px = float(close.iloc[-1])
        old_sign = _sign(position_shares)
        pnl = leg_realized + old_sign * (last_px - leg_vwap) * leg_shares - leg_cost
        trades.append(
            _make_trade(
                entry_date or last_ts.strftime("%Y-%m-%d"),
                last_ts.strftime("%Y-%m-%d"),
                entry_side or ("LONG" if position_shares > 0 else "SHORT"),
                leg_added,
                leg_vwap or last_px,
                last_px,
                pnl,
            )
        )
        trades[-1].exit_reason = "end_of_test"
        logs.append(
            f"{last_ts.strftime('%Y-%m-%d')} CLOSE {entry_side or 'LONG'} {abs(position_shares):.4f} @ {last_px:.2f} (end of test)"
        )

    # ---- assemble results ----
    eq_df = pd.DataFrame({"equity": equity_arr, "position": pos_arr}, index=df.index)
    eq_df["returns"] = eq_df["equity"].pct_change().fillna(0.0)
    eq_df["benchmark"] = comparison / comparison.iloc[0] * initial_capital
    eq_df["drawdown"] = eq_df["equity"] / eq_df["equity"].cummax() - 1.0
    eq_df["exposure"] = (eq_df["position"] * close / eq_df["equity"].replace(0, np.nan)).fillna(0.0).clip(-1, 1)

    metrics = compute_metrics(eq_df, trades, initial_capital, rf=cfg.rf, ann_factor=cfg.ann_factor)

    return BacktestResult(
        symbol=cfg.symbol,
        strategy=cfg.strategy,
        equity_curve=eq_df,
        trades=trades,
        metrics=metrics,
        signals=signal,
        monthly=monthly_returns_matrix(eq_df),
        yearly=yearly_returns(eq_df, initial_capital),
        underwater=underwater_periods(eq_df),
        regimes=regime_breakdown(eq_df),
        log=logs,
    )


def compute_metrics(eq_df: pd.DataFrame, trades: list[Trade], initial_capital: float,
                    rf: float = 0.0, ann_factor: float = 252.0) -> dict[str, Any]:
    """Compute a full set of trading-desk style performance metrics."""
    if initial_capital <= 0:
        raise ValueError("initial_capital must be > 0.")
    equity = eq_df["equity"]
    rets = eq_df["returns"]
    bench_returns = eq_df["benchmark"].pct_change().fillna(0.0)
    years = (equity.index[-1] - equity.index[0]).days / 365.25

    total_return = equity.iloc[-1] / initial_capital - 1.0
    if years > 0:
        cagr = (equity.iloc[-1] / initial_capital) ** (1 / years) - 1.0
    else:
        cagr = 0.0

    vol = rets.std() * math.sqrt(ann_factor) if len(rets) > 1 else 0.0

    excess = rets - rf / ann_factor
    sharpe = (
        (excess.mean() / rets.std() * math.sqrt(ann_factor))
        if rets.std() > 0
        else 0.0
    )
    downside = rets[rets < 0].std()
    sortino = (
        (excess.mean() / downside * math.sqrt(ann_factor)) if downside and downside > 0 else 0.0
    )

    dd = eq_df["drawdown"]
    max_dd = dd.min() if len(dd) else 0.0

    # Calmar
    calmar = cagr / abs(max_dd) if max_dd < 0 else 0.0

    # win rate & profit factor from trades
    pnls = [t.pnl for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    win_rate = len(wins) / len(pnls) if pnls else 0.0
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    profit_factor = (
        gross_profit / gross_loss
        if gross_loss > 0
        else (None if gross_profit > 0 else 0.0)
    )

    # beta & alpha vs benchmark
    if len(rets) > 1 and bench_returns.std() > 0:
        cov = np.cov(rets, bench_returns)[0][1]
        beta = cov / bench_returns.var()
        alpha_annual = (rets.mean() - beta * bench_returns.mean()) * ann_factor
    else:
        beta = 0.0
        alpha_annual = 0.0

    # benchmark-relative metrics (#66): active return, info ratio, up/down capture
    active = rets - bench_returns
    tracking_error = float(active.std() * math.sqrt(ann_factor)) if len(active) > 1 else 0.0
    ann_strat = float(rets.mean() * ann_factor) if len(rets) else 0.0
    ann_bench = float(bench_returns.mean() * ann_factor) if len(bench_returns) else 0.0
    information_ratio = float((ann_strat - ann_bench) / tracking_error) if tracking_error > 0 else 0.0
    up_mask = bench_returns > 0
    down_mask = bench_returns < 0
    bench_up = float(bench_returns[up_mask].mean()) if up_mask.any() else 0.0
    bench_down = float(bench_returns[down_mask].mean()) if down_mask.any() else 0.0
    strat_up = float(rets[up_mask].mean()) if up_mask.any() else 0.0
    strat_down = float(rets[down_mask].mean()) if down_mask.any() else 0.0
    up_capture = float(strat_up / bench_up) if bench_up != 0 else None
    down_capture = float(strat_down / bench_down) if bench_down != 0 else None

    # max drawdown duration
    dd_series = eq_df["drawdown"]
    underwater = (dd_series < 0)
    max_dd_days = 0
    current = 0
    for u in underwater:
        if u:
            current += 1
            max_dd_days = max(max_dd_days, current)
        else:
            current = 0

    # monthly returns table. The first month is measured against the starting
    # capital, not dropped: ``pct_change().fillna(0)`` invented a 0% first month,
    # so a strategy that lost money every month still reported best_month == 0.
    eq_monthly = eq_df["equity"].resample("ME").last()
    monthly = eq_monthly.pct_change()
    if len(monthly):
        monthly.iloc[0] = float(eq_monthly.iloc[0]) / initial_capital - 1.0
    monthly = monthly.fillna(0.0)
    best_month = monthly.max() if len(monthly) else 0.0
    worst_month = monthly.min() if len(monthly) else 0.0

    avg_win = sum(wins) / len(wins) if wins else 0.0
    avg_loss = sum(losses) / len(losses) if losses else 0.0

    # exposure / time in market
    exposure_mean = eq_df["exposure"].abs().mean() if "exposure" in eq_df else 0.0

    # ---- advanced risk metrics ----
    daily = rets.values
    lvl = 0.95
    var95 = 0.0
    cvar95 = 0.0
    # Tail risk is measured on days the book was exposed. Including flat days as
    # zeros pushed the 5th percentile to exactly 0.0 for any occasionally-flat
    # strategy, reporting no tail risk at all.
    if "exposure" in eq_df and len(eq_df) == len(daily):
        active = daily[np.abs(eq_df["exposure"].to_numpy(dtype=float)) > 1e-9]
        sample = active if active.size > 5 else daily
    else:
        sample = daily
    if len(sample) > 5:
        var95 = float(np.percentile(sample, (1 - lvl) * 100))
        var_sel = sample[sample <= var95]
        cvar95 = float(var_sel.mean()) if var_sel.size else float(var95)

    # expectancy & payoff ratio
    expectancy = 0.0
    if trades:
        expectancy = float(win_rate * avg_win + (1 - win_rate) * avg_loss)
    payoff_ratio = float(avg_win / abs(avg_loss)) if avg_loss != 0 and avg_win != 0 else 0.0

    # ulcer index
    ui = 0.0
    if len(dd) > 0:
        ui = float(np.sqrt((dd ** 2).mean()))

    skew = float(rets.skew()) if len(rets) > 2 else 0.0
    kurt = float(rets.kurt()) if len(rets) > 2 else 0.0

    # RoMaD (return on max drawdown) is CAGR / |max drawdown| (identical to
    # Calmar; the previous implementation divided by downside deviation, i.e. it
    # was a second Sortino).
    romad = cagr / abs(max_dd) if max_dd < 0 else 0.0

    # avg holding period
    avg_hold = float(np.mean([t.duration_days for t in trades])) if trades else 0.0

    metrics = {
        "total_return": float(total_return),
        "cagr": float(cagr),
        "annual_vol": float(vol),
        "sharpe": float(sharpe),
        "sortino": float(sortino),
        "calmar": float(calmar),
        "max_drawdown": float(max_dd),
        "max_drawdown_days": int(max_dd_days),
        "win_rate": float(win_rate),
        "profit_factor": float(profit_factor) if profit_factor is not None else None,
        "avg_win": float(avg_win),
        "avg_loss": float(avg_loss),
        "num_trades": int(len(trades)),
        "beta": float(beta),
        "alpha": float(alpha_annual),
        "best_month": float(best_month),
        "worst_month": float(worst_month),
        "avg_exposure": float(exposure_mean),
        "var_95": float(var95),
        "cvar_95": float(cvar95),
        "expectancy": float(expectancy),
        "payoff_ratio": float(payoff_ratio),
        "ulcer_index": float(ui),
        "skew": float(skew),
        "kurtosis": float(kurt),
        "romad": float(romad),
        "avg_hold_days": float(avg_hold),
        "final_equity": float(equity.iloc[-1]) if len(equity) else float(initial_capital),
        "years": float(years),
        "information_ratio": float(information_ratio),
        "tracking_error": float(tracking_error),
        "ann_benchmark_return": float(ann_bench),
        "up_capture": up_capture,
        "down_capture": down_capture,
    }
    return _json_safe(metrics)


def _json_safe(d: dict) -> dict:
    """Convert any NaN/Inf floats to JSON-safe values."""
    out = {}
    for k, v in d.items():
        if isinstance(v, float):
            if v != v or v in (float("inf"), float("-inf")):
                out[k] = None
            else:
                out[k] = v
        else:
            out[k] = v
    return out


def monthly_returns_matrix(eq_df: pd.DataFrame | None) -> list[dict]:
    """Build a table of monthly returns keyed by year and month for heatmaps."""
    if eq_df is None or len(eq_df) < 2:
        return []
    eq = eq_df["equity"]
    monthly = eq.resample("ME").last().pct_change().dropna()
    out = []
    for ts, v in monthly.items():
        out.append({"date": ts.strftime("%Y-%m"), "year": ts.year, "month": ts.month, "r": float(v)})
    return out


def yearly_returns(eq_df: pd.DataFrame | None, initial_capital: float) -> list[dict]:
    """Per-calendar-year strategy vs benchmark returns."""
    if eq_df is None or len(eq_df) < 2:
        return []
    eq = eq_df["equity"]
    bench = eq_df["benchmark"]
    yearly = eq.resample("YE").last()
    bench_yearly = bench.resample("YE").last()
    out = []
    prev = initial_capital
    bench_prev = float(bench.iloc[0]) if len(bench) else initial_capital
    for ts in yearly.index:
        end_eq = float(yearly.at[ts]) if ts in yearly.index else prev
        bench_end = float(bench_yearly.at[ts]) if ts in bench_yearly.index else bench_prev
        out.append(
            {
                "year": ts.year,
                "return": float(end_eq / prev - 1.0) if prev else 0.0,
                "benchmark": float(bench_end / bench_prev - 1.0) if bench_prev else 0.0,
            }
        )
        prev, bench_prev = (end_eq, bench_end)
    return out


def underwater_periods(eq_df: pd.DataFrame | None) -> list[dict]:
    """Enumerate contiguous drawdown episodes and their recovery."""
    if eq_df is None or len(eq_df) < 2:
        return []
    dd = eq_df["drawdown"]
    episodes = []
    start: pd.Timestamp | None = None
    peak_seen = 0.0
    min_dd = 0.0
    for ts in dd.index:
        v = float(dd.at[ts])
        if v < 0:
            if start is None:
                start = ts
                peak_seen = float(eq_df["equity"].at[ts])
            min_dd = min(min_dd, v)
        elif start is not None:
            episodes.append(
                {
                    "start": str(start.date()),
                    "end": str(ts.date()),
                    "max_dd": round(min_dd, 5),
                    "depth_peak": round(peak_seen, 2),
                    "days": int((ts - start).days),
                }
            )
            start = None
            min_dd = 0.0
    if start is not None:
        episodes.append(
            {
                "start": str(start.date()),
                "end": None,
                "max_dd": round(min_dd, 5),
                "depth_peak": round(peak_seen, 2),
                "days": int((eq_df.index[-1] - start).days) + 1,
            }
        )
    return episodes


def regime_breakdown(eq_df: pd.DataFrame | None) -> list[dict]:
    """Trending vs ranging / up vs down / vol high vs low regime attribution."""
    if eq_df is None or len(eq_df) < 60:
        return []
    rets = eq_df["returns"]
    equity = eq_df["equity"]
    vol20 = rets.rolling(20).std() * math.sqrt(252)
    ma50 = equity.rolling(50).mean()
    ma200 = equity.rolling(200).mean()
    vol_median = float(vol20.median()) if vol20.notna().any() else 0.0

    # Vectorized regime labels. NaN float comparisons yield False, matching the
    # previous per-row `.at[]` loop's notna() guards exactly.
    in_trend = ma50 > ma200
    above_50 = equity >= ma50
    vol_eff = vol20.fillna(vol_median)
    idx = eq_df.index
    label = (
        pd.Series(np.where(above_50, "up", "down"), index=idx)
        + "/"
        + pd.Series(np.where(in_trend, "trend", "range"), index=idx)
        + "/"
        + pd.Series(np.where(vol_eff > vol_median, "hv", "lv"), index=idx)
    )

    valid = rets.notna()
    total = int(valid.sum())
    if total == 0:
        return []

    out = []
    for name, vals in rets[valid].groupby(label[valid]):
        arr = vals.to_numpy()
        out.append(
            {
                "regime": name,
                "n_days": int(len(vals)),
                "share": round(len(vals) / total, 4),
                "avg_daily": round(float(arr.mean()), 6),
                "vol_ann": round(float(arr.std() * math.sqrt(252)), 4),
            }
        )
    out.sort(key=lambda r: r["n_days"], reverse=True)
    return out


def _atr_period(cfg: BacktestConfig) -> int:
    return int(cfg.sizing_params.get("atr_period", cfg.risk_params.get("atr_period", 14)))


def _make_trade(
    entry_date: str,
    exit_date: str,
    side: str,
    size: float,
    ep: float,
    xp: float,
    realized: float | None = None,
) -> Trade:
    # ``realized`` is the leg's actual cash P&L (average-cost VWAP, every partial
    # reduction, every commission). Recomputing ``(xp - ep) * size`` here made the
    # trade log disagree with the equity curve for any scaled position.
    pnl = float(realized) if realized is not None else (
        (xp - ep) * size if side == "LONG" else (ep - xp) * size
    )
    pct = (xp - ep) / ep if side == "LONG" else (ep - xp) / ep
    days = 0
    try:
        d0 = pd.Timestamp(entry_date)
        d1 = pd.Timestamp(exit_date)
        days = (d1 - d0).days
    except Exception:  # noqa: BLE001
        days = 0
    return Trade(
        entry_date=entry_date,
        exit_date=exit_date,
        side=side,
        size=abs(size),
        entry_price=ep,
        exit_price=xp,
        pnl=pnl,
        pnl_pct=pct,
        duration_days=days,
        exit_reason="signal",
    )


def _sign(x: float) -> float:
    return 1.0 if x > 0 else -1.0 if x < 0 else 0.0
