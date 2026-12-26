"""Unit tests for analytics helpers (feature #12/#13/#14/#15)."""

from __future__ import annotations

import numpy as np
import pandas as pd

from app.analytics import (
    backtest_overfitting_probability,
    curve_fit_diagnostics,
    dividend_analysis,
    multi_timeframe_ensemble,
    portfolio_construction,
    retirement_solver,
    scenario_replay,
    significance_toolkit,
    strategy_ensemble,
    stress_test,
    walk_forward_refit,
)
from app.engine.engine import BacktestConfig


def _make_df(n=300, seed=7):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2020-01-01", periods=n)
    close = 100 * np.cumprod(1 + rng.normal(0.0005, 0.01, n))
    df = pd.DataFrame(
        {
            "Open": close * (1 + rng.normal(0, 0.002, n)),
            "High": close * (1 + rng.normal(0.002, 0.003, n)),
            "Low": close * (1 - rng.normal(0.002, 0.003, n)),
            "Close": close,
            "Volume": rng.integers(1_000_000, 5_000_000, n),
        },
        index=idx,
    )
    return df


def _cfg():
    return BacktestConfig(
        symbol="TEST",
        strategy="sma_cross",
        strategy_params={"fast": 10, "slow": 30, "reversal": False},
        start="2020-01-01",
        end="2021-03-01",
    )


def test_multiframe_runs_frames():
    r = multi_timeframe_ensemble(_make_df(), _cfg())
    assert len(r["freqs"]) >= 2
    assert r["equity_curve"]
    assert r["metrics"]["total_return"] is not None


# ------------------------------------------------------- parameter sweep
#
# The agent's math-validation path calls this before trusting any parameter set, and it
# had no test at all. Two silent failures worth pinning: every row can be an error row
# (the primary column then does not exist, and `sort_values` raised KeyError -> HTTP 500
# on a request whose answer is simply "no usable row"), and a NaN metric could be
# returned as `best`, which is not JSON-serialisable.


def test_parameter_sweep_reports_a_best_row_and_one_row_per_value():
    from app.analytics import parameter_sweep

    out = parameter_sweep(_make_df(), _cfg(), "fast", [5, 10, 20], primary="sharpe")
    assert out["param"] == "fast"
    assert out["values"] == [5, 10, 20]
    assert len(out["table"]) == 3
    assert out["best"] in (5, 10, 20)
    best_row = next(r for r in out["table"] if r["fast"] == out["best"])
    for row in out["table"]:
        assert row.get("error") or row[out["result_column"]] <= best_row[out["result_column"]]


def test_parameter_sweep_survives_when_every_value_errors(monkeypatch):
    import app.analytics as analytics_mod

    def boom(*_a, **_k):
        raise ValueError("window must be positive")

    monkeypatch.setattr(analytics_mod, "run_backtest", boom)
    out = analytics_mod.parameter_sweep(_make_df(), _cfg(), "fast", [5, 10], primary="sharpe")
    assert out["best"] is None
    assert all("error" in row for row in out["table"])


def test_parameter_sweep_ignores_nan_metrics(monkeypatch):
    """A NaN primary must not sort to the top and must not become `best`."""
    import json

    import app.analytics as analytics_mod

    class _Res:
        def __init__(self, metrics):
            self.metrics = metrics

    def fake(_df, test):
        if test.strategy_params["fast"] == 5:
            return _Res({"sharpe": float("nan")})
        return _Res({"sharpe": 1.5})

    monkeypatch.setattr(analytics_mod, "run_backtest", fake)
    out = analytics_mod.parameter_sweep(_make_df(), _cfg(), "fast", [5, 10], primary="sharpe")
    assert out["best"] == 10
    json.dumps(out, allow_nan=False)  # the response must be strict JSON


def test_parameter_sweep_rejects_an_unknown_parameter():
    import pytest

    from app.analytics import parameter_sweep

    with pytest.raises(ValueError, match="not a parameter"):
        parameter_sweep(_make_df(), _cfg(), "definitely_not_a_param", [1, 2])


def test_multiframe_insufficient_data():
    import pytest

    with pytest.raises(ValueError):
        multi_timeframe_ensemble(_make_df(n=10), _cfg())


def test_curve_fit_diagnostics_shape():
    r = curve_fit_diagnostics(_make_df(), _cfg(), "fast", [5, 10, 15, 20, 25])
    assert r["trials"] == 5
    assert len(r["surface"]) == 5
    assert r["best_value"] is not None
    assert r["verdict"] in ("Flat, robust surface", "Peaked — likely curve-fitted", "Moderately peaked")
    assert "oos" in r and "leverage" in r


def test_scenario_replay_defaults():
    r = scenario_replay(_make_df(n=700), _cfg())
    assert len(r["scenarios"]) >= 3
    assert r["baseline"]["metrics"]["total_return"] is not None
    for s in r["scenarios"]:
        assert s["metrics"]["total_return"] is not None


def test_retirement_solver_plausible():
    df = _make_df(n=1200)
    r = retirement_solver(
        df["Close"].pct_change().dropna(),
        goal_amount=200_000,
        years=10,
        initial_capital=50_000,
        monthly_contribution=500,
        n_sims=100,
    )
    assert r["required_annual_return"] is not None
    assert 0.0 <= r["prob_goal"] <= 1.0
    assert "50" in r["percentiles"]


# ---------- strategy plugin system (#47) ----------


def test_create_and_load_plugin():
    from app.engine import strategies
    from app.engine.plugins import PLUGIN_DIR, create_plugin, load_strategy_plugins

    fname = create_plugin("TEST", "test_mom", lookback=12)
    try:
        loaded = load_strategy_plugins()
        assert "test_mom" in loaded
        assert "test_mom" in strategies.STRATEGIES
        cls = strategies.get_strategy("test_mom")
        assert cls.name == "test_mom"
        df = _make_df(n=60)
        s = cls({"fast": 5, "slow": 15, "lookback": 12}).generate_signals(df)
        assert len(s) == len(df)
        assert s.iloc[-1] != 0
    finally:
        (PLUGIN_DIR / fname).unlink(missing_ok=True)
        strategies.STRATEGIES.pop("test_mom", None)


# ---------- decision tools (#13/#15/#23/#26) ----------


def test_signal_diagnostics():
    from app.analytics import signal_diagnostics

    r = signal_diagnostics(_make_df(n=500), _cfg())
    assert set(r["horizons"]) <= set(r["ic"]) and set(r["horizons"]) <= set(r["hit_rate"])
    assert r["ic"][1] is not None
    assert "long" in r["legs"] and "short" in r["legs"]
    assert r["lifetime_sharpe"] is not None
    assert "decayed_flag" in r and "verdict" in r


def test_kelly_sizing():
    from app.analytics import kelly_sizing

    class T:
        def __init__(self, pnl):
            self.pnl = pnl

    trades = [T(100), T(100), T(-50), T(100), T(-50), T(100), T(-50), T(100), T(-50), T(100)]
    r = kelly_sizing(trades)
    assert r["win_rate"] == 0.6
    assert r["avg_win"] == 100.0
    assert r["avg_loss"] == 50.0
    assert r["kelly"]["full"] is not None and 0 < r["kelly"]["full"] < 1
    assert "0.5" in r["ruin_probability_by_risk_pct"]
    assert r["max_consecutive_losses"] >= 1


def test_drawdown_recovery():
    from app.analytics import drawdown_recovery

    r = drawdown_recovery(_make_df(n=600), _cfg())
    assert r["episodes"]
    assert r["current_max_drawdown_pct"] is not None
    assert r["note"]


# ---------- engine rf / annualization (#28) ----------


def test_metrics_rf_and_ann_factor():
    from app.analytics import monte_carlo  # noqa: F401  (import path warm)
    from app.engine.engine import BacktestConfig, run_backtest


    df = _make_df(n=400)
    cfg = BacktestConfig(symbol="TEST", strategy="sma_cross", strategy_params={"fast": 10, "slow": 30},
                         start="2020-01-01", end="2021-06-30", ann_factor=6552)
    res = run_backtest(df, cfg)
    assert res.metrics["annual_vol"] > 0
    # higher rf lowers Sharpe
    m0 = run_backtest(df, cfg).metrics
    cfg_rf = BacktestConfig(symbol="TEST", strategy="sma_cross", strategy_params={"fast": 10, "slow": 30},
                            start="2020-01-01", end="2021-06-30", rf=0.05)
    m1 = run_backtest(df, cfg_rf).metrics
    assert m1["sharpe"] <= m0["sharpe"] + 1e-9


# ---------- data integrity: narrow refresh must not truncate history ----------


def test_merge_history_preserves_full_span():
    from app.data.fetcher import _merge_history

    import pandas as pd

    rng = pd.bdate_range("2020-01-01", periods=500)
    old = pd.DataFrame({"Open": 1.0, "High": 1.0, "Low": 1.0, "Close": 1.0, "Volume": 1}, index=rng)
    # new is a NARROW recent slice that also overlaps the tail of old
    recent = rng[-10:]
    new = pd.DataFrame({"Open": 2.0, "High": 2.0, "Low": 2.0, "Close": 2.0, "Volume": 2}, index=recent)
    merged = _merge_history(old, new)
    assert len(merged) == 500  # nothing truncated
    assert merged.index.min() == rng.min()
    assert float(merged.loc[recent[-1], "Close"]) == 2.0  # new row wins on overlap


# ---------- batch 2: #57 / #56 / #55 / #62 / #63 / #65 ----------


def test_walk_forward_uses_train_frac_as_warmup():
    from app.analytics import walk_forward

    cfg = _cfg()
    cfg.strategy_params = {"fast": 10, "slow": 50}
    df = _make_df(n=800)
    r = walk_forward(df, cfg, n_windows=4, train_frac=0.4)
    assert r["n_windows"] >= 2
    for w in r["windows"]:
        assert w["train_bars"] > 0
        assert w["test_bars"] >= 5
        assert w["start"] > w["warmup_start"]
    # a different split moves the scored slice, not the warm-up origin
    r2 = walk_forward(df, cfg, n_windows=4, train_frac=0.7)
    assert r2["windows"][0]["warmup_start"] == r["windows"][0]["warmup_start"]
    assert r2["windows"][0]["start"] > r["windows"][0]["start"]
    # the warm-up is what keeps a 50-bar MA invested in its test slice
    assert r["windows"][0]["metric"]["avg_exposure"] > 0


def test_walk_forward_refit():
    r = walk_forward_refit(_make_df(n=900), _cfg(), "fast", [5, 10, 15, 20], n_windows=4)
    assert len(r["windows"]) >= 2
    assert r["summary"]["oos_primary_mean"] is not None
    assert r["summary"]["positive_oos_share"] is not None
    assert r["verdict"]


def test_walk_forward_refit_too_little_data():
    import pytest

    with pytest.raises(ValueError):
        walk_forward_refit(_make_df(n=50), _cfg(), "fast", [5, 10], n_windows=4)


def test_walk_forward_refit_fraction_changes_only_the_chronological_split():
    df = _make_df(n=241)
    for fraction in (0.3, 0.6):
        result = walk_forward_refit(df, _cfg(), "fast", [5, 10], n_windows=4, train_frac=fraction)
        first = int(len(df) * fraction)
        windows = result["windows"]
        assert result["train_frac"] == fraction
        assert result["summary"]["planned_windows"] == len(windows) == 4
        assert windows[0]["test_start"] == str(df.index[first].date())
        assert windows[-1]["test_end"] == str(df.index[-1].date())
        for window in windows:
            start = df.index.get_loc(pd.Timestamp(window["test_start"]))
            end = df.index.get_loc(pd.Timestamp(window["test_end"]))
            assert window["train_end"] == str(df.index[start - 1].date())
            assert end - start + 1 >= 20
            assert window["train_start"] == str(df.index[0].date())
        for first_window, next_window in zip(windows, windows[1:]):
            assert first_window["test_end"] == next_window["train_end"]


def test_walk_forward_refit_discloses_a_single_holdout_and_refuses_a_tiny_one():
    import pytest

    result = walk_forward_refit(_make_df(n=240), _cfg(), "fast", [5, 10], n_windows=4, train_frac=0.9)
    assert result["summary"]["requested_windows"] == 4
    assert result["summary"]["planned_windows"] == result["summary"]["n_windows"] == 1
    assert result["verdict"].startswith("Only one out-of-sample window")
    with pytest.raises(ValueError, match="at least 20 bars each"):
        walk_forward_refit(_make_df(n=120), _cfg(), "fast", [5, 10], train_frac=0.9)


def test_significance_toolkit_keys():
    r = significance_toolkit(_make_df(n=900)["Close"].pct_change().dropna(), n_trials=30, n_boot=200)
    assert r["sharpe_t_stat"] is not None
    assert r["deflated_sharpe"] is not None
    assert r["p_value"] is not None
    assert r["sharpe_ci_90"]["low"] <= r["sharpe_ci_90"]["high"]
    assert r["p_bonferroni"] is not None


def test_pbo_bounded():
    r = backtest_overfitting_probability(_make_df(n=700), _cfg(), "fast", [5, 10, 15, 20, 25], n_splits=8)
    assert 0.0 <= r["pbo"] <= 1.0
    assert r["n_configs"] == 5
    assert r["verdict"]


def test_strategy_ensemble_runs():
    members = [
        {"strategy": "sma_cross", "strategy_params": {"fast": 5, "slow": 15, "reversal": False}},
        {"strategy": "sma_cross", "strategy_params": {"fast": 20, "slow": 60, "reversal": False}},
        {"strategy": "bollinger_reversion", "strategy_params": {}},
    ]
    for method in ("inverse_vol", "equal", "consensus"):
        r = strategy_ensemble(_make_df(n=800), _cfg(), members, method=method)
        assert len(r["labels"]) == 3
        assert abs(sum(r["weights"].values()) - 1.0) < 1e-3
        assert r["metrics"]["total_return"] is not None
        assert r["correlation"]["matrix"]
        assert len(r["equity_curve"]) > 100


def test_strategy_ensemble_needs_two():
    import pytest

    with pytest.raises(ValueError):
        strategy_ensemble(_make_df(n=800), _cfg(), [{"strategy": "sma_cross", "strategy_params": {}}])


def test_portfolio_construction_methods():
    rng = np.random.default_rng(3)
    idx = pd.bdate_range("2019-01-01", periods=800)
    rets = {}
    for name, seed in (("A", 1), ("B", 2), ("C", 3), ("D", 4)):
        rng = np.random.default_rng(seed)
        rets[name] = pd.Series(rng.normal(0.0004, 0.012, len(idx)), index=idx)
    r = portfolio_construction(rets, l2_gamma=0.1)
    for m in ("equal", "inverse_vol", "risk_parity", "max_sharpe"):
        w = r["methods"][m]["weights"]
        assert abs(sum(w.values()) - 1.0) < 1e-3
        assert all(v >= 0 for v in w.values())
    assert r["best_method"] in r["methods"]


def test_stress_test_scenarios():
    r = stress_test(_make_df(n=700), _cfg(),
                    vol_multiplier=1.4, fee_multiplier=3.0, slippage_multiplier=2.0,
                    crash_pct=20, crash_days=30)
    assert r["baseline"]["total_return"] is not None
    ids = {s["id"] for s in r["scenarios"]}
    assert {"vol_x", "fee_x", "slippage_x", "crash"} <= ids
    for s in r["scenarios"]:
        assert "diff" in s and "sharpe" in s["diff"]


def test_dividend_analysis_with_and_without_raw():
    df = _make_df(n=500)
    for column in ("Open", "High", "Low", "Close"):
        df[f"{column}Raw"] = df[column] * 1.02
    r = dividend_analysis(df, _cfg())
    assert r["total_return_with_dividends"] >= r["price_total_return"] - 1e-9
    assert r["dividend_payouts"] >= 0
    assert r["annualized_dividend_yield"] is not None

    df2 = _make_df(n=500)  # no CloseRaw
    r2 = dividend_analysis(df2, _cfg())
    assert "error" in r2


def test_dividend_analysis_credits_cash_once_to_shares_held_at_the_prior_close():
    idx = pd.bdate_range("2024-01-02", periods=30)
    df = pd.DataFrame({"Volume": 1_000}, index=idx)
    for column in ("Open", "High", "Low", "Close"):
        df[column] = 98.0
        df[f"{column}Raw"] = [100.0] + [98.0] * 29
    cfg = _cfg()
    cfg.strategy = "buy_and_hold"
    cfg.initial_capital = 1_000
    cfg.sizing_mode = "fixed_capital"
    cfg.sizing_params = {"shares": 2}
    cfg.commission = cfg.commission_pct = cfg.slippage_bps = 0.0

    closing_entry = dividend_analysis(df, cfg)
    assert closing_entry["dividend_payouts"] == 1
    assert closing_entry["equity_curve"][-1]["price"] == 996.0
    assert closing_entry["equity_curve"][-1]["total"] == 1_000.0

    cfg.execution = "next_open"
    ex_dividend_entry = dividend_analysis(df, cfg)
    assert ex_dividend_entry["equity_curve"][-1]["total"] == 1_000.0
    assert ex_dividend_entry["dividend_contribution_pp"] == 0.0

    df.loc[idx[1], "CloseRaw"] = np.nan
    assert "incomplete on 2024-01-03" in dividend_analysis(df, cfg)["error"]


def test_walk_forward_heatmap():
    from app.analytics import walk_forward_heatmap

    r = walk_forward_heatmap(_make_df(n=800), _cfg(), "fast", [5, 10, 15, 20], n_windows=4)
    assert len(r["windows"]) >= 2
    assert len(r["values"]) == 4
    assert len(r["windows"][0]["values"]) == 4
    assert r["best_value_overall"] is not None


def test_intraday_cache_roundtrip(tmp_path):
    from app.data.local_cache import LocalCache

    import pandas as pd

    cache = LocalCache(tmp_path / "raw", tmp_path / "intraday")
    idx = pd.date_range("2026-08-01 09:30", periods=40, freq="15min")
    df = pd.DataFrame({"Open": 1.0, "High": 1.0, "Low": 1.0, "Close": 1.0, "Volume": 1}, index=idx)
    cache.save_intraday("SPY", "15m", df, retention_days=60)

    # a second, overlapping save must union (no dupes), newer rows win
    idx2 = pd.date_range("2026-08-01 19:15", periods=20, freq="15min")
    df2 = pd.DataFrame({"Open": 2.0, "High": 2.0, "Low": 2.0, "Close": 2.0, "Volume": 2}, index=idx2)
    cache.save_intraday("SPY", "15m", df2, retention_days=60)
    loaded = cache.load_intraday("SPY", "15m")
    # 40 old + 20 new, sharing the 19:15 bar -> 59 unique bars
    assert loaded is not None and len(loaded) == 59
    assert float(loaded.loc["2026-08-01 19:15", "Close"]) == 2.0  # newer row wins
    assert float(loaded.loc[idx2[-1], "Close"]) == 2.0
    assert cache.intraday_exists("SPY", "15m")
    d = cache.intraday_cached_dates("SPY", "15m")
    assert d is not None and d["rows"] == 59


def test_hmm_regime_analysis():
    from app.analytics import hmm_regime_analysis

    df = _make_df(n=1200)
    r = hmm_regime_analysis(df, _cfg(), n_states=3)
    assert r["n_states"] == 3
    assert len(r["state_stats"]) == 3
    assert abs(sum(s["share"] for s in r["state_stats"]) - 1.0) < 1e-6
    assert len(r["transition_matrix"]) == 3
    assert r["episodes"]
    assert len(r["series"]) == len(df)


def test_hmm_detects_two_regimes(tmp_path):
    from app.engine.regimes import GaussianHMM


    rng = np.random.default_rng(5)
    # two regimes: low-vol (300 bars) then high-vol (300 bars)
    X = np.concatenate([rng.normal(0.0003, 0.005, 300), rng.normal(-0.001, 0.03, 300)]).reshape(-1, 1)
    hmm = GaussianHMM(n_states=2, seed=7).fit(X)
    states = hmm.predict(X)
    lo = states[:300]
    hi = states[300:]
    # the two blocks should be mostly pure (one state dominant each)
    assert max(lo.mean(), 1 - lo.mean()) > 0.7
    assert max(hi.mean(), 1 - hi.mean()) > 0.7


def test_webhook_store_roundtrip(tmp_path):
    from app.data.alerts import AlertStore

    store = AlertStore(tmp_path / "alerts.json")
    store.add_webhook("https://hooks.example.com/abc", name="test")
    store.add_webhook("https://discord.com/api/webhooks/x/y")
    assert len(store.webhooks()) == 2
    assert store.delete_webhook("https://hooks.example.com/abc") is True
    assert len(store.webhooks()) == 1
    try:
        store.add_webhook("not-a-url")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass
    # fire() now returns the event and stores it
    ev = store.fire({"id": "x", "symbol": "SPY", "condition": "price_above", "value": 1.0, "one_shot": False}, 500.0, "SPY crossed")
    assert ev["symbol"] == "SPY"
    assert len(store.events()) == 1
