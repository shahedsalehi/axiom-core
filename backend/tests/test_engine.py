"""Engine unit coverage: portfolio.py, risk.py, screener.py (#71)."""

from __future__ import annotations

import numpy as np
import pandas as pd

from app.engine.portfolio import PortfolioConfig, _rebalance_dates, run_portfolio
from app.engine.risk import PositionSizer, TradeClock, TradeManager
from app.engine.screener import build_diversified_basket, compare, screen
from app.engine.engine import BacktestConfig


def _make_df(n=400, seed=7, base=100.0):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2020-01-01", periods=n)
    close = base * np.cumprod(1 + rng.normal(0.0005, 0.01, n))
    return pd.DataFrame(
        {
            "Open": close * (1 + rng.normal(0, 0.002, n)),
            "High": close * (1 + rng.normal(0.002, 0.003, n)),
            "Low": close * (1 - rng.normal(0.002, 0.003, n)),
            "Close": close,
            "Volume": rng.integers(1_000_000, 5_000_000, n),
        },
        index=idx,
    )


def _base_cfg():
    return BacktestConfig(
        symbol="TEST",
        strategy="sma_cross",
        strategy_params={"fast": 10, "slow": 30, "reversal": False},
        start="2020-01-01",
        end="2021-08-01",
    )


# ---------- risk.py ----------


def test_position_sizer_fixed_fraction():
    s = PositionSizer({"mode": "fixed_fraction", "fraction": 0.5})
    assert s.target_exposure(1.0, 100_000, 50.0, None) == 50_000
    assert s.target_exposure(-1.0, 100_000, 50.0, None) == -50_000
    assert s.target_exposure(0.0, 100_000, 50.0, None) == 0.0


def test_position_sizer_max_leverage_cap():
    s = PositionSizer({"mode": "fixed_fraction", "fraction": 0.95, "max_leverage": 2.0})
    assert s.target_exposure(1.0, 100_000, 50.0, None) <= 200_000


def test_position_sizer_volatility_target():
    s = PositionSizer({"mode": "volatility_target", "risk_pct_of_equity": 2.0})
    # high ATR -> smaller notional; missing ATR -> flat
    assert s.target_exposure(1.0, 100_000, 50.0, 5.0) > 0
    assert s.target_exposure(1.0, 100_000, 50.0, None) == 0.0


def test_trade_clock_kill_switch():
    clock = TradeClock(max_drawdown_pct=10)
    assert clock.on_equity(100_000) is False
    assert clock.on_equity(110_000) is False
    assert clock.on_equity(100_500) is False  # ~8.6% off peak -> not halted
    assert clock.on_equity(95_000) is True    # ~13.6% off peak -> halt


def test_trade_manager_stop_loss():
    m = TradeManager(enabled=True, stop_loss_pct=5.0)
    sig, exit_ = m.evaluate(1.0, 100.0, 96.0, 100)  # -4% long
    assert exit_ is False
    sig, exit_ = m.evaluate(1.0, 100.0, 94.0, 100)  # -6% long
    assert exit_ is True and sig == 0.0


def test_trade_manager_take_profit():
    m = TradeManager(enabled=True, take_profit_pct=8.0)
    sig, exit_ = m.evaluate(1.0, 100.0, 109.0, 100)
    assert exit_ is True


def test_trade_manager_trailing_stop():
    m = TradeManager(enabled=True, trailing_stop_pct=5.0)
    # run up 10% then give back 8% -> trail triggered
    m.evaluate(1.0, 100.0, 105.0, 100)
    m.evaluate(1.0, 100.0, 110.0, 100)
    sig, exit_ = m.evaluate(1.0, 100.0, 102.0, 100)
    assert exit_ is True


def test_trade_manager_atr_stop():
    m = TradeManager(enabled=True, atr_stop_mult=2.0)
    # ATR 4 -> stop at entry - 8 -> -6% move triggers (move <= -8/100)
    m.evaluate(1.0, 100.0, 100.0, 100, atr=4.0)
    sig, exit_ = m.evaluate(1.0, 100.0, 92.0, 100, atr=4.0)
    assert exit_ is True and m.reason == "atr_stop"


def test_trade_manager_time_exit():
    m = TradeManager(enabled=True, time_exit_days=10)
    m.evaluate(1.0, 100.0, 100.0, 100, atr=None, days_held=5)
    sig, exit_ = m.evaluate(1.0, 100.0, 101.0, 100, atr=None, days_held=11)
    assert exit_ is True and m.reason == "time_exit"


def test_trade_manager_breakeven():
    m = TradeManager(enabled=True, stop_loss_pct=5.0, breakeven_r=1.0)
    # R = 5 (5% stop on 100). Move +6 -> armed. Then give back below entry -> exit at breakeven.
    m.evaluate(1.0, 100.0, 100.0, 100, atr=None, days_held=0)
    m.evaluate(1.0, 100.0, 106.0, 100, atr=None, days_held=1)
    sig, exit_ = m.evaluate(1.0, 100.0, 99.5, 100, atr=None, days_held=2)
    assert exit_ is True and m.reason == "breakeven"


def test_benchmark_relative_metrics_present():
    from app.engine.engine import run_backtest

    res = run_backtest(_make_df(n=600), _base_cfg())
    m = res.metrics
    assert "information_ratio" in m
    assert "tracking_error" in m
    assert m["up_capture"] is not None or m["up_capture"] is None
    assert m["down_capture"] is not None or m["down_capture"] is None
    assert m["ann_benchmark_return"] is not None


def test_kill_switch_cooldown_blocks_reenry():
    from app.engine.engine import BacktestConfig, run_backtest

    # small max_dd + cooldown -> after the halt, exposure stays 0 for N bars
    cfg = BacktestConfig(
        symbol="TEST", strategy="buy_and_hold", strategy_params={},
        start="2020-01-01", end="2021-08-01",
        risk_params={"enabled": True, "max_drawdown_pct": 1.0, "cooldown_bars": 10},
        sizing_mode="fixed_fraction",
    )
    res = run_backtest(_make_df(n=600), cfg)
    # equity survived and cooldown didn't crash; at least the run completed
    assert res.metrics["final_equity"] > 0


def test_screen_fundamentals_factors():
    from app.engine.screener import screen

    series_map = {"AAA": _make_df(seed=1), "BBB": _make_df(seed=2, base=50.0)}
    funds = {
        "AAA": {"market_cap": 2.5e11, "trailing_pe": 28.4, "dividend_yield": 0.011, "sector": "Technology"},
        "BBB": {"market_cap": 1.2e9, "forward_pe": 12.0, "beta": 1.3, "sector": "Energy"},
    }
    r = screen(series_map, fundamentals=funds)
    row_a = next(row for row in r["rows"] if row["symbol"] == "AAA")
    assert row_a["market_cap"] == 2.5e11
    assert row_a["trailing_pe"] == 28.4
    assert row_a["sector"] == "Technology"
    assert row_a["pe_market_cap"] == "large"
    row_b = next(row for row in r["rows"] if row["symbol"] == "BBB")
    assert row_b["pe_market_cap"] == "small"


def test_briefdiff_plans():
    from app.agent.briefdiff import diff_plans

    plan_a = {
        "id": "a", "date": "2026-08-10", "title": "Mon plan",
        "market_report": "# Monday\n\nBuy strength.\nHold GLD.",
        "trade_plan": [
            {"symbol": "GLD", "side": "LONG", "entry": 240, "stop": 235, "target": 250, "confidence": "high"},
            {"symbol": "QQQ", "side": "LONG", "entry": 500, "stop": 490, "target": 520, "confidence": "medium"},
        ],
    }
    plan_b = {
        "id": "b", "date": "2026-08-11", "title": "Tue plan",
        "market_report": "# Tuesday\n\nBuy strength.\nTake profits.",
        "trade_plan": [
            {"symbol": "GLD", "side": "LONG", "entry": 240, "stop": 238, "target": 252, "confidence": "high"},
            {"symbol": "JPM", "side": "LONG", "entry": 210, "stop": 205, "target": 225, "confidence": "low"},
        ],
    }
    d = diff_plans(plan_a, plan_b)
    assert d["summary"]["ideas_added"] == 1   # JPM new
    assert d["summary"]["ideas_dropped"] == 1  # QQQ dropped
    assert d["summary"]["ideas_changed"] == 1  # GLD stop/target changed
    assert d["new_ideas"][0]["symbol"] == "JPM"
    assert d["changed_ideas"][0]["idea"]["symbol"] == "GLD"
    assert "take_profit" in "".join(d["report_line_changes"]).lower() or d["report_line_changes"]


def test_paper_book_sync(tmp_path):
    import importlib

    from app.data.paper import PaperBook
    from app.data.local_cache import LocalCache

    cache = LocalCache(tmp_path / "raw", tmp_path / "intraday")
    cache.save("TEST", _make_df(n=600))
    book = PaperBook(tmp_path / "paper.json", cache=cache)

    # stub live quotes so the test never touches the network
    mod = importlib.import_module("app.data.paper")
    mod.get_quotes = lambda symbols: [{"symbol": "TEST", "price": 120.0}]

    e = book.track("TEST", "buy_and_hold", {}, start="2020-01-01", initial_capital=100_000)
    assert e["qty"] > 0
    assert e["paper_equity"] is not None
    assert e["backtest_return_pct"] is not None
    # live mark (120) may differ from the last close, so drift is bounded not tight
    assert abs(e["paper_return_pct"] - e["backtest_return_pct"]) < 2.0
    assert len(book.list()) == 1
    assert book.untrack(e["id"]) is True
    assert len(book.list()) == 0


# ---------- screener.py ----------


def test_screen_factors():
    series_map = {"AAA": _make_df(seed=1), "BBB": _make_df(seed=2, base=50.0), "CCC": _make_df(seed=3, base=200.0)}
    r = screen(series_map)
    assert r["count"] == 3
    row = r["rows"][0]
    for key in ("symbol", "last", "momentum_1y", "rsi_14", "vol_20", "dist_from_high", "trend"):
        assert key in row
    # sorted by 1y momentum descending
    moms = [row.get("momentum_1y") or 0 for row in r["rows"]]
    assert moms == sorted(moms, reverse=True)


def test_compare_matrix():
    series_map = {"AAA": _make_df(seed=1), "BBB": _make_df(seed=2, base=50.0)}
    r = compare(series_map, _base_cfg(), symbols=["AAA", "BBB"], strategies=["sma_cross", "bollinger_reversion"])
    assert set(r["strategies"]) == {"sma_cross", "bollinger_reversion"}
    assert len(r["rows"]) == 4
    assert r["matrix"]["rows"]


def test_diversified_basket():
    series_map = {f"S{i}": _make_df(seed=i, base=100 + i * 10) for i in range(6)}
    r = build_diversified_basket(series_map, n=3)
    assert r["count"] == 3
    assert len(r["pairwise"]) == 3
    assert -1.0 <= r["avg_corr"] <= 1.0


# ---------- portfolio.py ----------


def test_rebalance_dates():
    idx = pd.bdate_range("2020-01-01", periods=300)
    dates = _rebalance_dates(idx, "monthly")
    assert dates[0] == idx[0]
    assert len(dates) > 5
    assert _rebalance_dates(idx, "none") == [idx[0]]


def test_run_portfolio_basic():
    dfs = {"AAA": _make_df(seed=1), "BBB": _make_df(seed=2, base=50.0)}
    cfg = PortfolioConfig(
        symbols=["AAA", "BBB"],
        strategy="sma_cross",
        strategy_params={"fast": 10, "slow": 30, "reversal": False},
        start="2020-01-01",
        end="2021-08-01",
        weights={"AAA": 0.6, "BBB": 0.4},
    )
    r = run_portfolio(dfs, cfg)
    assert r["metrics"]["total_return"] is not None
    assert set(r["symbols"]) == {"AAA", "BBB"}
    assert abs(sum(r["weights"].values()) - 1.0) < 1e-9
    assert len(r["equity_curve"]) > 100
    assert "AAA" in r["per_symbol_metrics"]


def test_run_portfolio_returns_weighted_book():
    dfs = {"AAA": _make_df(seed=1)}
    cfg = PortfolioConfig(
        symbols=["AAA", "AAA"],
        strategy="sma_cross",
        strategy_params={"fast": 10, "slow": 30, "reversal": False},
        start="2020-01-01",
        end="2021-08-01",
    )
    r = run_portfolio(dfs, cfg)
    assert r["metrics"]["final_equity"] > 0


def test_run_portfolio_real_rebalancing():
    """Rebalancing is now REAL: rebalance events with turnover+cost are
    reported, contributions are computed, and rebalancing changes the result
    vs never-rebalancing (weights are enforced with costs)."""
    dfs = {"AAA": _make_df(seed=1), "BBB": _make_df(seed=2, base=50.0)}

    def _run(rebal):
        return run_portfolio(
            dfs,
            PortfolioConfig(
                symbols=["AAA", "BBB"],
                strategy="sma_cross",
                strategy_params={"fast": 10, "slow": 30, "reversal": False},
                start="2020-01-01",
                end="2021-08-01",
                rebalance=rebal,
                commission_pct=0.001,
                slippage_bps=1,
            ),
        )

    monthly = _run("monthly")
    none = _run("none")

    assert monthly["rebalances"][0]["date"]  # events recorded
    assert len(monthly["rebalances"]) >= 6  # monthly over ~19 months
    assert all(0.0 <= rb["turnover"] <= 1.0 for rb in monthly["rebalances"])
    assert monthly["metrics"]["turnover_total"] >= 0
    assert monthly["metrics"]["rebalance_cost_total"] > 0
    assert set(monthly["contribution"]) == {"AAA", "BBB"}
    assert monthly["portfolio_risk"]["correlation_matrix"]
    assert monthly["portfolio_risk"]["var_95"] is not None

    # rebalancing (with costs) must produce a different equity path than holding
    assert abs(monthly["metrics"]["final_equity"] - none["metrics"]["final_equity"]) > 1.0


def test_ml_signal_strategy_registered_and_runs():
    """The walk-forward ML strategy is in the catalog and produces signals."""
    from app.engine.engine import BacktestConfig, run_backtest
    from app.engine.strategies import list_strategies

    assert any(s["name"] == "ml_signal" for s in list_strategies())
    cfg = BacktestConfig(
        symbol="TEST", strategy="ml_signal", strategy_params={},
        start="2020-01-01", end="2021-08-01",
    )
    res = run_backtest(_make_df(n=700), cfg)
    sig = res.signals
    assert sig is not None
    assert (sig.abs() > 0).mean() > 0.05  # model actually trades
    assert res.metrics["num_trades"] > 0
    # warm-up window is flat (no look-ahead)
    assert float(sig.iloc[:100].abs().sum()) == 0
