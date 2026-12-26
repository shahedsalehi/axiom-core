"""Tests for Transaction Cost Analysis (feature #19): tca.py + endpoints.

The endpoint handlers are called directly (FastAPI TestClient needs httpx,
which isn't installed here) with ``app.main._alpaca_client`` and
``app.main._tca_bars_for_symbol`` monkeypatched to canned data.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.tca import analyze_order, tca_overview


def _bar(t, o, h, lo, c, v=1000):
    return {"t": t, "o": o, "h": h, "l": lo, "c": c, "v": v}


# The TCA endpoints keep only fills inside a trailing window measured from the
# real clock, so the endpoint fixtures are dated relative to "now" (yesterday)
# instead of a fixed calendar date. Bars share the same day so arrival/VWAP
# still match the fill.
_FILL_DAY = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
_FILL_AT = f"{_FILL_DAY}T09:31:00Z"
_FILL_AT_LATER = f"{_FILL_DAY}T09:32:00Z"


# ---------------------------------------------------------------------------
# analyze_order
# ---------------------------------------------------------------------------

def test_buy_fill_above_arrival_is_positive_cost():
    order = {
        "symbol": "AAPL",
        "side": "buy",
        "filled_avg_price": 100.5,
        "filled_at": "2026-08-14T09:31:00Z",
        "filled_qty": 100,
    }
    bars = [
        _bar("2026-08-14 09:30", 100.0, 100.6, 99.9, 100.2),
        _bar("2026-08-14 09:45", 100.2, 100.7, 100.1, 100.4),
        _bar("2026-08-14 10:00", 100.4, 100.9, 100.3, 100.6),
    ]
    r = analyze_order(order, bars)
    # arrival = open of first bar = 100.0 ; buy filled at 100.5 -> cost (100.5-100.0)*100 = +50
    assert r["arrival_price"] == pytest.approx(100.0)
    assert r["slippage_arrival$"] == pytest.approx(50.0, abs=1e-6)
    assert r["slippage_arrival_bps"] == pytest.approx(49.75, abs=0.01)  # 50 / (100.5*100) * 10000
    # VWAP over bars at or before fill time (09:31) = only the 09:30 bar -> 100.2 (no look-ahead)
    assert r["vwap"] == pytest.approx(100.2, abs=1e-6)
    assert r["slippage_vwap$"] == pytest.approx((100.5 - 100.2) * 100, abs=1e-6)
    assert r["data_source"] == "intraday"


def test_sell_fill_below_arrival_is_positive_cost():
    order = {
        "symbol": "MSFT",
        "side": "sell",
        "filled_avg_price": 99.8,
        "filled_at": "2026-08-14T09:31:00Z",
        "filled_qty": 50,
    }
    bars = [_bar("2026-08-14 09:30", 100.0, 100.3, 99.7, 100.1)]
    r = analyze_order(order, bars)
    # sell: slippage$ = (benchmark - fill) * qty = (100.0 - 99.8) * 50 = +10 (received less -> cost)
    assert r["slippage_arrival$"] == pytest.approx(10.0, abs=1e-6)
    assert r["slippage_arrival_bps"] == pytest.approx(20.04, abs=0.02)  # 10 / (99.8*50) * 10000


def test_buy_below_arrival_is_negative_cost_favorable():
    order = {
        "symbol": "AAPL",
        "side": "buy",
        "filled_avg_price": 99.8,
        "filled_at": "2026-08-14T09:31:00Z",
        "filled_qty": 100,
    }
    bars = [_bar("2026-08-14 09:30", 100.0, 100.3, 99.7, 100.1)]
    r = analyze_order(order, bars)
    # buy filled below arrival -> favorable -> negative cost
    assert r["slippage_arrival$"] == pytest.approx(-20.0, abs=1e-6)
    assert r["slippage_arrival$"] < 0


def test_missing_bars_returns_nulls():
    order = {
        "symbol": "AAPL",
        "side": "buy",
        "filled_avg_price": 100.5,
        "filled_at": "2026-08-14T09:31:00Z",
        "filled_qty": 100,
    }
    r = analyze_order(order, None)
    assert r["arrival_price"] is None
    assert r["vwap"] is None
    assert r["slippage_arrival$"] is None
    assert r["slippage_arrival_bps"] is None
    assert r["slippage_vwap$"] is None
    assert r["slippage_vwap_bps"] is None
    assert r["data_source"] == "none"


def test_missing_fill_price_returns_nulls():
    order = {
        "symbol": "AAPL",
        "side": "buy",
        "filled_avg_price": None,
        "filled_at": "2026-08-14T09:31:00Z",
        "filled_qty": 100,
    }
    bars = [_bar("2026-08-14 09:30", 100.0, 100.3, 99.7, 100.1)]
    r = analyze_order(order, bars)
    assert r["slippage_arrival$"] is None
    assert r["slippage_arrival_bps"] is None


def test_daily_bars_fallback_uses_open_of_fill_day():
    order = {
        "symbol": "AAPL",
        "side": "buy",
        "filled_avg_price": 100.5,
        "filled_at": "2026-08-14T09:31:00Z",
        "filled_qty": 100,
    }
    bars = [
        _bar("2026-08-13", 99.0, 99.5, 98.8, 99.1),
        _bar("2026-08-14", 100.0, 101.0, 99.8, 100.9),
    ]
    r = analyze_order(order, bars)
    assert r["arrival_price"] == pytest.approx(100.0)
    assert r["data_source"] == "daily"
    # VWAP over the daily bar on fill day = its close (single bar) = 100.9
    assert r["vwap"] == pytest.approx(100.9, abs=1e-6)


def test_prior_close_fallback_when_fill_day_missing():
    order = {
        "symbol": "AAPL",
        "side": "buy",
        "filled_avg_price": 100.5,
        "filled_at": "2026-08-16T09:31:00Z",  # day not in bars
        "filled_qty": 100,
    }
    bars = [
        _bar("2026-08-13", 99.0, 99.5, 98.8, 99.1),
        _bar("2026-08-14", 100.0, 101.0, 99.8, 100.9),
    ]
    r = analyze_order(order, bars)
    # no bar on 08-16 -> fall back to prior close = 100.9 (close of last bar)
    assert r["arrival_price"] == pytest.approx(100.9, abs=1e-6)
    assert r["vwap"] == pytest.approx(100.9, abs=1e-6)


# ---------------------------------------------------------------------------
# tca_overview
# ---------------------------------------------------------------------------

def test_overview_aggregates_by_symbol_and_side():
    rows = [
        {
            "symbol": "AAPL", "side": "buy", "qty": 100, "fill_price": 100.5,
            "slippage_arrival$": 5.0, "slippage_arrival_bps": 5.0,
            "slippage_vwap_bps": 4.0,
        },
        {
            "symbol": "AAPL", "side": "sell", "qty": 100, "fill_price": 100.0,
            "slippage_arrival$": -3.0, "slippage_arrival_bps": -3.0,
            "slippage_vwap_bps": -2.0,
        },
        {
            "symbol": "MSFT", "side": "buy", "qty": 200, "fill_price": 50.0,
            "slippage_arrival$": None, "slippage_arrival_bps": None,
            "slippage_vwap_bps": None,
        },
    ]
    o = tca_overview(rows, {})
    assert o["orders_analyzed"] == 3
    assert o["total_slippage"] == pytest.approx(2.0, abs=1e-6)  # 5 + (-3) + 0
    by_symbol = {s["symbol"]: s for s in o["by_symbol"]}
    assert by_symbol["AAPL"]["orders"] == 2
    assert by_symbol["AAPL"]["total_slippage"] == pytest.approx(2.0, abs=1e-6)
    assert by_symbol["MSFT"]["orders"] == 1
    # MSFT has no arrival bps -> avg bps is None, excluded from weighted avg
    assert by_symbol["MSFT"]["avg_slippage_bps"] is None
    by_side = {s["side"]: s for s in o["by_side"]}
    assert by_side["buy"]["orders"] == 2
    assert by_side["sell"]["orders"] == 1


def test_overview_empty():
    o = tca_overview([], {})
    assert o["orders_analyzed"] == 0
    assert o["total_slippage"] == 0
    assert o["avg_slippage_bps"] is None
    assert o["by_symbol"] == []
    assert o["by_side"] == []


def test_overview_avg_bps_is_notional_weighted():
    rows = [
        {
            "symbol": "A", "side": "buy", "qty": 100, "fill_price": 100.0,
            "slippage_arrival$": 1.0, "slippage_arrival_bps": 10.0,
        },
        {
            "symbol": "B", "side": "buy", "qty": 100, "fill_price": 100.0,
            "slippage_arrival$": 3.0, "slippage_arrival_bps": 30.0,
        },
    ]
    o = tca_overview(rows, {})
    # both notional 100*100=10000, avg = (10+30)/2 = 20
    assert o["avg_slippage_bps"] == pytest.approx(20.0, abs=1e-6)
    assert o["total_slippage"] == pytest.approx(4.0, abs=1e-6)


# ---------------------------------------------------------------------------
# endpoints (handler called directly)
# ---------------------------------------------------------------------------

class _FakeClient:
    def orders(self, status="all", limit=50, symbol=""):
        return [
            {
                "id": "o1",
                "symbol": "AAPL",
                "side": "buy",
                "filled_qty": 100,
                "filled_avg_price": 100.5,
                "filled_at": _FILL_AT,
            },
            {
                "id": "o2",
                "symbol": "MSFT",
                "side": "sell",
                "filled_qty": 50,
                "filled_avg_price": 99.8,
                "filled_at": _FILL_AT_LATER,
            },
        ]


class _EmptyClient:
    def orders(self, status="all", limit=50, symbol=""):
        return []


class _BrokenClient:
    def orders(self, status="all", limit=50, symbol=""):
        raise RuntimeError("broker down")


_BARS = {
    "AAPL": [_bar(f"{_FILL_DAY} 09:30", 100.0, 100.6, 99.9, 100.2)],
    "MSFT": [_bar(f"{_FILL_DAY} 09:30", 100.0, 100.3, 99.7, 100.1)],
}


@pytest.fixture
def app_main(monkeypatch):
    import app.main as main
    return main


def test_overview_endpoint(app_main, monkeypatch):
    monkeypatch.setattr("app.main._alpaca_client", lambda paper=None: _FakeClient())
    monkeypatch.setattr("app.main._tca_bars_for_symbol", lambda sym, days=30: _BARS.get(sym))
    body = app_main.api_tca_overview(days=30)
    assert body["orders_analyzed"] == 2
    assert body["total_filled_value"] == pytest.approx(100.5 * 100 + 99.8 * 50, abs=1e-6)
    assert body["by_symbol"]
    assert body["generated_at"]
    assert body["error"] is None


def test_orders_endpoint(app_main, monkeypatch):
    monkeypatch.setattr("app.main._alpaca_client", lambda paper=None: _FakeClient())
    monkeypatch.setattr("app.main._tca_bars_for_symbol", lambda sym, days=30: _BARS.get(sym))
    body = app_main.api_tca_orders(days=30)
    assert body["orders_analyzed"] == 2
    assert len(body["orders"]) == 2
    assert body["orders"][0]["symbol"] == "AAPL"
    assert body["orders"][0]["arrival_price"] == pytest.approx(100.0)


def test_overview_no_orders(app_main, monkeypatch):
    monkeypatch.setattr("app.main._alpaca_client", lambda paper=None: _EmptyClient())
    body = app_main.api_tca_overview(days=30)
    assert body["orders_analyzed"] == 0
    assert body["by_symbol"] == []
    assert body["by_side"] == []
    assert body["avg_slippage_bps"] is None


def test_overview_broken_alpaca_never_500(app_main, monkeypatch):
    monkeypatch.setattr("app.main._alpaca_client", lambda paper=None: _BrokenClient())
    body = app_main.api_tca_overview(days=30)
    assert body["orders_analyzed"] == 0
    assert body["error"]


def test_orders_broken_alpaca_never_500(app_main, monkeypatch):
    monkeypatch.setattr("app.main._alpaca_client", lambda paper=None: _BrokenClient())
    body = app_main.api_tca_orders(days=30)
    assert body["orders"] == []
    assert body["error"]
