"""Tests for the AI Stock Score feature (backend/app/scores.py + /api/scores).

The pure-function tests drive ``compute_symbol_score`` / ``score_table`` with
synthetic OHLCV. The endpoint test follows the repo pattern (test_risk.py):
FastAPI's TestClient needs httpx2 which isn't installed, so the handler is
called directly with the data fetch (``app.main.cache.load``) monkeypatched to
avoid any network I/O.
"""

from __future__ import annotations

import math
import random

import pandas as pd
import pytest

from app.scores import MIN_BARS, compute_symbol_score, score_table


def _closes(n=200, start=100.0, daily_ret=0.0, daily_vol=0.01, seed=1):
    rng = random.Random(seed)
    c = start
    out = []
    for _ in range(n):
        c *= math.exp(daily_ret + daily_vol * rng.gauss(0, 1))
        out.append(c)
    return out


def _ohlcv(closes, volume=1_000_000.0):
    """Build the {date, open, high, low, close, volume} record convention."""
    rows = []
    prev = closes[0]
    for i, c in enumerate(closes):
        rows.append(
            {
                "date": f"2020-01-{i % 28 + 1:02d}",
                "open": prev,
                "high": max(prev, c),
                "low": min(prev, c),
                "close": c,
                "volume": volume,
            }
        )
        prev = c
    return rows


def _compact_ohlcv(closes):
    """The compact {t,o,h,l,c,v} convention produced by to_records()."""
    rows = []
    prev = closes[0]
    for i, c in enumerate(closes):
        rows.append(
            {
                "t": f"2020-01-{i % 28 + 1:02d}",
                "o": prev,
                "h": max(prev, c),
                "l": min(prev, c),
                "c": c,
                "v": 1_000_000.0,
            }
        )
        prev = c
    return rows


def _df(closes, volume=1_000_000.0):
    """Build a cached-style pandas DataFrame (DatetimeIndex + OHLCV cols)."""
    idx = pd.bdate_range("2020-01-01", periods=len(closes))
    prev = [closes[0]] + closes[:-1]
    return pd.DataFrame(
        {
            "Open": prev,
            "High": [max(a, b) for a, b in zip(prev, closes)],
            "Low": [min(a, b) for a, b in zip(prev, closes)],
            "Close": closes,
            "Volume": [volume] * len(closes),
        },
        index=idx,
    )


# ---------- compute_symbol_score ----------


def test_score_within_1_99():
    rows = _ohlcv(_closes(n=200, seed=3))
    res = compute_symbol_score("TEST", rows)
    assert isinstance(res["score"], int)
    assert 1 <= res["score"] <= 99
    for k in ("momentum", "trend", "volatility", "volume"):
        assert res[k] is None or (0.0 <= res[k] <= 100.0)
    assert res["symbol"] == "TEST"


def test_uptrend_scores_higher_than_downtrend():
    up = compute_symbol_score("UP", _ohlcv(_closes(n=200, daily_ret=0.003, daily_vol=0.01, seed=1)))
    down = compute_symbol_score("DOWN", _ohlcv(_closes(n=200, daily_ret=-0.003, daily_vol=0.01, seed=2)))
    assert up["score"] is not None and down["score"] is not None
    assert up["score"] > down["score"]
    assert up["momentum"] > down["momentum"]


def test_lower_volatility_scores_higher():
    calm = compute_symbol_score("CALM", _ohlcv(_closes(n=200, daily_ret=0.0, daily_vol=0.005, seed=4)))
    wild = compute_symbol_score("WILD", _ohlcv(_closes(n=200, daily_ret=0.0, daily_vol=0.03, seed=5)))
    assert calm["score"] is not None and wild["score"] is not None
    assert calm["score"] > wild["score"]
    assert calm["volatility"] > wild["volatility"]


def test_missing_data_handled():
    assert compute_symbol_score("EMPTY", [])["score"] is None
    assert compute_symbol_score("EMPTY", [{"date": "2020-01-01"}])["score"] is None
    short = _ohlcv(_closes(n=MIN_BARS - 1))
    res = compute_symbol_score("SHORT", short)
    assert res["score"] is None
    assert "note" in res["factors"]
    # non-dict garbage rows are skipped without raising
    assert compute_symbol_score("GARBAGE", [None, "x", 42])["score"] is None


def test_compact_record_convention_supported():
    res = compute_symbol_score("COMPACT", _compact_ohlcv(_closes(n=200, seed=7)))
    assert res["score"] is not None
    assert res["factors"]["n_bars"] == MIN_BARS


# ---------- bad prices ----------
#
# A cached bar can hold 0 (a halted session, a failed adjustment) and the score is a
# chain of ratios against those closes. The old code divided by them unguarded, so one
# zero close raised ZeroDivisionError and — because the endpoint wraps the whole loop
# in a single try/except — silently blanked EVERY symbol's score, not just one.


def test_a_zero_close_in_the_20d_window_does_not_raise():
    closes = _closes(n=200, seed=21)
    closes[-21] = 0.0
    res = compute_symbol_score("ZERO20", _ohlcv(closes))
    # Momentum cannot be measured without a valid 20-day base; the other factors can.
    assert res["factors"]["ret_20"] is None
    assert res["momentum"] is None
    assert res["trend"] is not None and res["volatility"] is not None
    assert res["score"] is not None


def test_a_zero_close_in_the_60d_window_does_not_raise():
    closes = _closes(n=200, seed=22)
    closes[-61] = 0.0
    res = compute_symbol_score("ZERO60", _ohlcv(closes))
    assert res["factors"]["ret_60"] is None
    assert res["score"] is not None


def test_a_non_positive_latest_close_is_refused_with_a_reason():
    closes = _closes(n=200, seed=23)
    closes[-1] = 0.0
    res = compute_symbol_score("DEAD", _ohlcv(closes))
    assert res["score"] is None
    assert "positive" in res["factors"]["note"]


def test_zero_prices_in_the_volatility_window_are_skipped():
    closes = _closes(n=200, seed=24)
    closes[-5] = 0.0  # inside the 20-day realized-vol window
    res = compute_symbol_score("HOLE", _ohlcv(closes))
    assert res["score"] is not None
    assert res["volatility"] is not None


def test_score_table_isolates_one_broken_symbol(monkeypatch):
    """One symbol that cannot be scored must not discard the rest of the table."""
    import app.scores as scores_mod

    real = scores_mod.compute_symbol_score

    def flaky(symbol, rows):
        if symbol == "BOOM":
            raise ZeroDivisionError("synthetic")
        return real(symbol, rows)

    rows = {
        "GOOD": _ohlcv(_closes(n=200, seed=31)),
        "BOOM": _ohlcv(_closes(n=200, seed=32)),
    }
    monkeypatch.setattr(scores_mod, "compute_symbol_score", flaky)
    out = scores_mod.score_table(["GOOD", "BOOM"], rows)
    assert out["GOOD"]["score"] is not None
    assert out["BOOM"]["score"] is None
    assert "ZeroDivisionError" in out["BOOM"]["factors"]["note"]


# ---------- score_table ----------


def test_score_table_missing_symbol_graceful():
    rows = _ohlcv(_closes(n=200, seed=11))
    out = score_table(["HAS", "MISSING"], {"HAS": rows})
    assert out["HAS"]["score"] is not None
    assert out["MISSING"]["score"] is None
    assert "note" in out["MISSING"]["factors"]


def test_score_table_all_symbols():
    rows = {"A": _ohlcv(_closes(n=200, daily_ret=0.002, seed=12)),
            "B": _ohlcv(_closes(n=200, daily_ret=-0.001, seed=13))}
    out = score_table(["A", "B"], rows)
    assert set(out.keys()) == {"A", "B"}
    assert out["A"]["score"] is not None and out["B"]["score"] is not None


# ---------- endpoint ----------


@pytest.fixture
def app_main(monkeypatch):
    import app.main as main

    return main


def test_endpoint_scores(app_main, monkeypatch):
    df = _df(_closes(n=250, daily_ret=0.002, seed=21))
    monkeypatch.setattr("app.main.cache.load", lambda *a, **k: df)
    monkeypatch.setattr("app.main.cache.cached_symbols", lambda: ["TEST"])

    body = app_main.api_scores(symbols="TEST")
    assert "generated_at" in body
    assert body["scores"]["TEST"]["score"] is not None
    # all values are JSON-safe (no NaN/Inf)
    import json

    json.dumps(body)
    assert "NaN" not in json.dumps(body)
    assert "Infinity" not in json.dumps(body)


def test_endpoint_default_universe(app_main, monkeypatch):
    df = _df(_closes(n=250, seed=22))
    monkeypatch.setattr("app.main.cache.load", lambda *a, **k: df)
    monkeypatch.setattr("app.main.cache.cached_symbols", lambda: ["A", "B"])

    body = app_main.api_scores()
    assert set(body["scores"].keys()) == {"A", "B"}
    assert body["scores"]["A"]["score"] is not None


def test_endpoint_empty_universe_no_500(app_main, monkeypatch):
    monkeypatch.setattr("app.main.cache.cached_symbols", lambda: [])
    body = app_main.api_scores()
    assert body["scores"] == {}
    assert "generated_at" in body


def test_endpoint_data_failure_still_200(app_main, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("cache corrupted")

    monkeypatch.setattr("app.main.cache.load", boom)
    monkeypatch.setattr("app.main.cache.cached_symbols", lambda: ["X"])
    body = app_main.api_scores(symbols="X")
    assert "generated_at" in body
    assert body["scores"]["X"]["score"] is None
