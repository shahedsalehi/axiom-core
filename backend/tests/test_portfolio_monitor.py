"""Position monitor rules (plan P2-6).

Every rule is deterministic, so each gets a direct test: the monitor is what runs at 15:45
without an LLM, and "no stop at the broker" must never depend on a model noticing it.
"""

from __future__ import annotations

import time

from app.portfolio.monitor import evaluate, unprotected_symbols


def _row(**over):
    row = {
        "id": "L1",
        "symbol": "XLE",
        "qty": 100,
        "avg_entry": 100.0,
        "stop_plan": 95.0,
        "target_plan": 120.0,
        "bucket": "satellite",
        "status": "open",
        "tradable": True,
        "horizon_days": 15,
        "opened_at": time.time() - 86400,
    }
    row.update(over)
    return row


def test_a_quiet_position_produces_no_flags():
    result = evaluate([_row()], quotes={"XLE": 103.0}, stop_symbols={"XLE"})
    assert result["flags"] == [] and result["critical"] == 0


def test_a_missing_broker_stop_is_critical():
    result = evaluate([_row()], quotes={"XLE": 103.0}, stop_symbols=set())
    assert result["critical"] == 1
    flag = result["flags"][0]
    assert flag["rule"] == "no_broker_stop" and flag["suggest"]["action"] == "replace_stop"


def test_a_stop_breach_is_critical():
    result = evaluate([_row()], quotes={"XLE": 94.0}, stop_symbols={"XLE"})
    assert any(f["rule"] == "stop_hit" and f["severity"] == "critical" for f in result["flags"])


def test_a_target_hit_is_a_warning_with_a_close_suggestion():
    result = evaluate([_row()], quotes={"XLE": 121.0}, stop_symbols={"XLE"})
    flag = [f for f in result["flags"] if f["rule"] == "target_hit"][0]
    assert flag["severity"] == "warn" and flag["suggest"]["action"] == "close"


def test_time_stop_fires_only_when_the_trade_has_not_worked():
    stale = _row(opened_at=time.time() - 30 * 86400)
    result = evaluate([stale], quotes={"XLE": 101.0}, stop_symbols={"XLE"})
    assert any(f["rule"] == "time_stop" for f in result["flags"])
    # ...but a trade that is up >0.5R is left alone even when old
    winner = _row(opened_at=time.time() - 30 * 86400)
    result2 = evaluate([winner], quotes={"XLE": 108.0}, stop_symbols={"XLE"})
    assert not any(f["rule"] == "time_stop" for f in result2["flags"])


def test_earnings_inside_three_days_is_flagged():
    result = evaluate([_row()], quotes={"XLE": 103.0}, stop_symbols={"XLE"}, earnings_in_days={"XLE": 2})
    flag = [f for f in result["flags"] if f["rule"] == "earnings_ahead"][0]
    assert flag["severity"] == "warn"


def test_one_r_proposes_breakeven_and_two_r_proposes_a_trail():
    at_one_r = evaluate([_row()], quotes={"XLE": 105.0}, stop_symbols={"XLE"})
    assert any(f["rule"] == "trail_to_breakeven" and f["suggest"]["stop"] == 100.0 for f in at_one_r["flags"])
    at_two_r = evaluate([_row()], quotes={"XLE": 111.0}, stop_symbols={"XLE"})
    assert any(f["rule"] == "trail_atr" for f in at_two_r["flags"])


def test_an_option_position_is_not_flagged_for_a_missing_stop():
    option = _row(instrument="option", occ="AAPL260116C00200000", stop_plan=None, premium=2.4, tradable=True)
    result = evaluate([option], quotes={"XLE": 100.0}, stop_symbols=set())
    assert not any(f["rule"] == "no_broker_stop" for f in result["flags"])


def test_option_decay_fires_at_half_the_premium_and_near_expiry():
    option = _row(
        id="O1",
        symbol="AAPL260116C00200000",
        instrument="option",
        premium=2.4,
        avg_entry=2.4,
        stop_plan=None,
        target_plan=None,
        tradable=True,
    )
    half = evaluate([option], quotes={"AAPL260116C00200000": 1.1}, stop_symbols=set())
    assert any(f["rule"] == "long_option_decay" for f in half["flags"])
    near = evaluate([option], quotes={"AAPL260116C00200000": 2.5}, stop_symbols=set(), option_dte={"AAPL260116C00200000": 7})
    assert any("days to expiry" in f["message"] for f in near["flags"])


def test_a_daily_loss_beyond_the_threshold_raises_a_halt_flag():
    result = evaluate([], daily_loss_pct=-2.5)
    assert result["flags"][0]["rule"] == "halt" and result["flags"][0]["suggest"]["action"] == "halt"


def test_external_holdings_are_never_flagged_for_a_missing_stop():
    core = _row(symbol="VOO", tradable=False, stop_plan=None, target_plan=None)
    result = evaluate([core], quotes={"VOO": 400.0}, stop_symbols=set())
    assert result["flags"] == []


def test_unprotected_symbols_helper_matches_the_rule():
    rows = [_row(), _row(id="L2", symbol="GLD"), _row(id="L3", symbol="VOO", tradable=False, stop_plan=None)]
    assert unprotected_symbols(rows, {"GLD"}) == ["XLE"]


def test_unprotected_symbols_does_not_accuse_when_the_book_is_unreadable():
    """None means "could not read the broker", not "nothing has a stop"."""
    rows = [_row(), _row(id="L2", symbol="GLD")]
    assert unprotected_symbols(rows, None) == []


# --- Q3-1: health + a verdict for every position ------------------------------------


def _pos(**over):
    row = _row(**over)
    return row


def test_health_scores_a_winning_position_high_and_asks_it_to_trail():
    from app.portfolio.health import evaluate_position

    v = evaluate_position(_pos(), price=112.0, close_20=105.0, close_50=100.0, spy_20d=0.01, atr=2.0, now=1e9)
    assert v["health"] >= 50
    assert v["verdict"] in ("trail", "tighten_stop")
    assert v["new_stop"] is not None


def test_a_losing_stale_position_is_a_close_with_a_reason():
    from app.portfolio.health import evaluate_position

    stale = _pos(opened_at=1.0, horizon_days=15)
    v = evaluate_position(stale, price=97.0, close_20=105.0, close_50=110.0, spy_20d=0.02, atr=2.0, now=1e9)
    assert v["verdict"] == "close"
    assert v["reason"]


def test_an_invalidation_breach_closes_regardless_of_score():
    from app.portfolio.health import evaluate_position

    row = _pos(invalidation_level=99.0)
    v = evaluate_position(row, price=95.0, atr=2.0, now=1e9)
    assert v["invalidated"] is True and v["verdict"] == "close"


def test_every_open_position_gets_a_verdict_and_the_book_is_ordered_by_health():
    from app.portfolio.health import evaluate_book

    rows = [_pos(id="A"), _pos(id="B", symbol="GLD", avg_entry=90.0, stop_plan=85.0, target_plan=120.0)]
    quotes = {"XLE": 101.0, "GLD": 84.0}
    verdicts = evaluate_book(rows, quotes=quotes, now=1e9)
    assert {v["ledger_id"] for v in verdicts} == {"A", "B"}
    assert verdicts[0]["health"] <= verdicts[-1]["health"]
    assert all(v["verdict"] for v in verdicts)


def test_only_flagged_and_weakest_positions_go_to_the_llm():
    from app.portfolio.health import needs_llm

    verdicts = [
        {"ledger_id": "weak", "verdict": "hold", "health": 20},
        {"ledger_id": "fine", "verdict": "hold", "health": 90},
        {"ledger_id": "close", "verdict": "close", "health": 80},
    ]
    ids = needs_llm(verdicts, limit=3)
    assert "close" in ids and "weak" in ids
    assert len(ids) <= 3
