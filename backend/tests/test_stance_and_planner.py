"""Allocation stance and the weekly planner (review #2 Q2-6/Q2-7).

Both are pure policy functions: the tests pin the numbers (the bar formula, the three-session
hysteresis, the daily cap) rather than asserting that something "looks right".
"""

from __future__ import annotations

import pytest

from app.portfolio import planner, stance


# --- stance ------------------------------------------------------------------------


def test_the_stance_maps_evidence_to_a_label_and_targets():
    label, reasons = stance.propose(regime="risk_on", drawdown_pct=0.0, opportunity_count=6)
    assert label == "offense" and reasons
    label, _ = stance.propose(regime="risk_off", drawdown_pct=7.0, opportunity_count=0)
    assert label == "defense"


def test_hysteresis_needs_three_sessions_to_flip():
    import tempfile

    from app.core import db

    # isolated database so the streak is deterministic
    import os

    old = os.environ.get("AXIOM_DATABASE_URL")
    tmp = tempfile.mkdtemp()
    os.environ["AXIOM_DATABASE_URL"] = "sqlite:///" + (tmp + "/a.db").replace("\\", "/")
    try:
        with db.connect_ready() as conn:
            db.init_schema(conn)
        first = stance.evaluate(regime="risk_off", drawdown_pct=8.0, opportunity_count=0, advance=True)
        assert first["stance"] == "neutral"  # one session is not enough
        stance.evaluate(regime="risk_off", drawdown_pct=8.0, opportunity_count=0, advance=True)
        third = stance.evaluate(regime="risk_off", drawdown_pct=8.0, opportunity_count=0, advance=True)
        assert third["stance"] == "defense" and third["changed"] is True
        # one risk-on day does not flip it back
        fourth = stance.evaluate(regime="risk_on", opportunity_count=8, advance=True)
        assert fourth["stance"] == "defense"
    finally:
        if old is None:
            os.environ.pop("AXIOM_DATABASE_URL", None)
        else:
            os.environ["AXIOM_DATABASE_URL"] = old


def test_defense_scales_risk_down_and_mutes_speculation():
    defense = stance.STANCES["defense"]
    assert defense["risk_multiplier"] < stance.STANCES["neutral"]["risk_multiplier"]
    assert defense["speculative"] <= 0.02
    assert defense["core"] == 0.90


def test_describe_is_one_line_with_the_hard_numbers():
    text = stance.describe(
        {"stance": "defense", "proposed": "defense", "streak": 0, "needs": 3, "targets": stance.STANCES["defense"], "risk_multiplier": 0.5, "reasons": ["risk-off"]}
    )
    assert "Stance: defense" in text and "90%" in text and "x0.5" in text


# --- planner -----------------------------------------------------------------------


def test_the_bar_rises_quadratically_as_the_budget_is_spent():
    assert planner.bar_for(0, 10, 0.2) == 0.2
    assert planner.bar_for(5, 10, 0.2) == 0.45
    assert planner.bar_for(9, 10, 0.2) == 0.722


def test_the_daily_cap_spreads_the_budget():
    result = planner.plan([], used=4, limit=10, days_left=3)
    # remaining 6 over 3 days + 1
    assert result["per_day"] == 3
    assert result["remaining"] == 6


def test_a_candidate_below_the_rising_bar_is_cut_with_a_reason():
    cands = [
        {"symbol": "XLE", "setup_type": "pullback_in_uptrend", "score": 1.2, "conviction": "medium"},
    ]
    weak = [{"symbol": "XLE", "setup_type": "pullback_in_uptrend", "expectancy_r": 0.3, "conviction": "low"}]
    result = planner.plan(weak, used=9, limit=10, days_left=1)
    assert result["shortlist"] == []
    assert "below today's bar" in result["cut"][0]["reason"]
    strong = planner.plan(cands, used=0, limit=10, days_left=5)
    assert strong["shortlist"] and strong["shortlist"][0]["symbol"] == "XLE"


def test_the_planner_ranks_by_measured_expectancy_when_available():
    stats = {"by_setup": {"pullback_in_uptrend": {"expectancy_r": 0.8}}}
    cands = [
        {"symbol": "A", "setup_type": "pullback_in_uptrend", "score": 0.5, "conviction": "high"},
        {"symbol": "B", "setup_type": "other", "score": 0.5, "conviction": "high"},
    ]
    result = planner.plan(cands, used=0, limit=10, days_left=5, setup_stats=stats)
    # A's expectancy comes from the measured setup (0.8 x 1.25).
    assert result["shortlist"][0]["symbol"] == "A"
    assert result["shortlist"][0]["expectancy_source"] == "setup_stats"
    assert result["shortlist"][1]["expectancy_source"] == "unmeasured"
    assert result["shortlist"][1]["expectancy_r"] is None
    assert result["shortlist"][1]["planned_r"] is None
    assert "lack measured expectancy" in planner.describe(result)


def test_a_spent_budget_still_never_blocks_an_approval():
    cands = [{"symbol": "A", "setup_type": "x", "score": 5.0, "conviction": "high"}]
    result = planner.plan(cands, used=10, limit=10, days_left=2)
    assert result["shortlist"] == []
    assert "soft" in result["cut"][0]["reason"]
    assert planner.plan(cands, used=10, limit=10, days_left=2, enabled=False)["shortlist"][0]["symbol"] == "A"


# --- swap advice (Q3-4) --------------------------------------------------------------


def test_a_swap_is_proposed_only_when_the_bucket_is_full_and_the_edge_is_real():
    from app.portfolio.swap import advise

    stats = {"by_setup": {"pullback_in_uptrend": {"expectancy_r": 0.8}, "breakout_base": {"expectancy_r": 0.2}}}
    positions = [{"ledger_id": "L1", "symbol": "OLD", "health": 50, "setup_type": "breakout_base"}]
    cand = [{"symbol": "NEW", "setup_type": "pullback_in_uptrend", "bucket": "satellite", "expectancy_r": 0.8}]
    # bucket has room and the bar is low: a swap is not needed
    assert advise(cand, positions, bucket_pct={"satellite": 5.0}, bucket_max=0.2, bar_r=0.2, setup_stats=stats) == []
    # bucket full: NEW 0.8 vs OLD 0.2*0.5=0.1 -> edge 0.7 > 0.3
    proposals = advise(cand, positions, bucket_pct={"satellite": 20.0}, bucket_max=0.2, setup_stats=stats)
    assert proposals and proposals[0]["candidate"]["symbol"] == "NEW"
    assert proposals[0]["counts_as"] == 2
    assert proposals[0]["edge_r"] == pytest.approx(0.7)


def test_a_thin_edge_does_not_justify_two_trades():
    from app.portfolio.swap import advise

    stats = {"by_setup": {"a": {"expectancy_r": 0.5}, "b": {"expectancy_r": 0.45}}}
    positions = [{"ledger_id": "L1", "symbol": "OLD", "health": 90, "setup_type": "b"}]
    cand = [{"symbol": "NEW", "setup_type": "a", "bucket": "satellite", "expectancy_r": 0.5}]
    assert advise(cand, positions, bucket_pct={"satellite": 20.0}, bucket_max=0.2, setup_stats=stats) == []
