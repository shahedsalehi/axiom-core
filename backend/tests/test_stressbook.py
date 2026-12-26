"""Tests for the live-book stress tests & scenario analysis (feature #22).

Pure logic tests drive ``app.stressbook`` with canned position/equity dicts —
no network and no Alpaca. The endpoint tests call the handlers directly with a
fake Alpaca client (matching ``test_correlation.py`` / ``test_risk.py`` style)
so they run without any live brokerage.
"""

from __future__ import annotations

import pytest

from app import stressbook as sb
from app.schemas import StressBookRequest


# --- scenario parsing ------------------------------------------------------

def test_parse_symbol_scenario():
    d = sb._parse_scenario("SPY -5%")
    assert d["kind"] == "symbol"
    assert d["symbol"] == "SPY"
    assert d["pct"] == -5.0


def test_parse_uniform_scenario():
    d = sb._parse_scenario("broad market -10%")
    assert d["kind"] == "uniform"
    assert d["pct"] == -10.0


def test_parse_crash_scenario():
    d = sb._parse_scenario("crash -20%")
    assert d["kind"] == "uniform"
    assert d["pct"] == -20.0


def test_parse_stop_gap_scenario():
    d = sb._parse_scenario("all stops gap through")
    assert d["kind"] == "stop_gap"


def test_parse_risk_off_scenario():
    d = sb._parse_scenario("risk-off -15%")
    assert d["kind"] == "sector_map"


def test_parse_sector_beta_scenario():
    d = sb._parse_scenario("sector beta hit -8%")
    assert d["kind"] == "sector"
    assert d["pct"] == -8.0


def test_parse_unparseable_falls_back():
    d = sb._parse_scenario("rates +100bp")
    assert d["kind"] == "uniform"
    assert d["pct"] == -10.0
    assert "Could not parse" in d["note"]


def test_default_scenario_defs_include_builtins():
    defs = sb.default_scenario_defs()
    names = [d["name"] for d in defs]
    assert "broad market -10%" in names
    assert "SPY -5%" in names
    assert "sector beta hit -8%" in names
    assert "risk-off -15%" in names
    assert "all stops gap through" in names


# --- evaluation ------------------------------------------------------------

POSITIONS = [
    {"symbol": "AAPL", "qty": 100, "market_value": 20_000.0, "current_price": 200.0, "avg_entry_price": 190.0, "side": "long"},
    {"symbol": "MSFT", "qty": 50, "market_value": 20_000.0, "current_price": 400.0, "avg_entry_price": 380.0, "side": "long"},
    {"symbol": "SPY", "qty": -10, "market_value": 5_000.0, "current_price": 500.0, "avg_entry_price": 480.0, "side": "short"},
]

EQUITY = 100_000.0


def test_default_scenarios_produce_expected_keys():
    rows = sb._position_rows(POSITIONS)
    results = sb._evaluate_scenarios(sb.default_scenario_defs(), rows, EQUITY, {}, {})
    assert len(results) == 5
    for s in results:
        assert set(s) == {"name", "projected_pnl", "projected_pnl_pct", "positions_at_risk", "note"}
        assert isinstance(s["projected_pnl"], float)
        assert isinstance(s["projected_pnl_pct"], float)
        # F8: positions_at_risk now counts positions projected to LOSE in the
        # scenario (pnl < 0). A short that gains on a market drop (SPY short
        # gains when the market falls) is not at risk, so the market-drop
        # scenarios keep 2 at risk; only the stop-gap scenario (a loss for
        # every position) puts all three at risk.
        assert s["positions_at_risk"] == (3 if s["name"] == "all stops gap through" else 2)


def test_uniform_shock_math_long_and_short():
    # net delta +35k (AAPL+MSFT long, SPY short); -10% -> -$3,500 / -3.5%
    rows = sb._position_rows(POSITIONS)
    results = sb._evaluate_scenarios([{"name": "x", "kind": "uniform", "pct": -10.0, "note": ""}], rows, EQUITY, {}, {})
    r = results[0]
    assert r["projected_pnl"] == pytest.approx(-3500.0)
    assert r["projected_pnl_pct"] == pytest.approx(-3.5)


def test_short_position_gains_on_market_drop():
    # a -5% drop gains the short: +250 on the SPY short alone
    rows = sb._position_rows(POSITIONS)
    spy_only = [r for r in rows if r["symbol"] == "SPY"]
    results = sb._evaluate_scenarios([{"name": "x", "kind": "uniform", "pct": -5.0, "note": ""}], spy_only, EQUITY, {}, {})
    assert results[0]["projected_pnl"] == pytest.approx(250.0)


def test_beta_map_scales_uniform_shock():
    # A price map WITH SPY lets _betas_to_index compute real betas (F1): the
    # beta-scaled shock for a high-beta symbol then differs from a low-beta
    # symbol, instead of everything silently falling back to beta 1.0.
    spy = [100.0, 102.0, 99.0, 103.0, 106.0]
    price_map = {
        "SPY": spy,
        "AAPL": [100.0, 103.0, 98.5, 104.5, 109.0],  # tracks SPY ~1.5x
        "MSFT": [100.0, 101.0, 99.5, 101.5, 103.0],  # tracks SPY ~0.5x
    }
    betas = sb._betas_to_index(price_map, ref="SPY")
    assert betas["SPY"] == 1.0
    assert betas["AAPL"] > betas["MSFT"]
    assert betas["AAPL"] > 1.0
    assert betas["MSFT"] < 1.0

    defn = [{"name": "u", "kind": "uniform", "pct": -10.0, "note": ""}]
    rows = sb._position_rows(POSITIONS)
    scaled = sb._evaluate_scenarios(defn, rows, EQUITY, betas, {})[0]
    flat = sb._evaluate_scenarios(defn, rows, EQUITY, {}, {})[0]
    # the SPY-referenced beta map is actually used: outcome differs from the
    # uniform fallback (all betas 1.0)
    assert scaled["projected_pnl"] != flat["projected_pnl"]
    expected = (20000.0 * -10.0 * betas["AAPL"] + 20000.0 * -10.0 * betas["MSFT"] + 5000.0 * 10.0) / 100.0
    assert scaled["projected_pnl"] == pytest.approx(expected, abs=1e-4)


def test_stop_gap_uses_default_distance():
    rows = sb._position_rows(POSITIONS)
    results = sb._evaluate_scenarios([{"name": "stops", "kind": "stop_gap", "note": ""}], rows, EQUITY, {}, {})
    r = results[0]
    # each position loses 8% of its market value: 1600 + 1600 + 400 = 3600
    assert r["projected_pnl"] == pytest.approx(-3600.0)
    assert r["projected_pnl_pct"] == pytest.approx(-3.6)


def test_stop_gap_uses_known_stop_distance():
    rows = sb._position_rows(POSITIONS)
    # AAPL stop sits 5% below current -> 1000 loss for AAPL
    results = sb._evaluate_scenarios(
        [{"name": "stops", "kind": "stop_gap", "note": ""}],
        rows, EQUITY, {}, {"AAPL": 5.0},
    )
    # AAPL -1000, MSFT -1600, SPY -400
    assert results[0]["projected_pnl"] == pytest.approx(-3000.0)


def test_expected_shortfall_is_a_number():
    results = sb._evaluate_scenarios(sb.default_scenario_defs(), sb._position_rows(POSITIONS), EQUITY, {}, {})
    es = sb._expected_shortfall(results, EQUITY)
    assert isinstance(es["projected_pnl"], float)
    assert isinstance(es["projected_pnl_pct"], float)
    assert es["n_scenarios"] >= 1
    assert es["projected_pnl_pct"] < 0
    # dollars should match percent * equity
    assert es["projected_pnl"] == pytest.approx(es["projected_pnl_pct"] * EQUITY / 100.0)


def test_expected_shortfall_empty_is_graceful():
    es = sb._expected_shortfall([], EQUITY)
    assert es["projected_pnl"] is None
    assert es["projected_pnl_pct"] is None
    assert es["n_scenarios"] == 0


# --- stress_book fetch + empty states --------------------------------------

class _FakeClient:
    configured = True

    def positions(self):
        return [dict(p) for p in POSITIONS]

    def account(self):
        return {"equity": EQUITY}

    def orders(self, status="all", limit=50, symbol=""):
        return []


class _UnconfiguredClient(_FakeClient):
    configured = False


class _EmptyBookClient(_FakeClient):
    def positions(self):
        return []


class _BrokenClient(_FakeClient):
    def positions(self):
        raise RuntimeError("broker down")


@pytest.fixture
def app_main():
    import app.main as main

    return main


def _patch_book(monkeypatch, client):
    monkeypatch.setattr("app.data.alpaca.make_client", lambda paper=None: client)
    monkeypatch.setattr("app.correlation.price_map_for_symbols", lambda symbols, days=60: {})


@pytest.fixture
def patch_book(monkeypatch):
    return lambda client: _patch_book(monkeypatch, client)


def test_stress_book_full_payload(patch_book):
    patch_book(_FakeClient())
    body = sb.stress_book(paper=None)
    assert body["scenarios"]
    assert body["equity"] == pytest.approx(EQUITY)
    assert body["book"]["n_positions"] == 3
    assert body["book"]["gross_exposure"] == pytest.approx(45_000.0)
    assert body["expected_shortfall"]["projected_pnl_pct"] is not None
    assert body["note"]
    for s in body["scenarios"]:
        assert s["name"] and s["projected_pnl"] is not None


def test_stress_book_custom_scenarios(patch_book):
    patch_book(_FakeClient())
    body = sb.stress_book(paper=None, scenarios=["SPY -5%", "all stops gap through"])
    assert len(body["scenarios"]) == 2
    assert body["scenarios"][0]["name"] == "SPY -5%"
    assert body["scenarios"][1]["name"] == "all stops gap through"
    assert body["scenarios"][1]["projected_pnl"] < 0


def test_stress_book_fetches_spy_with_symbols(monkeypatch):
    # stress_book fetches the held symbols PLUS SPY before beta scaling (F1):
    # without the reference series in the price map, _betas_to_index can never
    # compute anything and every scenario silently degrades to a uniform shock.
    spy = [100.0, 102.0, 99.0, 103.0, 106.0]
    price_map = {
        "SPY": spy,
        "AAPL": [100.0, 103.0, 98.5, 104.5, 109.0],
        "MSFT": [100.0, 101.0, 99.5, 101.5, 103.0],
    }
    fetched = {}

    def fake_price_map(symbols, days=60):
        fetched["symbols"] = list(symbols)
        return {s: price_map[s] for s in symbols if s in price_map}

    monkeypatch.setattr("app.data.alpaca.make_client", lambda paper=None: _FakeClient())
    monkeypatch.setattr("app.correlation.price_map_for_symbols", fake_price_map)
    body = sb.stress_book(paper=None)
    assert "SPY" in fetched["symbols"]
    assert "AAPL" in fetched["symbols"]
    assert "MSFT" in fetched["symbols"]
    assert body["equity"] == pytest.approx(EQUITY)
    assert len(body["scenarios"]) == 5


def test_unconfigured_brokerage_graceful(patch_book):
    patch_book(_UnconfiguredClient())
    body = sb.stress_book(paper=None)
    assert body["scenarios"] == []
    assert body["equity"] is None
    assert "note" in body


def test_empty_book_graceful(patch_book):
    patch_book(_EmptyBookClient())
    body = sb.stress_book(paper=None)
    assert body["scenarios"] == []
    assert "note" in body


def test_broken_client_graceful(patch_book):
    patch_book(_BrokenClient())
    body = sb.stress_book(paper=None)
    assert body["scenarios"] == []
    assert "note" in body


# --- endpoints -------------------------------------------------------------

def test_get_endpoint_defaults(app_main, patch_book):
    patch_book(_FakeClient())
    body = app_main.api_risk_stressbook(paper=None)
    for key in ("scenarios", "expected_shortfall", "book", "equity", "note", "generated_at"):
        assert key in body
    assert len(body["scenarios"]) == 5
    assert body["expected_shortfall"]["projected_pnl_pct"] is not None


def test_post_endpoint_custom(app_main, patch_book):
    patch_book(_FakeClient())
    body = app_main.api_risk_stressbook_custom(StressBookRequest(paper=None, scenarios=["crash -20%"]))
    assert len(body["scenarios"]) == 1
    assert body["scenarios"][0]["projected_pnl"] is not None


def test_endpoint_unconfigured_graceful(app_main, patch_book):
    patch_book(_UnconfiguredClient())
    body = app_main.api_risk_stressbook(paper=None)
    assert body["scenarios"] == []
    assert body["equity"] is None
    assert "note" in body