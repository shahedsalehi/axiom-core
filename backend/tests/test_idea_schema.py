"""The trade-idea schema v2 (plan P2-1).

The output key set is a contract (the Svelte TradeTicket and the outcome scoring read it), so
it is pinned here alongside the upgrade path from the old free-form idea.
"""

from __future__ import annotations

from app.agent.idea_schema import executable, normalize_idea, normalize_plan, to_prompt_block
from app.agent.morning import extract_trade_plan


def test_a_v1_idea_is_upgraded_and_keeps_its_old_keys():
    idea = normalize_idea(
        {
            "symbol": "gld",
            "side": "long",
            "instrument": "etf",
            "entry": 400.0,
            "stop": 390.0,
            "target": 420.0,
            "size": "25 shares",
            "risk_pct": 1.0,
            "confidence": "high",
            "rationale": "gold breakout",
        }
    )
    assert idea["symbol"] == "GLD"
    # v1 keys the UI reads
    assert idea["entry"] == 400.0 and idea["stop"] == 390.0 and idea["target"] == 420.0
    assert idea["size"] == "25 shares" and idea["risk_pct"] == 1.0
    # v2 keys
    assert idea["bucket"] == "satellite"
    assert idea["action"] == "open"
    assert idea["targets"] == [{"price": 420.0, "fraction": 1.0}]
    assert idea["horizon_days"] == 15
    assert idea["conviction"] == "high"
    assert idea["thesis"] == "gold breakout"
    assert idea["computed"] == {}
    assert idea["rejected_reason"] == ""


def test_the_pinned_key_set():
    idea = normalize_idea({"symbol": "SPY", "entry": 500.0, "stop": 490.0, "target": 520.0})
    required = {
        "symbol",
        "instrument",
        "side",
        "action",
        "bucket",
        "setup_type",
        "entry",
        "stop",
        "target",
        "targets",
        "size",
        "risk_pct",
        "horizon_days",
        "invalidation",
        "conviction",
        "thesis",
        "computed",
        "rejected_reason",
    }
    assert required <= set(idea)


def test_an_entry_without_a_stop_is_rejected_not_executed():
    idea = normalize_idea({"symbol": "SPY", "side": "long", "entry": 500.0})
    assert "stop" in idea["rejected_reason"]
    assert executable([idea]) == []


def test_a_short_idea_is_rejected_with_the_inverse_etf_alternative():
    idea = normalize_idea({"symbol": "TLT", "side": "short", "entry": 95.0, "stop": 100.0})
    assert "short selling" in idea["rejected_reason"]
    assert "inverse ETF" in idea["rejected_reason"]


def test_a_trim_idea_is_valid_and_carries_its_fraction():
    idea = normalize_idea({"symbol": "NVDA", "action": "sell", "size": "50%", "ledger_id": "L1"})
    assert idea["action"] == "trim" and idea["ledger_id"] == "L1"
    assert idea["rejected_reason"] == ""


def test_an_option_idea_requires_the_contract_and_the_premium():
    missing = normalize_idea({"symbol": "AAPL", "instrument": "call", "side": "long"})
    assert "OCC" in missing["rejected_reason"]
    ok = normalize_idea(
        {
            "symbol": "AAPL",
            "instrument": "put",
            "side": "long",
            "occ": "AAPL260116P00190000",
            "premium": 3.10,
            "dte": 40,
            "stop": 190.0,
        }
    )
    assert ok["instrument"] == "option_long_put"
    assert ok["option"]["premium"] == 3.10
    assert ok["short_via"] == "long_put"
    assert ok["rejected_reason"] == ""


def test_normalize_plan_accepts_a_wrapper_dict_or_a_list():
    wrapped = normalize_plan({"ideas": [{"symbol": "SPY", "entry": 500.0, "stop": 490.0}]})
    bare = normalize_plan([{"symbol": "SPY", "entry": 500.0, "stop": 490.0}])
    assert len(wrapped) == 1 and len(bare) == 1
    assert normalize_plan({"nope": 1}) == []


def test_extract_trade_plan_from_a_report_returns_v2_ideas():
    report = (
        "## TRADE PLAN\n```json\n"
        '{"ideas": [{"symbol": "GLD", "side": "long", "entry": 400, "stop": 390, '
        '"target": 420, "size": "10 shares"}]}\n```\n'
    )
    ideas = extract_trade_plan(report)
    assert len(ideas) == 1
    assert ideas[0]["targets"] == [{"price": 420.0, "fraction": 1.0}]
    assert ideas[0]["bucket"] == "satellite"


def test_extract_trade_plan_salvages_a_truncated_array():
    report = "## TRADE PLAN\n```json\n{\"ideas\": [{\"symbol\": \"GLD\", \"entry\": 400, \"stop\": 390}"
    ideas = extract_trade_plan(report)
    assert ideas and ideas[0]["symbol"] == "GLD"


def test_to_prompt_block_marks_rejected_ideas_instead_of_hiding_them():
    ideas = [
        normalize_idea({"symbol": "SPY", "side": "long", "entry": 500.0, "stop": 490.0, "target": 520.0}),
        normalize_idea({"symbol": "TLT", "side": "short"}),
    ]
    block = to_prompt_block(ideas)
    assert "SPY" in block and "short selling" in block


# --- v3 (review #2 Q2-8) ------------------------------------------------------------


def test_a_trim_must_carry_a_fraction():
    missing = normalize_idea({"symbol": "NVDA", "action": "trim", "ledger_id": "L1"})
    assert "fraction" in missing["rejected_reason"]
    ok = normalize_idea({"symbol": "NVDA", "action": "trim", "ledger_id": "L1", "fraction": 0.25})
    assert ok["fraction"] == 0.25 and ok["rejected_reason"] == ""
    # the old "size: 50%" form is upgraded
    legacy = normalize_idea({"symbol": "NVDA", "action": "trim", "ledger_id": "L1", "size": "50%"})
    assert legacy["fraction"] == 0.5


def test_a_stop_change_must_carry_new_stop():
    missing = normalize_idea({"symbol": "NVDA", "action": "tighten_stop", "ledger_id": "L1"})
    assert "new_stop" in missing["rejected_reason"]
    ok = normalize_idea({"symbol": "NVDA", "action": "tighten_stop", "ledger_id": "L1", "new_stop": 131.0})
    assert ok["new_stop"] == 131.0 and ok["rejected_reason"] == ""


def test_structured_invalidation_keeps_the_level():
    idea = normalize_idea(
        {"symbol": "XLE", "entry": 100.0, "stop": 95.0, "invalidation": {"type": "close_below", "level": 96.0}}
    )
    assert idea["invalidation_rule"]["level"] == 96.0
    assert idea["invalidation_level"] == 96.0
    prose = normalize_idea({"symbol": "XLE", "entry": 100.0, "stop": 95.0, "invalidation": "close below 96"})
    assert prose["invalidation"] == "close below 96"
    assert prose["invalidation_level"] is None


def test_an_option_idea_without_a_contract_is_valid_when_the_underlying_and_level_exist():
    idea = normalize_idea(
        {
            "symbol": "AAPL",
            "instrument": "call",
            "underlying": "AAPL",
            "invalidation": {"type": "close_below", "level": 190.0},
        }
    )
    assert idea["rejected_reason"] == ""
    assert idea["underlying"] == "AAPL"
    # ...but not without either one
    bare = normalize_idea({"symbol": "AAPL", "instrument": "call"})
    assert bare["rejected_reason"]
