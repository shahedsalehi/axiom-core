"""Portfolio policy + allocation (plan P1-1/P1-4).

The policy is the owner's philosophy as data, and the numbers here are the contract the
execution service will rely on, so each rule gets an explicit expected value rather than a
"looks sane" assertion.
"""

from __future__ import annotations

import pytest

from app.portfolio.allocation import book, row_value, snapshot
from app.portfolio.policy import (
    bucket_of,
    check,
    describe,
    instrument_allowed,
    load,
    normalize,
    save,
    size_position,
)


# --- policy document ---------------------------------------------------------------


def test_normalize_fills_every_default_and_keeps_overrides():
    pol = normalize({"risk": {"max_open_risk_pct": 3.0}})
    assert pol["risk"]["max_open_risk_pct"] == 3.0
    assert pol["risk"]["min_reward_risk"] == 2.0  # untouched default survives
    assert pol["buckets"]["core"]["target"] == 0.70
    assert pol["account"]["type"] == "cash"


def test_normalize_swaps_an_inverted_band_instead_of_blocking_everything():
    pol = normalize({"buckets": {"satellite": {"min": 0.30, "max": 0.10}}})
    assert pol["buckets"]["satellite"]["min"] == 0.10
    assert pol["buckets"]["satellite"]["max"] == 0.30


def test_policy_save_load_roundtrip_and_version_bump():
    saved = save({"buckets": {"satellite": {"max": 0.18}}})
    assert saved["version"] >= 1
    again = load()
    assert again["buckets"]["satellite"]["max"] == 0.18
    second = save({"risk": {"min_reward_risk": 2.5}})
    assert second["version"] == saved["version"] + 1
    assert second["buckets"]["satellite"]["max"] == 0.18  # merge, not replace


def test_bucket_of_uses_the_core_universe():
    assert bucket_of("VOO") == "core"
    assert bucket_of("XLE") == "satellite"


def test_instrument_policy_allows_long_options_and_refuses_nothing_valid():
    pol = normalize(None)
    ok, why = instrument_allowed(pol, "option_long_call")
    assert ok and why == ""
    ok, why = instrument_allowed(pol, "inverse_etf")
    assert ok
    ok, why = instrument_allowed(pol, "option_spread")
    assert not ok and "not executable" in why


# --- deterministic sizing ----------------------------------------------------------


def test_equity_size_is_risk_budget_bounded_and_capped():
    pol = normalize(None)
    # NAV 50k, satellite budget 0.75% = $375, entry 100 / stop 95 = $5 per share
    # ⇒ 75 shares by risk, but the 7% cap allows 35 ⇒ 35.
    sized = size_position(pol, {"symbol": "XLE", "entry": 100.0, "stop": 95.0}, 50_000)
    assert sized["qty"] == 35
    assert sized["risk_dollars"] == pytest.approx(175.0)
    assert sized["risk_pct_nav"] == pytest.approx(0.35)
    assert sized["position_pct_nav"] == pytest.approx(7.0)
    assert sized["reject_reason"] == ""


def test_equity_size_uses_the_risk_budget_when_it_is_the_binding_limit():
    pol = normalize(None)
    # entry 10 / stop 9 ⇒ $1 per share, $375 budget ⇒ 375 shares, cap 7% of 50k = $3,500
    # ⇒ 350 shares.
    sized = size_position(pol, {"symbol": "XLE", "entry": 10.0, "stop": 9.0}, 50_000)
    assert sized["qty"] == 350


def test_equity_size_refuses_without_a_stop():
    sized = size_position(normalize(None), {"symbol": "XLE", "entry": 100.0}, 50_000)
    assert sized["qty"] == 0 and "stop" in sized["reject_reason"]


def test_equity_size_refuses_when_one_share_does_not_fit():
    sized = size_position(normalize(None), {"symbol": "BRK.A", "entry": 700_000.0, "stop": 690_000.0}, 50_000)
    assert sized["qty"] < 1 and "risk budget" in sized["reject_reason"]


def test_option_size_is_the_premium():
    # NAV 50k, 0.75% = $375; premium 2.40 ⇒ $240 per contract ⇒ 1 contract, $240 at risk.
    sized = size_position(
        normalize(None),
        {"symbol": "AAPL", "instrument": "call", "entry": 200.0, "stop": 190.0},
        50_000,
        premium=2.40,
    )
    assert sized["contracts"] == 1
    assert sized["risk_dollars"] == pytest.approx(240.0)
    assert sized["risk_pct_nav"] == pytest.approx(0.48)


def test_option_size_refuses_a_premium_above_the_budget():
    sized = size_position(
        normalize(None),
        {"symbol": "AAPL", "instrument": "put"},
        50_000,
        premium=10.00,
    )
    assert sized["contracts"] == 0
    assert "exceeds" in sized["reject_reason"]


# --- the gate ----------------------------------------------------------------------


def _base(**over):
    proposal = {
        "bucket": "satellite",
        "instrument": "etf",
        "side": "long",
        "risk_pct_nav": 0.5,
        "position_pct_nav": 4.0,
        "rr": 2.5,
        "stop_atr": 1.6,
        "earnings_in_days": 40,
        "trades_this_week": 1,
        "bucket_after_pct": 15.0,
        "open_risk_after_pct": 1.2,
    }
    proposal.update(over)
    return proposal


def test_check_passes_a_sensible_satellite_trade():
    result = check(normalize(None), _base(), {})
    assert result["pass"] is True


def test_check_blocks_a_short_sale():
    result = check(normalize(None), _base(side="short"), {})
    assert result["pass"] is False
    assert any(c["rule"] == "short_selling" for c in result["checks"])


def test_check_blocks_risk_above_the_bucket_budget():
    result = check(normalize(None), _base(risk_pct_nav=1.5), {})
    assert result["pass"] is False
    assert any(c["rule"] == "risk_per_trade" for c in result["checks"])


def test_check_blocks_open_risk_above_the_book_limit():
    result = check(normalize(None), _base(open_risk_after_pct=9.0), {})
    assert result["pass"] is False
    assert any(c["rule"] == "max_open_risk" for c in result["checks"])


def test_check_blocks_an_earnings_date_inside_the_window():
    result = check(normalize(None), _base(earnings_in_days=3), {})
    assert result["pass"] is False
    assert any(c["rule"] == "earnings_window" for c in result["checks"])


def test_check_blocks_a_stop_inside_one_atr():
    result = check(normalize(None), _base(stop_atr=0.999), {})
    assert result["pass"] is False
    assert next(c["message"] for c in result["checks"] if c["rule"] == "stop_distance") == (
        "the stop is 0.999 ATR from entry. The minimum is 1 ATR."
    )


def test_check_blocks_poor_reward_risk():
    result = check(normalize(None), _base(rr=1.1), {})
    assert result["pass"] is False


def test_trade_budget_is_soft_by_default_and_warns_without_blocking():
    result = check(normalize(None), _base(trades_this_week=12), {})
    assert result["pass"] is True
    assert any(c["rule"] == "trade_budget" and c["severity"] == "warn" for c in result["checks"])


def test_trade_budget_blocks_when_the_operator_makes_it_hard():
    pol = normalize({"cadence": {"budget_is_soft": False}})
    result = check(pol, _base(trades_this_week=12), {})
    assert result["pass"] is False


def test_halted_book_blocks_everything():
    result = check(normalize(None), _base(), {"halted": True})
    assert result["pass"] is False


def test_describe_mentions_the_buckets_and_the_soft_budget():
    text = describe(normalize(None))
    assert "core" in text and "satellite" in text and "speculative" in text
    assert "NO short selling" in text


# --- allocation --------------------------------------------------------------------


def _rows():
    return [
        {"symbol": "VOO", "qty": 100, "avg_entry": 300.0, "bucket": "core", "status": "open", "tradable": False},
        {"symbol": "XLE", "qty": 100, "avg_entry": 90.0, "stop_plan": 85.0, "bucket": "satellite", "status": "open", "tradable": True},
        {"symbol": "ARKK", "qty": 20, "avg_entry": 50.0, "stop_plan": 45.0, "bucket": "speculative", "status": "open", "tradable": True},
        {"symbol": "OLD", "qty": 10, "avg_entry": 10.0, "status": "closed", "tradable": True},
    ]


def test_allocation_computes_buckets_and_ignores_closed_rows():
    snap = snapshot(_rows(), equity=100_000.0)
    assert snap["buckets"]["core"]["value"] == pytest.approx(30_000.0)
    assert snap["buckets"]["satellite"]["value"] == pytest.approx(9_000.0)
    assert snap["buckets"]["speculative"]["value"] == pytest.approx(1_000.0)
    assert snap["invested_pct"] == pytest.approx(40.0)
    assert snap["cash_pct"] == pytest.approx(60.0)
    # core is 30% vs a 70% target ⇒ under
    assert snap["buckets"]["core"]["status"] == "under"


def test_allocation_open_risk_comes_from_the_planned_stops():
    snap = snapshot(_rows(), equity=100_000.0)
    # XLE 100 * $5 = $500; ARKK 20 * $5 = $100 ⇒ $600 = 0.6% of NAV
    assert snap["open_risk_dollars"] == pytest.approx(600.0)
    assert snap["open_risk_pct"] == pytest.approx(0.6)


def test_core_drift_becomes_a_manual_suggestion_never_an_order():
    snap = snapshot(_rows(), equity=100_000.0)
    assert snap["suggestions"], "a 40pp core shortfall must produce a suggestion"
    idea = snap["suggestions"][0]
    assert idea["bucket"] == "core" and idea["manual"] is True and idea["action"] == "buy"
    assert "Questrade" in idea["message"]


def test_external_holding_count_is_reported():
    snap = snapshot(_rows(), equity=100_000.0)
    assert snap["external_holdings"] == 1


def test_cad_rows_are_converted_with_the_supplied_rate():
    rows = [{"symbol": "XIC.TO", "qty": 100, "avg_entry": 30.0, "currency": "CAD", "bucket": "core", "status": "open"}]
    assert row_value(rows[0], fx_cad_usd=0.73) == pytest.approx(2190.0)
    snap = snapshot(rows, equity=10_000.0, fx_cad_usd=0.73)
    assert snap["buckets"]["core"]["value"] == pytest.approx(2190.0)


def test_empty_book_is_explicit_not_a_crash():
    snap = snapshot([], equity=0.0)
    assert snap["nav"] == 0.0 and "note" in snap


def test_book_shape_feeds_the_policy_gate():
    b = book(_rows(), equity=100_000.0)
    assert b["equity"] == 100_000.0
    assert b["buckets_pct"]["satellite"] == pytest.approx(9.0)
    assert b["open_risk_pct"] == pytest.approx(0.6)
    assert len(b["positions"]) == 3


# --- setup scorecard (plan P5-1) ----------------------------------------------------


def test_scorecard_reports_win_rate_with_an_interval_and_n():
    from app.portfolio.setups import scorecard

    class FakeLedger:
        def list(self, status=None, owner=None, limit=100):
            rows = []
            for r in (2.0, 1.5, -1.0, 2.5):
                rows.append({"setup_type": "pullback_in_uptrend", "r_multiple": r, "status": "closed", "closed_at": 10**10})
            for r in (-1.0, -1.0):
                rows.append({"setup_type": "breakout_base", "r_multiple": r, "status": "closed", "closed_at": 10**10})
            return rows

    stats = scorecard(FakeLedger(), now=10**10)
    pull = stats["by_setup"]["pullback_in_uptrend"]
    assert pull["n"] == 4 and pull["wins"] == 3
    assert pull["win_rate"] == pytest.approx(0.75)
    assert pull["win_rate_ci"][0] < 0.75 < pull["win_rate_ci"][1]
    assert pull["avg_r"] == pytest.approx(1.25)
    assert pull["small_sample"] is True


def test_scorecard_demotes_only_a_large_enough_negative_sample():
    from app.portfolio.setups import scorecard

    class FakeLedger:
        def list(self, status=None, owner=None, limit=100):
            return [{"setup_type": "bad", "r_multiple": -1.0, "status": "closed", "closed_at": 10**10}] * 21

    stats = scorecard(FakeLedger(), now=10**10)
    assert stats["demoted"] == ["bad"]
    assert stats["by_setup"]["bad"]["demoted"] is True
