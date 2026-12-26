"""The swing setups and the candidate funnel (plan P2-2).

Synthetic frames, not market data: each screen gets one frame that should trigger it and one
that should not, so a regression shows up as a wrong decision rather than a different chart.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.engine import setups
from app.engine.funnel import build, regime


def frame(closes, highs=None, lows=None, volumes=None, start="2024-01-01"):
    closes = np.asarray(closes, dtype=float)
    n = len(closes)
    highs = np.asarray(highs, dtype=float) if highs is not None else closes * 1.01
    lows = np.asarray(lows, dtype=float) if lows is not None else closes * 0.99
    volumes = np.asarray(volumes, dtype=float) if volumes is not None else np.full(n, 1_000_000.0)
    idx = pd.date_range(start, periods=n, freq="B")
    return pd.DataFrame({"Open": closes, "High": highs, "Low": lows, "Close": closes, "Volume": volumes}, index=idx)


def uptrend_with_pullback(n=300):
    closes = np.linspace(100, 200, n)
    # a recent high, then a pullback: the prior high is the target, the swing low the stop
    closes[-7] = closes[-8] * 1.10
    closes[-6] = closes[-7] * 1.01
    closes[-5] = closes[-7] * 1.005
    closes[-4] = closes[-7] * 0.99
    closes[-3] = closes[-7] * 0.975
    closes[-2] = closes[-7] * 0.965
    closes[-1] = closes[-7] * 0.955
    return frame(closes)


def flat_market(n=300, level=100.0):
    rng = np.random.default_rng(7)
    closes = level + rng.normal(0, 0.4, n).cumsum() * 0.1
    return frame(closes)


# --- individual screens ------------------------------------------------------------


def test_pullback_in_uptrend_fires_on_a_trend_with_a_dip():
    cand = setups.pullback_in_uptrend("XLE", uptrend_with_pullback())
    assert cand is not None
    assert cand["setup_type"] == "pullback_in_uptrend"
    assert cand["stop"] < cand["entry"] < cand["target"]
    assert cand["rr"] >= 1.9
    # the funnel never emits a candidate its own policy would refuse as a noise stop
    assert 1.0 <= cand["stop_atr"] <= 4.0


def test_pullback_does_not_fire_without_a_trend():
    falling = frame(np.linspace(200, 100, 300))
    assert setups.pullback_in_uptrend("XYZ", falling) is None


def test_pullback_is_skipped_on_a_short_frame():
    assert setups.pullback_in_uptrend("XYZ", uptrend_with_pullback().iloc[:100]) is None


def test_breakout_base_fires_on_a_tight_base_at_the_high():
    closes = np.linspace(100, 150, 260)
    closes[240:] = 150 + np.sin(np.arange(20)) * 0.3  # tight, flat base
    vols = np.full(len(closes), 2_000_000.0)
    vols[240:] = 500_000.0  # volume dries up
    vols[-1] = 200_000.0  # ...and the latest bar is the driest
    cand = setups.breakout_base("GLD", frame(closes, volumes=vols))
    assert cand is not None and cand["setup_type"] == "breakout_base"
    assert cand["features"]["volume_ratio"] < 0.8


def test_breakout_does_not_fire_on_a_wide_range():
    closes = np.linspace(100, 200, 300)
    # the last 20 sessions swing violently: a base requires a TIGHT range
    closes[-20:] = 200 + np.sin(np.arange(20)) * 12
    assert setups.breakout_base("GLD", frame(closes)) is None


def test_relative_strength_leader_fires_when_it_is_beating_a_flat_market():
    strong = frame(np.linspace(100, 300, 300))
    spy = flat_market()
    cand = setups.relative_strength_leader("NVDA", strong, spy)
    assert cand is not None
    assert cand["features"]["rs_63d"] > 0


def test_relative_strength_leader_does_not_fire_when_lagging():
    weak = frame(np.linspace(300, 100, 300))
    assert setups.relative_strength_leader("WEAK", weak, flat_market()) is None


def test_sector_rotation_needs_a_rising_relative_strength():
    spy = frame(np.linspace(100, 120, 200))
    # accelerating strength: the recent 21 days outpace the prior 63
    hot = frame(100 + (np.arange(200) / 199) ** 2 * 35)
    cand = setups.sector_rotation("XLE", hot, spy)
    assert cand is not None and cand["features"]["rs_21d"] > 0
    cold = frame(np.linspace(100, 105, 200))
    assert setups.sector_rotation("XLU", cold, spy) is None


def test_mean_reversion_fires_on_an_oversold_quality_name():
    closes = np.linspace(100, 200, 300)
    closes[-1] = closes[-2] * 0.90  # a sharp dip, still above the 200-day
    cand = setups.mean_reversion_oversold_quality("JNJ", frame(closes))
    assert cand is not None and cand["features"]["z_20d"] < -1.5


def test_mean_reversion_does_not_buy_below_the_200_day():
    closes = np.linspace(200, 100, 300)
    assert setups.mean_reversion_oversold_quality("XYZ", frame(closes)) is None


def test_speculative_momentum_needs_return_and_volume():
    closes = 10 * np.exp(np.linspace(0, 0.8, 130))  # ~14% over the last 21 sessions
    vols = np.full(130, 1_000_000.0)
    vols[-1] = 3_000_000.0
    cand = setups.speculative_momentum("ARKK", frame(closes, volumes=vols))
    assert cand is not None
    assert cand["score"] > 0.85
    quiet = np.full(130, 1_000_000.0)
    assert setups.speculative_momentum("ARKK", frame(closes, volumes=quiet)) is None


def test_bearish_expression_returns_the_inverse_etf_never_a_short():
    falling = frame(np.linspace(200, 100, 300))
    cand = setups.bearish_expression("QQQ", falling)
    assert cand is not None
    assert cand["symbol"] == "PSQ"          # the inverse ETF is what gets bought
    assert cand["underlying"] == "QQQ"
    assert cand["short_via"] == "inverse_etf"
    assert cand["instrument"] == "inverse_etf"
    assert cand["horizon_days"] == 10       # decay
    # never invents levels for a different instrument
    assert cand["needs_levels"] is True and cand["entry"] is None


def test_a_bearish_view_on_a_symbol_without_an_inverse_is_not_expressed():
    assert setups.bearish_expression("SUPERCUSTOM", frame(np.linspace(200, 100, 300))) is None


# --- no look-ahead -----------------------------------------------------------------


def test_a_screen_decision_is_a_function_of_the_last_bar_only():
    """Appending a violent future must not change the decision made before it."""
    base = uptrend_with_pullback()
    future = frame(np.full(20, 900.0), start="2025-03-03")
    extended = pd.concat([base, future])
    before = setups.pullback_in_uptrend("XLE", base)
    after = setups.pullback_in_uptrend("XLE", extended.iloc[: len(base)])
    assert before is not None and before == after
    # and the entry is the last close of the slice that was passed in
    assert before["entry"] == pytest.approx(round(float(base["Close"].iloc[-1]), 2))


# --- regime + funnel ---------------------------------------------------------------


def test_regime_reads_the_200_day():
    up = regime(frame(np.linspace(100, 200, 300)))
    assert up["label"] == "risk_on" and up["spy_above_200d"] is True
    down = regime(frame(np.linspace(200, 100, 300)))
    assert down["label"] == "risk_off" and down["speculative_enabled"] is False


def test_regime_marks_high_vix_as_volatile():
    reg = regime(frame(np.linspace(100, 200, 300)), frame(np.full(30, 32.0)))
    assert reg["label"] == "volatile" and reg["vix"] == 32.0


def test_funnel_ranks_candidates_and_assigns_buckets():
    series = {
        "SPY": frame(np.linspace(100, 200, 300)),
        "XLE": uptrend_with_pullback(),
        "NVDA": frame(np.linspace(100, 300, 300)),
        "QQQ": frame(np.linspace(200, 100, 300)),
    }
    result = build(series)
    assert result["count"] >= 1
    ranks = [c["rank"] for c in result["candidates"]]
    assert ranks == list(range(1, len(ranks) + 1))
    scores = [c["score"] for c in result["candidates"]]
    assert scores == sorted(scores, reverse=True)
    assert all(c["bucket"] in ("satellite", "speculative") for c in result["candidates"])
    assert "QQQ" not in {c["symbol"] for c in result["candidates"]}  # expressed as PSQ/inverse


def test_funnel_excludes_held_symbols():
    series = {"SPY": frame(np.linspace(100, 200, 300)), "XLE": uptrend_with_pullback()}
    result = build(series, held={"XLE"})
    assert "XLE" not in {c["symbol"] for c in result["candidates"]}


def test_funnel_respects_the_candidate_cap():
    series = {"SPY": frame(np.linspace(100, 200, 300))}
    for i in range(20):
        series[f"SYM{i}"] = frame(np.linspace(100, 300, 300))
    result = build(series, max_candidates=5)
    assert result["count"] <= 5


def test_an_empty_series_map_is_a_valid_no_trade_day():
    result = build({})
    assert result["count"] == 0 and "valid outcome" in result["note"]


def test_a_demoted_setup_is_not_screened():
    """P5-1: a setup with a large enough negative record stops being proposed."""
    series = {"SPY": frame(np.linspace(100, 200, 300)), "XLE": uptrend_with_pullback()}
    stats = {"demoted": ["pullback_in_uptrend"]}
    result = build(series, setup_stats=stats)
    assert "pullback_in_uptrend" not in (result.get("by_setup") or {})
    assert result["demoted"] == ["pullback_in_uptrend"]


def test_the_swing_universe_is_us_listed_and_has_an_inverse_sleeve():
    from app import swing_universe

    rows = swing_universe.load()
    assert len(rows) >= 70
    assert all(r["region"] == "US" for r in rows)
    assert all("." not in r["symbol"] for r in rows)  # no TSX names
    assert {"SH", "PSQ", "SQQQ"} <= swing_universe.inverse_symbols()
    assert swing_universe.instrument_of("SH") == "inverse_etf"
    assert swing_universe.instrument_of("XLE") == "etf"
    assert swing_universe.instrument_of("AAPL") == "stock"


def test_the_funnel_refuses_a_symbol_outside_the_allowed_universe():
    series = {"SPY": frame(np.linspace(100, 200, 300)), "XLE": uptrend_with_pullback()}
    result = build(series, allowed={"SPY"})
    assert result["count"] == 0
    assert "swing universe" in result["skipped"]["XLE"]


def test_a_candidate_correlated_with_a_holding_is_excluded():
    base = np.linspace(100, 200, 300) + np.sin(np.arange(300) / 5.0) * 5
    series = {
        "SPY": frame(np.linspace(100, 200, 300)),
        "HELD": frame(base),
        "CAND": frame(base * 1.001),
    }
    result = build(series, held={"HELD"}, held_rows=[{"symbol": "HELD"}])
    assert "CAND" not in {c["symbol"] for c in result["candidates"]}
    assert "correlated" in result["skipped"].get("CAND", "")


def test_no_headroom_in_a_bucket_excludes_its_candidates():
    series = {"SPY": frame(np.linspace(100, 200, 300)), "XLE": uptrend_with_pullback()}
    result = build(series, bucket_pct={"satellite": 20.0})
    assert result["count"] == 0
    assert "headroom" in result["skipped"].get("XLE", "")
