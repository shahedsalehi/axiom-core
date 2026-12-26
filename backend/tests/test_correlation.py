"""Tests for the correlation & concentration monitor (feature #21).

Pure logic tests drive ``app.correlation`` with canned position/price dicts —
no network and no Alpaca. The endpoint test calls the handler directly with a
fake Alpaca client (matching ``test_risk.py``'s style).
"""

from __future__ import annotations

import pytest

from app import correlation as corr


# --- position_summary ------------------------------------------------------

def test_position_summary_basic():
    positions = [
        {"symbol": "AAPL", "qty": 10, "market_value": 20_000.0},
        {"symbol": "MSFT", "qty": 5, "market_value": 10_000.0},
    ]
    res = corr.position_summary(positions, equity=100_000.0)
    assert res["n_positions"] == 2
    assert res["total_invested"] == pytest.approx(30_000.0)
    assert {p["symbol"] for p in res["positions"]} == {"AAPL", "MSFT"}
    assert res["positions"][0]["sector"] == "Technology"
    assert res["positions"][0]["pct_of_equity"] == pytest.approx(20.0)
    assert res["name_concentration"] == []
    assert res["alerts"] == []


def test_position_summary_concentration_alert_at_cap():
    # single name at 25% of a $100k account > 20% cap -> alert
    positions = [{"symbol": "NVDA", "qty": 25, "market_value": 25_000.0}]
    res = corr.position_summary(positions, equity=100_000.0, name_cap_pct=20.0)
    assert len(res["name_concentration"]) == 1
    a = res["name_concentration"][0]
    assert a["symbol"] == "NVDA"
    assert a["alert"] is True
    assert a["pct"] == pytest.approx(25.0)
    assert "NVDA" in a["message"]
    assert res["alerts"] == res["name_concentration"]


def test_position_summary_no_alert_below_cap():
    positions = [{"symbol": "NVDA", "qty": 10, "market_value": 10_000.0}]
    res = corr.position_summary(positions, equity=100_000.0, name_cap_pct=20.0)
    assert res["name_concentration"] == []


def test_position_summary_unknown_sector_is_other():
    positions = [{"symbol": "ZZZZ", "qty": 1, "market_value": 5_000.0}]
    res = corr.position_summary(positions, equity=100_000.0)
    assert res["positions"][0]["sector"] == "Other"


def test_position_summary_empty_no_crash():
    res = corr.position_summary([], equity=100_000.0)
    assert res["n_positions"] == 0
    assert res["positions"] == []
    assert res["alerts"] == []


def test_position_summary_none_equity_no_crash():
    res = corr.position_summary([{"symbol": "AAPL", "qty": 1, "market_value": 5_000.0}], equity=None)
    assert res["positions"][0]["pct_of_equity"] is None
    assert res["alerts"] == []


# --- sector_exposure -------------------------------------------------------

def test_sector_exposure_aggregation_and_flagging():
    positions = [
        {"symbol": "AAPL", "market_value": 20_000.0},   # Technology
        {"symbol": "MSFT", "market_value": 15_000.0},   # Technology -> 35% combined
        {"symbol": "JPM", "market_value": 5_000.0},     # Financials
        {"symbol": "ZZZZ", "market_value": 5_000.0},    # Other
    ]
    res = corr.sector_exposure(positions, equity=100_000.0, sector_cap_pct=30.0)
    by = {s["sector"]: s for s in res["sectors"]}
    assert by["Technology"]["market_value"] == pytest.approx(35_000.0)
    assert by["Technology"]["pct"] == pytest.approx(35.0)
    assert by["Financials"]["pct"] == pytest.approx(5.0)
    assert by["Other"]["pct"] == pytest.approx(5.0)
    assert res["top_sector"] == "Technology"
    # Technology at 35% > 30% cap -> flagged
    tech_alert = [a for a in res["alerts"] if a["sector"] == "Technology"]
    assert len(tech_alert) == 1
    assert tech_alert[0]["alert"] is True


def test_sector_exposure_no_flag_below_cap():
    positions = [{"symbol": "AAPL", "market_value": 20_000.0}]
    res = corr.sector_exposure(positions, equity=100_000.0, sector_cap_pct=30.0)
    assert res["sectors"][0]["alert"] is False
    assert res["alerts"] == []


def test_sector_exposure_empty_no_crash():
    res = corr.sector_exposure([], equity=100_000.0)
    assert res["sectors"] == []
    assert res["n_sectors"] == 0
    assert res["top_sector"] is None


# --- correlation_matrix ----------------------------------------------------

def _price_map(pairs):
    return {sym: [float(v) for v in vals] for sym, vals in pairs.items()}


def test_correlation_perfectly_correlated():
    pm = {"A": [1, 2, 3, 4, 5], "B": [2, 4, 6, 8, 10]}
    res = corr.correlation_matrix(["A", "B"], pm)
    assert res["symbols"] == ["A", "B"]
    assert res["matrix"][0][1] == pytest.approx(1.0)
    assert res["matrix"][1][0] == pytest.approx(1.0)


def test_correlation_anti_correlated():
    pm = {"A": [1, 2, 3, 4, 5], "B": [5, 4, 3, 2, 1]}
    res = corr.correlation_matrix(["A", "B"], pm)
    assert res["matrix"][0][1] == pytest.approx(-1.0)


def test_correlation_length_mismatch_handled():
    # B is shorter; overlapping tail (last min-len points) still correlates
    pm = {"A": [1, 2, 3, 4, 5, 6, 7], "B": [2, 4, 6, 8]}
    res = corr.correlation_matrix(["A", "B"], pm)
    # A's tail [4,5,6,7] vs B [2,4,6,8] -> perfectly correlated
    assert res["matrix"][0][1] == pytest.approx(1.0)
    assert res["n_bars"] >= 4


def test_correlation_missing_symbol_no_crash():
    res = corr.correlation_matrix(["A", "B"], {"A": [1, 2, 3]})
    assert res["matrix"][0][1] is None
    assert res["matrix"][1][0] is None


def test_correlation_empty_no_crash():
    res = corr.correlation_matrix([], {})
    assert res["symbols"] == []
    assert res["matrix"] == []
    assert res["n_bars"] == 0


def test_correlation_zero_variance_no_crash():
    pm = {"A": [3, 3, 3, 3], "B": [1, 2, 3, 4]}
    res = corr.correlation_matrix(["A", "B"], pm)
    assert res["matrix"][0][1] is None  # A has no variance -> undefined


# --- high_correlations -----------------------------------------------------

def test_high_correlations_threshold():
    mat = {"symbols": ["A", "B", "C"], "matrix": [[1, 0.95, 0.2], [0.95, 1, -0.85], [0.2, -0.85, 1]]}
    pairs = corr.high_correlations(mat, threshold=0.8)
    assert len(pairs) == 2
    by = {(p["a"], p["b"]): p for p in pairs}
    assert by[("A", "B")]["corr"] == pytest.approx(0.95)
    assert by[("A", "B")]["direction"] == "same"
    assert by[("B", "C")]["direction"] == "opposite"
    # sorted by |corr| descending -> A,B (0.95) before B,C (0.85)
    assert pairs[0]["a"] == "A" and pairs[0]["b"] == "B"


def test_high_correlations_none_above_threshold():
    mat = {"symbols": ["A", "B"], "matrix": [[1, 0.3], [0.3, 1]]}
    assert corr.high_correlations(mat, threshold=0.8) == []


def test_high_correlations_empty_matrix():
    mat = {"symbols": [], "matrix": []}
    assert corr.high_correlations(mat) == []


# --- endpoint --------------------------------------------------------------

class _FakeClient:
    configured = True

    def account(self):
        return {"equity": 100_000.0}

    def positions(self):
        return [
            {"symbol": "AAPL", "qty": 10, "market_value": 25_000.0},
            {"symbol": "MSFT", "qty": 5, "market_value": 10_000.0},
        ]


class _UnconfiguredClient(_FakeClient):
    configured = False


class _BrokenClient(_FakeClient):
    def positions(self):
        raise RuntimeError("broker down")


@pytest.fixture
def app_main():
    import app.main as main

    return main


def test_endpoint_returns_structure(app_main, monkeypatch):
    monkeypatch.setattr("app.main._alpaca_client", lambda paper=None: _FakeClient())
    # stub price fetch to avoid network in tests
    monkeypatch.setattr(
        "app.correlation.price_map_for_symbols",
        lambda symbols, days=60: {s: [1.0, 2.0, 3.0, 4.0, 5.0] for s in symbols},
    )
    body = app_main.api_risk_correlation(days=60)
    for key in (
        "position_summary",
        "sector_exposure",
        "correlation_matrix",
        "high_correlations",
        "concentration_alerts",
        "equity",
        "generated_at",
    ):
        assert key in body
    assert body["equity"] == pytest.approx(100_000.0)
    assert body["position_summary"]["n_positions"] == 2
    # AAPL at 25% > 20% name cap -> a concentration alert
    assert any(a["symbol"] == "AAPL" for a in body["concentration_alerts"])


def test_endpoint_unconfigured_graceful(app_main, monkeypatch):
    monkeypatch.setattr("app.main._alpaca_client", lambda paper=None: _UnconfiguredClient())
    body = app_main.api_risk_correlation(days=60)
    assert body["equity"] is None
    assert body["position_summary"]["n_positions"] == 0
    assert "note" in body


def test_endpoint_never_500s_on_alpaca_error(app_main, monkeypatch):
    monkeypatch.setattr("app.main._alpaca_client", lambda paper=None: _BrokenClient())
    body = app_main.api_risk_correlation(days=60)
    assert body["equity"] is None
    assert "note" in body
