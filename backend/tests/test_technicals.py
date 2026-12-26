"""The indicator set and the technical snapshot tool.

Two failure modes are worth pinning: an indicator that silently returns warm-up NaNs as if
they were values, and a snapshot that reports a regime it cannot support (ADX from 10 bars).
"""

from __future__ import annotations

import warnings

import numpy as np
import pandas as pd
import pytest

from app.agent.tools import technicals as tech_mod
from app.engine import indicators as ind


@pytest.fixture(autouse=True)
def _no_live_partial(monkeypatch):
    """These tests drive the pure snapshot; a live quote would be a network call."""
    monkeypatch.setattr(tech_mod, "_live_partial_bar", lambda *args, **kwargs: None)


def _frame(n: int = 400, trend: float = 0.1, noise: float = 0.6) -> pd.DataFrame:
    rng = np.random.default_rng(7)
    close = 100 + np.arange(n) * trend + rng.normal(0, noise, n).cumsum()
    high = close + rng.uniform(0.2, 1.2, n)
    low = close - rng.uniform(0.2, 1.2, n)
    volume = rng.integers(1_000_000, 5_000_000, n).astype(float)
    index = pd.date_range("2024-01-01", periods=n, freq="B")
    return pd.DataFrame(
        {"Open": close, "High": high, "Low": low, "Close": close, "Volume": volume}, index=index
    )


# ------------------------------------------------------------------ indicators


def test_obv_rises_when_close_rises():
    df = _frame(n=50, trend=1.0, noise=0.0)
    values = ind.obv(df)
    assert values.iloc[-1] > values.iloc[0]
    assert values.iloc[0] == 0


def test_adx_is_higher_in_a_trend_than_in_noise():
    trend = ind.directional_movement(_frame(n=300, trend=0.8, noise=0.2))[0].iloc[-1]
    noise = ind.directional_movement(_frame(n=300, trend=0.0, noise=3.0))[0].iloc[-1]
    assert trend > noise


def test_choppiness_is_lower_in_a_trend():
    trend = ind.choppiness(_frame(n=300, trend=1.0, noise=0.1)).iloc[-1]
    chop = ind.choppiness(_frame(n=300, trend=0.0, noise=2.0)).iloc[-1]
    assert trend < chop


def test_mfi_and_rsi_stay_bounded():
    df = _frame()
    for series in (ind.mfi(df), ind.rsi(df["Close"]), ind.stoch_rsi(df["Close"])[0]):
        clean = series.dropna()
        assert clean.between(0, 100).all()


def test_percentile_rank_is_a_percentage_and_tracks_the_latest_value():
    series = pd.Series(np.arange(1, 300, dtype=float))
    rank = ind.percentile_rank(series, 252).iloc[-1]
    assert 0 <= rank <= 100
    assert rank > 90  # a monotonically rising series sits at the top of its own window


def test_natr_is_positive_and_scales_with_volatility():
    calm = ind.natr(_frame(n=200, trend=0.5, noise=0.1)).iloc[-1]
    wild = ind.natr(_frame(n=200, trend=0.5, noise=2.0)).iloc[-1]
    assert calm > 0 and wild > calm


def test_indicators_leave_warmup_as_nan_not_as_a_value():
    short = _frame(n=60)
    adx_s = ind.directional_movement(short)[0]
    assert adx_s.iloc[:10].isna().all()
    assert adx_s.iloc[-1] == adx_s.iloc[-1]  # not NaN at the end


def test_fisher_transform_stays_finite_in_a_relentless_decline():
    """A window where every bar makes a new low sits at exactly -1, and the raw
    `log((1 + s) / (1 - s))` then takes log(0): -inf plus a numpy divide-by-zero.
    `_val` hides the inf, but `_pct_rank` only drops NaN, so an infinite Fisher value
    used to read as a real 0th percentile. Both tails must stay finite."""
    n = 60
    # Build the close as a plain array: a Series with a RangeIndex would be
    # re-aligned onto the DatetimeIndex and silently become all-NaN.
    close = 200.0 - np.arange(n) * 2.0
    df = pd.DataFrame(
        {"Open": close, "High": close + 0.5, "Low": close - 0.5, "Close": close, "Volume": 1e6},
        index=pd.date_range("2024-01-01", periods=n, freq="B"),
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)  # a warning here is the bug
        out = ind.fisher_transform(df)
    clean = out.dropna()
    assert len(clean) > 0
    assert np.isfinite(clean).all()
    assert clean.min() >= -50  # the transform of a clamped input, not -inf


def test_cci_is_nan_not_infinite_on_a_flat_window():
    """A perfectly flat window has zero mean deviation; dividing by it returned inf,
    which `_pct_rank` kept and reported as a genuine 0th percentile."""
    flat = pd.DataFrame(
        {"Open": 100.0, "High": 100.0, "Low": 100.0, "Close": 100.0, "Volume": 1e6},
        index=pd.date_range("2024-01-01", periods=40, freq="B"),
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        out = ind.cci(flat)
    assert out.isna().all()


# ------------------------------------------------------------------- the tool


@pytest.fixture
def fake_load(monkeypatch):
    df = _frame()

    def _load(symbol, start, end, auto_fetch=True, refresh=False):
        return df

    monkeypatch.setattr(tech_mod, "_load", _load)
    return df


def test_snapshot_has_the_five_sections(fake_load):
    out = tech_mod.t_technicals_snapshot({"symbol": "SPY"})
    assert out["ok"] is True
    for key in ("regime", "levels", "indicators", "scorecard", "warnings"):
        assert key in out, key
    assert out["bars"] == len(fake_load)
    assert len(out["indicators"]) >= 35
    for window in (20, 50, 200):
        assert out["levels"][f"sma_{window}"] == pytest.approx(fake_load["Close"].tail(window).mean(), abs=0.005)


def test_snapshot_is_json_safe(fake_load):
    """No NaN/Inf may reach the API: the tool is cleaned, but a raw call must be clean too."""
    import json
    import math

    out = tech_mod.technicals_snapshot("SPY")
    text = json.dumps(out, allow_nan=False)  # raises on NaN/Infinity
    assert "NaN" not in text
    for row in out["indicators"]:
        if row["value"] is not None:
            assert math.isfinite(row["value"])


def test_snapshot_reads_the_regime_before_the_indicators(fake_load):
    out = tech_mod.technicals_snapshot("SPY")
    assert out["regime"]["trend"] in ("trending", "ranging", "transition", "unknown")
    assert out["regime"]["direction"] in ("up", "down", "flat")


def test_levels_are_atr_away_from_price(fake_load):
    out = tech_mod.technicals_snapshot("SPY")
    levels = out["levels"]
    assert levels["atr"] > 0
    assert levels["one_atr_below"] < levels["close"]
    assert levels["two_atr_below"] < levels["one_atr_below"]


def test_a_live_partial_bar_is_labelled_and_keeps_the_completed_close(fake_load, monkeypatch):
    monkeypatch.setattr(
        tech_mod,
        "_live_partial_bar",
        lambda symbol, df: {
            "date": "2026-10-29",
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": None,
            "source": "live_quote",
        },
    )
    out = tech_mod.technicals_snapshot("SPY")
    assert out["partial_bar"]["source"] == "live_quote"
    assert out["last_bar"] == "2026-10-29"
    assert out["completed_through"] == str(fake_load.index[-1].date())
    assert any("partial" in w for w in out["warnings"])


def test_short_history_is_flagged_not_faked(monkeypatch):
    df = _frame(n=120)

    def _load(symbol, start, end, auto_fetch=True, refresh=False):
        return df

    monkeypatch.setattr(tech_mod, "_load", _load)
    out = tech_mod.technicals_snapshot("SPY")
    assert any("252" in w for w in out["warnings"])


def test_too_little_history_is_an_error(monkeypatch):
    def _load(symbol, start, end, auto_fetch=True, refresh=False):
        return _frame(n=12)

    monkeypatch.setattr(tech_mod, "_load", _load)
    out = tech_mod.t_technicals_snapshot({"symbol": "SPY"})
    assert out["ok"] is False
    assert "history" in out["error"]


def test_as_of_trims_the_frame(fake_load):
    out = tech_mod.technicals_snapshot("SPY", as_of="2025-01-15")
    assert out["last_bar"] <= "2025-01-15"
    assert out["as_of"] == "2025-01-15"
