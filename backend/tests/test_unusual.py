"""Unit tests for the unusual-activity / smart-money scanner (feature #13).

Synthetic OHLCV data is injected directly via ``unusual_activity(..., _ohlcv=...)``
and the news/options sources are monkeypatched, so no network or brokerage is
hit. The endpoint handler is called directly (same pattern as test_events.py).
"""

from __future__ import annotations

import datetime as _dt

import numpy as np
import pandas as pd
import pytest

from app import unusual


@pytest.fixture(autouse=True)
def _fresh_news_cache():
    """The news fetch is cached per scan, so tests that patch the provider need a clean slate.

    Without this, an earlier test's cached headlines make a monkeypatched provider invisible --
    which is exactly how `test_news_signal_none_when_quiet` started failing.
    """
    unusual.reset_news_cache()
    yield
    unusual.reset_news_cache()


def _base_df(
    n: int = 30,
    base_close: float = 100.0,
    base_vol: float = 1_000_000.0,
    last_close: float | None = None,
    last_vol: float | None = None,
) -> pd.DataFrame:
    """Flat daily OHLCV frame; optionally one big close/volume on the last day."""
    idx = pd.bdate_range("2026-01-01", periods=n)
    closes = np.full(n, base_close)
    if last_close is not None:
        closes[-1] = last_close
    vols = np.full(n, base_vol)
    if last_vol is not None:
        vols[-1] = last_vol
    return pd.DataFrame(
        {
            "Open": closes,
            "High": closes * 1.01,
            "Low": closes * 0.99,
            "Close": closes,
            "Volume": vols,
        },
        index=idx,
    )


# ---------- graceful empty states ----------


def test_no_symbols_returns_graceful_empty(monkeypatch):
    monkeypatch.setattr(unusual, "_candidate_symbols", lambda symbols=None, limit=30: [])
    res = unusual.unusual_activity(days=30, symbols=None)
    assert res["signals"] == []
    assert res["note"] == "No data"
    assert res["summary"] == "No unusual signals"
    assert "generated_at" in res and res["window_days"] == 30


def test_no_data_returns_graceful_empty(monkeypatch):
    monkeypatch.setattr(unusual, "_candidate_symbols", lambda symbols=None, limit=30: ["AAPL", "MSFT"])
    res = unusual.unusual_activity(days=30, symbols=None, _ohlcv={})
    assert res["signals"] == []
    assert "No unusual activity" in res["summary"]
    assert "window_days" in res


def test_explicit_empty_symbols_returns_empty():
    # symbols=[] is an explicit "scan nothing" — it must NOT fall back to the
    # watchlist / cached-universe scan.
    res = unusual.unusual_activity(days=30, symbols=[])
    assert res["signals"] == []
    assert res["note"] == "No data"


def test_candidate_symbols_explicit_list_norm_dedup_limit():
    out = unusual._candidate_symbols(symbols=[" aapl ", "AAPL", "", "msft"], limit=5)
    assert out == ["AAPL", "MSFT"]


# ---------- volume spike ----------


def test_volume_spike_detected_with_synthetic_series(monkeypatch):
    monkeypatch.setattr(unusual, "_options_flow", lambda sym: None)
    monkeypatch.setattr(unusual, "_news_signal", lambda sym: None)
    df = _base_df(n=30, last_vol=4_000_000.0)  # 4x the flat 1M baseline
    res = unusual.unusual_activity(days=30, symbols=["TEST"], _ohlcv={"TEST": df})
    assert len(res["signals"]) == 1
    sig = res["signals"][0]
    assert sig["symbol"] == "TEST"
    assert sig["volume_spike"] is not None
    assert sig["volume_spike"]["ratio"] == 4.0
    assert sig["volume_spike"]["avg_vol"] == 1_000_000
    assert sig["volume_spike"]["last_vol"] == 4_000_000
    assert sig["volume_spike"]["z_score"] is None  # constant baseline -> no variance
    assert sig["day_move"] is None
    assert sig["options_flow"] is None
    assert sig["news"] is None
    assert 0 <= sig["score"] <= 100
    assert sig["top_reason"]
    assert "unusual" in res["summary"]


def test_no_spike_below_threshold(monkeypatch):
    monkeypatch.setattr(unusual, "_options_flow", lambda sym: None)
    monkeypatch.setattr(unusual, "_news_signal", lambda sym: None)
    df = _base_df(n=30, last_vol=2_000_000.0)  # 2x < 3x threshold
    res = unusual.unusual_activity(days=30, symbols=["TEST"], _ohlcv={"TEST": df})
    assert res["signals"] == []


# ---------- day move ----------


def test_day_move_flagged_with_synthetic_ohlc(monkeypatch):
    monkeypatch.setattr(unusual, "_options_flow", lambda sym: None)
    monkeypatch.setattr(unusual, "_news_signal", lambda sym: None)
    # +8% close with 2.5x volume: flags day_move but stays under the 3x spike bar.
    df = _base_df(n=30, last_close=108.0, last_vol=2_500_000.0)
    res = unusual.unusual_activity(days=30, symbols=["TEST"], _ohlcv={"TEST": df})
    assert len(res["signals"]) == 1
    sig = res["signals"][0]
    assert sig["day_move"] is not None
    assert sig["day_move"]["move_pct"] == 8.0
    assert sig["day_move"]["direction"] == "gain"
    assert sig["day_move"]["vol_ratio"] == 2.5
    assert sig["volume_spike"] is None
    assert sig["day_move"]["prev_close"] == 100.0


def test_day_move_ignores_zero_last_close(monkeypatch):
    monkeypatch.setattr(unusual, "_options_flow", lambda sym: None)
    monkeypatch.setattr(unusual, "_news_signal", lambda sym: None)
    # A zero last close must not be flagged as a -100% day move.
    df = _base_df(n=30, last_close=0.0, last_vol=2_500_000.0)
    res = unusual.unusual_activity(days=30, symbols=["TEST"], _ohlcv={"TEST": df})
    assert res["signals"] == []


# ---------- options flow ----------


def test_options_flow_skipped_gracefully_without_options_data(monkeypatch):
    import app.options.chains as chains

    def no_iv(symbol, lookback_days=365):
        return {"symbol": symbol, "error": "No IV history yet"}

    monkeypatch.setattr(chains, "iv_rank", no_iv)
    assert unusual._options_flow("TEST") is None


def test_options_flow_flags_high_iv_rank(monkeypatch):
    import app.options.chains as chains

    def high_iv(symbol, lookback_days=365):
        return {
            "symbol": symbol,
            "iv_rank": 0.92,
            "current_atm_iv": 0.45,
            "p50": 0.30,
            "p10": 0.20,
            "p90": 0.50,
            "verdict": "High IV (rich options)",
            "note": "IV rank = percentile of current ATM IV within the symbol's own snapshot history (0-1).",
        }

    monkeypatch.setattr(chains, "iv_rank", high_iv)
    out = unusual._options_flow("TEST")
    assert out is not None
    assert out["iv_rank"] == 0.92
    assert out["iv_pctile"] == 92.0
    assert "IV" in out["note"]


def test_options_flow_rejects_out_of_range_or_inf_iv_rank(monkeypatch):
    import app.options.chains as chains

    for bad in (1.7, -0.2, float("inf"), float("-inf"), float("nan")):
        monkeypatch.setattr(
            chains,
            "iv_rank",
            lambda symbol, lookback_days=365, _bad=bad: {
                "iv_rank": _bad,
                "current_atm_iv": 0.45,
                "p50": 0.30,
            },
        )
        assert unusual._options_flow("TEST") is None, f"iv_rank={bad!r} accepted"

    monkeypatch.setattr(
        chains,
        "iv_rank",
        lambda symbol, lookback_days=365: {
            "iv_rank": 0.90,
            "current_atm_iv": 0.45,
            "p50": 0.30,
        },
    )
    out = unusual._options_flow("TEST")
    assert out is not None
    assert out["iv_pctile"] == 90.0


# ---------- news signal ----------


def test_news_signal_flags_headline_burst(monkeypatch):
    import app.earnings as earnings

    today = _dt.datetime.now(_dt.timezone.utc).date().isoformat()
    items = [
        {"title": f"headline {i} for TEST", "published_at": today, "url": f"u{i}", "summary": ""}
        for i in range(3)
    ]
    monkeypatch.setattr(earnings, "recent_news", lambda symbol, limit=10: items)
    monkeypatch.setattr(unusual, "_has_sentiment_provider", lambda: False)
    out = unusual._news_signal("TEST")
    assert out is not None
    assert out["count"] >= 3
    assert out["top_headline"].startswith("headline")


def test_news_signal_none_when_quiet(monkeypatch):
    import app.earnings as earnings

    items = [{"title": "quiet update", "published_at": "2000-01-01", "url": "u0", "summary": ""}]
    monkeypatch.setattr(earnings, "recent_news", lambda symbol, limit=10: items)
    monkeypatch.setattr(unusual, "_has_sentiment_provider", lambda: False)
    assert unusual._news_signal("TEST") is None


def test_headline_count_is_utc_three_day_window():
    now = _dt.datetime.now(_dt.timezone.utc).date()
    items = [{"published_at": (now - _dt.timedelta(days=d)).isoformat()} for d in range(5)]
    assert unusual._headline_count(items) == 3


def test_headline_count_excludes_stale_and_future():
    now = _dt.datetime.now(_dt.timezone.utc).date()
    items = [
        {"published_at": (now - _dt.timedelta(days=3)).isoformat()},  # stale
        {"published_at": (now + _dt.timedelta(days=1)).isoformat()},  # future
        {"published_at": (now - _dt.timedelta(days=2)).isoformat()},  # boundary, still in
    ]
    assert unusual._headline_count(items) == 1


def test_top_reason_uses_volume_window_constant():
    reason = unusual._top_reason({"volume_spike": {"ratio": 4.0, "z_score": None}})
    assert reason == f"Volume 4.0x {unusual.VOLUME_WINDOW}-day avg (z=n/a)"
    with_z = unusual._top_reason({"volume_spike": {"ratio": 4.0, "z_score": 3.5}})
    assert with_z == f"Volume 4.0x {unusual.VOLUME_WINDOW}-day avg (z=3.5)"


# ---------- endpoint ----------


def _app_main():
    import app.main as main

    return main


def test_endpoint_returns_report(monkeypatch):
    payload = {
        "generated_at": "2026-01-01T00:00:00+00:00",
        "window_days": 30,
        "signals": [
            {
                "symbol": "AAPL",
                "volume_spike": {"ratio": 4.2},
                "day_move": None,
                "options_flow": None,
                "news": None,
                "score": 36,
                "top_reason": "Volume 4.2x 20-day avg",
            }
        ],
        "summary": "1 unusual signals",
        "note": "",
    }
    monkeypatch.setattr(
        unusual, "unusual_activity", lambda days=30, paper=None, symbols=None: payload
    )
    main = _app_main()
    body = main.api_unusual(days=30)
    assert body == payload


def test_endpoint_graceful_fallback_never_500(monkeypatch):
    import app.unusual as unusual_mod

    def boom(days=30, paper=None, symbols=None):
        raise RuntimeError("scan down")

    monkeypatch.setattr(unusual_mod, "unusual_activity", boom)
    main = _app_main()
    body = main.api_unusual(days=30)
    assert body["signals"] == []
    assert "unavailable" in body["note"]
    assert "generated_at" in body and "window_days" in body