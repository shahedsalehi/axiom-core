"""Data, backtests, robustness analytics and portfolios.

Split out of what was a single 63 KB ``tools.py`` (feature #96 follow-up). The
registry, the JSON schemas and dispatch live in :mod:`app.agent.tools._registry`;
this module holds only handlers, which is why it is scannable. Bodies are
unchanged, and ``tests/test_tools_split.py`` pins the registry against a
recorded baseline so a dropped or reordered tool fails the build.
"""

from __future__ import annotations

from datetime import timedelta

from ._base import BacktestConfig, PortfolioConfig, _as_list, _as_number_list, _build_cfg, _cache, _clean, _num, _first, _load, _load_dfs, build_diversified_basket, date, get_quotes, pd, prior_warnings_for, priors_enabled, run_backtest, run_portfolio, run_screen, run_symbol_compare


from ...engine import strategies


def t_available_symbols(params: dict) -> dict:
    rows = []
    warnings: list[dict] = []
    enabled = False
    try:
        enabled = bool(priors_enabled())
    except Exception:  # noqa: BLE001 - advisory gate must never fail the tool
        enabled = False
    for sym in _cache().cached_symbols():
        d = _cache().cached_dates(sym) or {}
        rows.append({"symbol": sym, "start": d.get("start"), "end": d.get("end"), "rows": d.get("rows")})
        if enabled:
            try:
                df = _cache().load(sym)
                warnings.extend(prior_warnings_for(sym, df))
            except Exception:  # noqa: BLE001 - one bad symbol must not sink the listing
                continue
    return {"symbols": rows, "warnings": warnings}


def t_strategy_catalog(params: dict) -> dict:
    cat = strategies.list_strategies()
    return {
        "strategies": [
            {
                "name": c["name"],
                "label": c["label"],
                "params": c["params_schema"],
            }
            for c in cat
        ]
    }


def t_backtest(params: dict) -> dict:
    cfg = _cfg = _build_cfg(params)
    df = _load(cfg.symbol, cfg.start, cfg.end)
    res = run_backtest(df, _cfg)
    m = res.metrics
    last = float(res.equity_curve["equity"].iloc[-1])
    try:
        pw = list(prior_warnings_for(cfg.symbol, df)) if priors_enabled() else []
    except Exception:  # noqa: BLE001 - advisory only
        pw = []
    return {
        "symbol": cfg.symbol,
        "strategy": cfg.strategy,
        "strategy_params": dict(cfg.strategy_params) if cfg.strategy_params else {},
        "period": {"start": cfg.start, "end": cfg.end, "bars": len(df)},
        "data_through": str(df.index[-1].date()),
        "data_coverage": _cache().describe_daily_window(cfg.symbol, df, cfg.start, cfg.end),
        "metrics": m,
        "final_equity": last,
        "num_trades": m.get("num_trades"),
        "benchmark_return": float(
            (res.equity_curve["benchmark"].iloc[-1] / cfg.initial_capital) - 1.0
        ),
        "prior_warnings": pw,
    }


def t_backtest_params(params: dict) -> dict:
    """List the tunable parameter schema for a strategy."""
    strat = strategies.get_strategy(str(_first(params, "strategy", default="sma_cross")))()
    return {"strategy": strat.name, "params_schema": strat.params_schema, "defaults": strat.default_params()}


def t_sweep(params: dict) -> dict:
    cfg = _build_cfg(params)
    param_key = str(_first(params, "param_key", default=""))
    values = _as_number_list(params.get("values"), [])
    primary = str(_first(params, "primary", default="sharpe"))
    if not param_key or not values:
        raise ValueError("'param_key' and 'values' (list of numbers) are required for a sweep.")
    from ... import analytics

    df = _load(cfg.symbol, cfg.start, cfg.end)
    out = _clean(
        analytics.parameter_sweep(
            df, cfg, param_key, values, primary=primary
        )
    )
    out.update(symbol=cfg.symbol, strategy=cfg.strategy, strategy_params=cfg.strategy_params,
               data_through=str(df.index[-1].date()))
    try:
        out["prior_warnings"] = list(prior_warnings_for(cfg.symbol, df)) if priors_enabled() else []
    except Exception:  # noqa: BLE001 - advisory only
        out["prior_warnings"] = []
    return out


def t_walkforward(params: dict) -> dict:
    cfg = _build_cfg(params)
    n_windows = int(_first(params, "n_windows", default=4))
    overlap = float(_first(params, "overlap", default=0.0))
    from ... import analytics

    df = _load(cfg.symbol, cfg.start, cfg.end)
    result = analytics.walk_forward(df, cfg, n_windows=n_windows, overlap=overlap)
    return _clean({
        **result, "symbol": cfg.symbol, "strategy": cfg.strategy,
        "strategy_params": dict(cfg.strategy_params or {}), "data_through": str(df.index[-1].date()),
    })


def t_traintest(params: dict) -> dict:
    cfg = _build_cfg(params)
    param_key = str(_first(params, "param_key"))
    values = _as_number_list(params.get("values"), [])
    primary = str(_first(params, "primary", default="sharpe"))
    train_frac = float(_first(params, "train_frac", default=0.6))
    if not param_key or not values:
        raise ValueError("'param_key' and 'values' (list) are required for train/test.")
    from ... import analytics

    df = _load(cfg.symbol, cfg.start, cfg.end)
    return _clean(
        analytics.train_test_protocol(
            df, cfg, param_key, values, train_frac=train_frac, primary=primary
        )
    )


def t_significance(params: dict) -> dict:
    """Statistical significance toolkit (#14) for a backtest + overfitting PBO."""
    cfg = _build_cfg(params)
    n_trials = int(_first(params, "n_trials", default=10))
    param_key = str(_first(params, "param_key", default=""))
    values = _as_number_list(params.get("values"), [])
    from ... import analytics

    df = _load(cfg.symbol, cfg.start, cfg.end)
    res = run_backtest(df, cfg)
    out = analytics.significance_toolkit(
        res.equity_curve["returns"], trades=res.trades,
        n_trials=n_trials, rf=cfg.rf, ann_factor=cfg.ann_factor,
    )
    out.update(symbol=cfg.symbol, strategy=cfg.strategy, strategy_params=cfg.strategy_params,
               data_through=str(df.index[-1].date()))
    if param_key and values:
        try:
            out["pbo"] = analytics.backtest_overfitting_probability(df, cfg, param_key, values)
        except ValueError as exc:
            out["pbo_error"] = str(exc)
    return _clean(out)


def t_ensemble(params: dict) -> dict:
    """Multi-strategy ensemble combiner (#12): equal / inverse-vol / consensus."""
    strategies = _as_list(params.get("strategies"))
    if len(strategies) < 2:
        raise ValueError("'strategies' (list of {strategy, strategy_params}) must have at least 2 members.")
    cfg = _build_cfg(params)
    method = str(_first(params, "method", default="inverse_vol"))
    from ... import analytics

    df = _load(cfg.symbol, cfg.start, cfg.end)
    return _clean(analytics.strategy_ensemble(df, cfg, strategies, method=method))


def t_regimes(params: dict) -> dict:
    """HMM regime detection (#53)."""
    cfg = _build_cfg(params)
    n_states = int(_first(params, "n_states", default=3))
    from ... import analytics

    df = _load(cfg.symbol, cfg.start, cfg.end)
    result = analytics.hmm_regime_analysis(df, cfg, n_states=n_states)
    return _clean({**result, "strategy_params": cfg.strategy_params})


def t_lint_report(params: dict) -> dict:
    """Tool-grounded claim linter (#73): given a report text + tool results,
    check every numeric claim against the numbers that actually appeared."""
    from ...agent.claimlinter import lint_report

    report = str(_first(params, "report", default=""))
    steps = _as_list(params.get("steps"), [])
    return _clean(lint_report(report, steps))


def t_rag_search(params: dict) -> dict:
    """Semantic memory retrieval (#51): find relevant learnings/journal/past
    session reports for a query."""
    from ...agent.rag import rag_search

    query = str(_first(params, "query", default=""))
    if not query:
        raise ValueError("'query' is required for a RAG search.")
    return _clean(
        rag_search(
            query,
            symbols=_as_list(params.get("symbols"), []),
            strategies=_as_list(params.get("strategies"), []),
            top_k=int(_first(params, "top_k", default=8)),
        )
    )


def t_montecarlo(params: dict) -> dict:
    cfg = _build_cfg(params)
    n_sims = int(_first(params, "n_sims", default=200))
    horizon = int(_first(params, "horizon_days", default=252))
    from ... import analytics

    df = _load(cfg.symbol, cfg.start, cfg.end)
    res = run_backtest(df, cfg)
    result = analytics.monte_carlo(
        res.equity_curve["returns"], n_sims=n_sims, horizon_days=horizon,
        initial_capital=cfg.initial_capital,
    )
    return {
        **result,
        "symbol": cfg.symbol,
        "strategy": cfg.strategy,
        "strategy_params": cfg.strategy_params,
        "terminal_return_percentiles": {
            key: value / cfg.initial_capital - 1 for key, value in result.get("terminal_percentiles", {}).items()
        },
    }


def t_portfolio(params: dict) -> dict:
    symbols = _as_list(params.get("symbols"))
    if not symbols:
        raise ValueError("'symbols' (list) is required for a portfolio backtest.")
    dfs = _load_dfs(symbols, str(_first(params, "start", default="2010-01-01")), str(_first(params, "end", default=date.today().isoformat())))
    if not dfs:
        raise ValueError("No cached data for the requested symbols.")
    cfg = PortfolioConfig(
        symbols=symbols,
        strategy=str(_first(params, "strategy", default="sma_cross")),
        strategy_params=dict(_first(params, "strategy_params", default={}) or {}),
        start=str(_first(params, "start", default="2010-01-01")),
        end=str(_first(params, "end", default=date.today().isoformat())),
        initial_capital=float(_first(params, "initial_capital", default=100_000)),
        weights=dict(_first(params, "weights", default={}) or {}),
        rebalance=str(_first(params, "rebalance", default="monthly")),
        commission_pct=float(_first(params, "commission_pct", default=0.0)),
        slippage_bps=float(_first(params, "slippage_bps", default=0.0)),
        sizing_mode=str(_first(params, "sizing_mode", default="fixed_fraction")),
        sizing_params=dict(_first(params, "sizing_params", default={}) or {}),
        risk_params=dict(_first(params, "risk_params", default={}) or {}),
    )
    return _clean(run_portfolio(dfs, cfg))


def t_correlation(params: dict) -> dict:
    symbols = _as_list(params.get("symbols"))
    if len(symbols) < 2:
        raise ValueError("Provide at least two symbols for correlation.")
    start = str(_first(params, "start", default="2015-01-01"))
    end = str(_first(params, "end", default=date.today().isoformat()))
    from ... import analytics

    rets = {}
    for sym in symbols:
        df = _cache().load(sym, start=start, end=end)
        if df is not None and not df.empty:
            rets[sym] = df["Close"].pct_change().dropna()
    if not rets:
        raise ValueError("No cached data for the requested symbols.")
    return _clean(analytics.compute_correlations(rets))


def t_screen(params: dict) -> dict:
    lookback = int(_first(params, "lookback", default=252))
    syms = _as_list(params.get("symbols"), None) or _cache().cached_symbols()
    dfs = _load_dfs(syms, "2015-01-01", date.today().isoformat(), auto_fetch=False)
    return _clean(run_screen(dfs, lookback=lookback))


def t_basket(params: dict) -> dict:
    count = int(_first(params, "count", default=5))
    lookback = int(_first(params, "lookback", default=252))
    momentum_window = int(_first(params, "momentum_window", default=252))
    syms = _as_list(params.get("symbols"), None) or _cache().cached_symbols()
    dfs = _load_dfs(syms, "2015-01-01", date.today().isoformat(), auto_fetch=False)
    return _clean(build_diversified_basket(dfs, n=count, lookback=lookback, momentum_window=momentum_window))


def t_compare(params: dict) -> dict:
    symbols = _as_list(params.get("symbols"))
    strategies = _as_list(params.get("strategies"))
    if not symbols:
        raise ValueError("Provide 'symbols' for the strategy comparison.")
    start = str(_first(params, "start", default="2010-01-01"))
    end = str(_first(params, "end", default=date.today().isoformat()))
    primary = str(_first(params, "primary", default="sharpe"))
    dfs = _load_dfs(symbols, start, end)
    if not dfs:
        raise ValueError("No data for the requested symbols.")
    base = BacktestConfig(
        symbol=symbols[0], strategy=(strategies or ["sma_cross"])[0], strategy_params={},
        start=start, end=end, initial_capital=float(_first(params, "initial_capital", default=100_000)),
        commission_pct=float(_first(params, "commission_pct", default=0.0)),
        slippage_bps=float(_first(params, "slippage_bps", default=0.0)),
    )
    return _clean(run_symbol_compare(dfs, base, symbols, strategies=strategies or None, primary=primary))


def t_quotes(params: dict) -> dict:
    symbols = _as_list(params.get("symbols"))
    if not symbols:
        raise ValueError("Provide 'symbols' to fetch live quotes.")
    return _clean(get_quotes(symbols))


def t_equity_curve(params: dict) -> dict:
    """Return a small (<=40 point) normalized equity curve for a backtest."""
    cfg = _build_cfg(params)
    df = _load(cfg.symbol, cfg.start, cfg.end)
    res = run_backtest(df, cfg)
    eq = res.equity_curve["equity"]
    n = min(40, len(eq))
    idx = pd.Series(range(len(eq))).iloc[:: max(1, len(eq) // n)].tolist()
    idx = sorted(set(idx)) or [0]
    points = []
    for i in idx:
        ts = eq.index[i]
        points.append({"date": str(ts.date()), "equity": round(float(eq.iloc[i]), 2)})
    return {"symbol": cfg.symbol, "strategy": cfg.strategy, "points": points[:40]}


# --------------------------------------------------------------------------
# Knowledge base tools (feature #25)
# --------------------------------------------------------------------------


def t_past_plans(params: dict) -> dict:
    """Past research plans + their outcomes (#6): list recent plans (optionally
    by symbol) with their trade ideas and, where available, the simulated
    open->close evaluation result (profit/loss)."""
    from ...agent.plan import plan_store

    try:
        symbol = str(_first(params, "symbol", default="")).upper()
        plans = plan_store().list(limit=20)
        out = []
        for p in plans:
            if symbol and symbol not in (p.get("symbol") or "").upper():
                continue
            d = plan_store().get(p["id"])
            out.append({
                "id": p["id"], "date": p["date"], "title": p["title"],
                "symbol": p.get("symbol", ""), "n_ideas": p.get("n_ideas"),
                "ideas": [{"symbol": i.get("symbol"), "side": i.get("side"),
                           "instrument": i.get("instrument"), "entry": i.get("entry"),
                           "stop": i.get("stop"), "target": i.get("target")} for i in (d.get("trade_plan") or [])],
                "latest_evaluation": p.get("latest_evaluation"),
            })
        return {"count": len(out), "plans": out}
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


def t_event_study(params: dict) -> dict:
    """Forward returns after historical opening gaps like the current one."""
    from ... import analytics

    symbol = str(_first(params, "symbol", default="")).strip().upper()
    if not symbol:
        raise ValueError("'symbol' is required")
    event_date = str(_first(params, "event_date", default="") or date.today().isoformat())[:10]
    lookback_years = float(_first(params, "lookback_years", default=10) or 10)
    start = (date.fromisoformat(event_date) - timedelta(days=int(365 * max(1.0, lookback_years)))).isoformat()
    df = _load(symbol, start, event_date, refresh=event_date >= date.today().isoformat())
    if df is None or df.empty:
        raise ValueError(f"No bars for '{symbol}'")

    gap_pct = _first(params, "gap_pct")
    source = "argument"
    if gap_pct is None:
        # Today's gap comes from the live quote; a historical event comes from its own bar.
        if event_date >= date.today().isoformat():
            try:
                from ...data.fetcher import get_quotes

                quote = (get_quotes([symbol]) or [{}])[0]
                prev = _num(quote.get("regular_market_previous_close")) or _num(quote.get("previous_close"))
                open_ = _num(quote.get("open"))
                if prev and open_:
                    gap_pct = open_ / prev - 1.0
                    source = "live_quote"
            except Exception:  # noqa: BLE001
                gap_pct = None
        if gap_pct is None:
            row = df[df.index <= pd.Timestamp(event_date)]
            if len(row) >= 2:
                gap_pct = float(row["Open"].iloc[-1] / row["Close"].iloc[-2] - 1.0)
                source = "bar"
    if gap_pct is None:
        raise ValueError("could not determine the event gap; pass gap_pct explicitly")
    gap_pct = float(gap_pct)
    threshold = _first(params, "threshold_pct")
    threshold = None if threshold is None else float(threshold)
    result = analytics.gap_event_study(
        df,
        gap_pct,
        threshold_pct=threshold,
    )
    result.update(
        {
            "symbol": symbol,
            "event_date": event_date,
            "gap_source": source,
            "data_through": str(df.index[-1].date()),
        }
    )
    if threshold is None and result.get("n", 0) < 5:
        # A -12% gap can have fewer than five analogs in ten years. Make the widened bucket
        # the primary result (so the model reports a real n) and keep the strict one beside it.
        try:
            strict = {
                "threshold_pct": result.get("threshold_pct"),
                "n": result.get("n"),
                "horizons": result.get("horizons"),
            }
            wide = analytics.gap_event_study(df, gap_pct, threshold_pct=gap_pct * 0.5)
            wide.update(
                {
                    "symbol": symbol,
                    "event_date": event_date,
                    "gap_source": source,
                    "data_through": str(df.index[-1].date()),
                    "strict": strict,
                    "wider_used": True,
                    "note": (
                        "The strict gap bucket had fewer than five completed analogs; the "
                        "horizons above use the widened threshold. Quote n and the Wilson "
                        "interval, and say the bucket was widened."
                    ),
                }
            )
            result = wide
        except Exception:  # noqa: BLE001
            pass
    return _clean(result)


def t_earnings_calendar(params: dict) -> dict:
    """Upcoming earnings dates for symbols (yfinance, free) — so trade ideas can
    avoid or explicitly trade earnings gaps (#17)."""
    from ...events import _clamp_days, calendar_as_of, non_company_symbols, upcoming_earnings_rows

    symbols = dict.fromkeys(str(value or "").strip().upper() for value in _as_list(params.get("symbols")))
    days = _clamp_days(_first(params, "days", default=30))
    as_of = calendar_as_of()
    excluded = non_company_symbols()
    out, status = {}, {}
    for sym in filter(None, symbols):
        if sym in excluded:
            status[sym] = "not_applicable"
            continue
        try:
            rows = upcoming_earnings_rows(sym, days, as_of=as_of)
        except Exception:  # noqa: BLE001 — preserve a distinct unavailable state per symbol
            status[sym] = "unavailable"
            continue
        status[sym] = "scheduled" if rows else "no_reported_dates"
        if rows:
            out[sym] = rows
    return {"count": len(out), "symbols": out, "status_by_symbol": status, "window_days": days,
            "as_of": as_of.isoformat(), "source": "yfinance earnings calendar"}


# --------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------
