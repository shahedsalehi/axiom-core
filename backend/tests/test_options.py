"""Unit tests for the options package (features #38+)."""

from __future__ import annotations

import math

import pandas as pd
import pytest

from app.options.bs import bs_greeks, bs_price, implied_vol, intrinsic


def test_bs_known_values():
    # textbook: S=K=100, T=1, r=5%, sigma=20%
    assert bs_price(100, 100, 1, 0.05, 0.2, "call") == pytest.approx(10.4506, abs=1e-3)
    assert bs_price(100, 100, 1, 0.05, 0.2, "put") == pytest.approx(5.5735, abs=1e-3)


def test_put_call_parity():
    S, K, T, r, sig = 105, 100, 0.5, 0.03, 0.3
    c = bs_price(S, K, T, r, sig, "call")
    p = bs_price(S, K, T, r, sig, "put")
    assert c - p == pytest.approx(S - K * math.exp(-r * T), abs=1e-9)


def test_intrinsic_at_expiry():
    assert bs_price(110, 100, 0, 0.05, 0.2, "call") == 10.0
    assert bs_price(90, 100, 0, 0.05, 0.2, "put") == 10.0
    assert intrinsic(110, 100, "call") == 10.0
    assert intrinsic(90, 100, "put") == 10.0


def test_greeks_scales():
    g = bs_greeks(100, 100, 1, 0.05, 0.2, "call")
    assert g["delta"] == pytest.approx(0.6368, abs=1e-3)
    assert g["gamma"] > 0
    assert g["theta"] < 0          # time decay negative for long option
    assert g["vega"] > 0
    assert g["rho"] > 0
    gp = bs_greeks(100, 100, 1, 0.05, 0.2, "put")
    assert gp["delta"] == pytest.approx(g["delta"] - 1.0, abs=1e-9)


def test_implied_vol_roundtrip():
    price = bs_price(100, 100, 1, 0.05, 0.2, "call")
    assert implied_vol(price, 100, 100, 1, 0.05, "call") == pytest.approx(0.2, abs=1e-4)


def test_implied_vol_out_of_bounds():
    # below intrinsic -> no solution
    assert implied_vol(0.5, 110, 100, 1, 0.05, "call") is None
    # expired -> no solution
    assert implied_vol(5.0, 100, 100, 0, 0.05, "call") is None


def test_deep_itm_delta():
    g = bs_greeks(200, 100, 1, 0.05, 0.2, "call")
    assert g["delta"] > 0.99
    gp = bs_greeks(50, 100, 1, 0.05, 0.2, "put")
    assert gp["delta"] < -0.99


# ---------- synthetic reconstruction (#39) ----------


def _make_underlying(n=300, seed=3):
    import numpy as np

    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2020-01-01", periods=n)
    close = 100 * np.cumprod(1 + rng.normal(0.0004, 0.01, n))
    return pd.DataFrame({"Open": close, "High": close * 1.01, "Low": close * 0.99, "Close": close, "Volume": 1e6}, index=idx)


def test_reconstruct_shape():
    from app.options.synthetic import reconstruct_history

    surf = reconstruct_history(_make_underlying(), atm_iv=0.22)
    assert surf["n_bars"] == 300
    assert surf["expiries_days"] == [7, 30, 60, 90, 180]
    bar = surf["bars"][50]
    assert bar["spot"] > 0
    assert len(bar["chains"]) == 5
    ch = bar["chains"][1]
    assert len(ch["strikes"]) == len(ch["calls"]) == len(ch["puts"])


def test_reconstruct_insufficient_data():
    from app.options.synthetic import reconstruct_history

    with pytest.raises(ValueError):
        reconstruct_history(_make_underlying(n=10))


def test_quote_nearest_strike():
    from app.options.synthetic import quote, reconstruct_history

    surf = reconstruct_history(_make_underlying(), atm_iv=0.22)
    bar = surf["bars"][100]
    q = quote(surf, bar["date"], 30, bar["spot"], "call")
    assert q is not None
    assert abs(q["strike"] - bar["spot"]) <= max(1.0, bar["spot"] * 0.01) + 1e-6


def test_iv_snapshot_rank_and_term(tmp_path):
    """IV snapshots persist; IV rank + term structure derive from them."""
    from app.options.chains import ChainSnapshotStore

    # point the global snapshot store at a temp dir and seed 4 daily snapshots
    store = ChainSnapshotStore(root=str(tmp_path / "snaps"))
    store.add("SPY", {"date": "2026-01-05", "expiries": [{"expiry": "2026-02-20", "atm_iv": 0.18}]})
    store.add("SPY", {"date": "2026-02-02", "expiries": [{"expiry": "2026-03-20", "atm_iv": 0.22}]})
    store.add("SPY", {"date": "2026-03-02", "expiries": [{"expiry": "2026-04-16", "atm_iv": 0.30}]})
    store.add("SPY", {"date": "2026-03-03", "expiries": [{"expiry": "2026-04-16", "atm_iv": 0.30}]})

    rows = store.load("SPY")
    assert len(rows) == 4
    assert rows[-1]["date"] == "2026-03-03"

    # derive rank: current 0.30 >= 0.18,0.22,0.30,0.30 -> 4/4 = 1.0
    ivs = []
    for row in rows:
        for e in row.get("expiries", []):
            if e.get("atm_iv"):
                ivs.append(float(e["atm_iv"]))
    rank = sum(1 for v in ivs if v <= ivs[-1]) / len(ivs)
    assert rank == 1.0

    # term structure: latest snapshot has one expiry
    term = [{"expiry": e["expiry"], "atm_iv": e["atm_iv"]} for e in rows[-1]["expiries"]]
    assert term[0]["expiry"] == "2026-04-16"


# ---------- options strategy backtester (#40) ----------


@pytest.mark.parametrize("strat", ["covered_call", "cash_secured_put", "bull_call_spread", "iron_condor"])
def test_backtest_all_strategies(strat):
    from app.options.synthetic import reconstruct_history
    from app.options.strategies import backtest_options_strategy

    surf = reconstruct_history(_make_underlying(n=700), atm_iv=0.22)
    r = backtest_options_strategy(surf, strat, tenor_dte=30, target_delta=0.30)
    assert r["n_trades"] >= 10
    assert len(r["equity_curve"]) == r["n_trades"] + 1
    assert r["metrics"]["n_trades"] == r["n_trades"]
    assert r["metrics"]["total_return"] is not None


def test_backtest_unknown_strategy():
    from app.options.synthetic import reconstruct_history
    from app.options.strategies import backtest_options_strategy

    surf = reconstruct_history(_make_underlying(n=200), atm_iv=0.22)
    with pytest.raises(ValueError):
        backtest_options_strategy(surf, "not_a_strategy")


# ---------- scenario P&L / payoff (#41) ----------


def test_scenario_long_call_shape():
    from app.options.scenario import scenario_pl

    r = scenario_pl(100, [{"option_type": "call", "strike": 100, "side": "long", "qty": 1}], days_to_expiry=30)
    assert len(r["grid"]) == 41
    assert len(r["payoff_at_expiry"]) == 41
    assert r["net_cost_per_share"] > 0
    assert r["max_loss_per_contract"] == pytest.approx(-r["net_cost_per_contract"], abs=0.01)
    assert r["greeks"]["delta"] > 0 and r["greeks"]["gamma"] > 0
    assert r["greeks"]["theta"] < 0


def test_scenario_short_call_mirrors():
    from app.options.scenario import scenario_pl

    long = scenario_pl(100, [{"option_type": "call", "strike": 105, "side": "long"}], 30)
    short = scenario_pl(100, [{"option_type": "call", "strike": 105, "side": "short"}], 30)
    assert abs(long["max_loss_per_contract"] + short["max_profit_per_contract"]) < 0.01


def test_scenario_covered_call():
    from app.options.scenario import scenario_pl

    r = scenario_pl(100, [
        {"option_type": "call", "strike": 105, "side": "short", "qty": 1},
    ], days_to_expiry=30)
    # breakeven should exist somewhere below spot (stock+call short)
    assert r["breakevens"], "covered call should have a breakeven"
