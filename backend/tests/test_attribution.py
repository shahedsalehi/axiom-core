"""Unit tests for P&L attribution (feature #6)."""

from __future__ import annotations

import time

from app.attribution import attribution_overview


def _days_ago(n: int) -> str:
    """'YYYY-MM-DD' for ``n`` days before now."""
    return time.strftime("%Y-%m-%d", time.localtime(time.time() - n * 86400.0))


# attribution_overview filters trades by a trailing window measured from the
# real clock, so every fixture date is derived from "now" instead of a fixed
# calendar date (which would drift out of the window over time).
TODAY = _days_ago(1)              # recent trade date, inside any 30-day window
PLAN_DATE = _days_ago(7)          # a week ago — still inside the window
OLD_DATE = _days_ago(400)         # clearly outside the window


def _trade(symbol, pnl, side="long", qty=1, entry=10, exit=11, date=TODAY, strategy=None):
    t = {
        "symbol": symbol,
        "side": side,
        "qty": qty,
        "entry": entry,
        "exit": exit,
        "pnl": round(pnl, 2),
        "date": date,
        "ts": time.time() - 86400.0,  # within window vs now
    }
    if strategy:
        t["strategy"] = strategy
    return t


def _plan(pid, title, date, ideas, kind="weekly", strategy=None):
    p = {
        "id": pid,
        "title": title,
        "date": date,
        "kind": kind,
        "strategy": strategy,
        "trade_plan": ideas,
    }
    return p


def _idea(symbol, strategy=None):
    i = {"symbol": symbol, "side": "long", "entry": 10, "stop": 9, "target": 12}
    if strategy:
        i["strategy"] = strategy
    return i


def test_empty_input_returns_empty_totals():
    res = attribution_overview([], [], period_days=30)
    assert res["by_symbol"] == []
    assert res["by_plan"] == []
    assert res["by_strategy"] == []
    assert res["by_sector"] == []
    assert res["plan_vs_adhoc"] == {"plan": {"pnl": 0, "n": 0}, "adhoc": {"pnl": 0, "n": 0}}
    assert res["totals"]["total_pnl"] == 0
    assert res["totals"]["n_trades"] == 0
    assert res["totals"]["n_wins"] == 0
    assert res["totals"]["win_rate"] is None
    assert res["totals"]["period_days"] == 30


def test_pnl_math_and_totals():
    trades = [
        _trade("AAPL", 500),
        _trade("AAPL", -100),
        _trade("MSFT", 200),
    ]
    res = attribution_overview(trades, [], period_days=30)
    tot = res["totals"]
    assert tot["total_pnl"] == 600
    assert tot["n_trades"] == 3
    assert tot["n_wins"] == 2
    assert round(tot["win_rate"], 4) == round(2 / 3, 4)


def test_by_symbol_grouping_and_win_rate():
    trades = [
        _trade("AAPL", 500),
        _trade("AAPL", -100),
        _trade("MSFT", 200),
    ]
    res = attribution_overview(trades, [], period_days=30)
    by_sym = {s["symbol"]: s for s in res["by_symbol"]}
    assert set(by_sym) == {"AAPL", "MSFT"}
    assert by_sym["AAPL"]["pnl"] == 400
    assert by_sym["AAPL"]["n_trades"] == 2
    assert by_sym["AAPL"]["win_rate"] == 0.5
    assert by_sym["MSFT"]["pnl"] == 200
    assert by_sym["MSFT"]["n_trades"] == 1
    # sorted by pnl desc
    assert res["by_symbol"][0]["symbol"] == "AAPL"


def test_plan_vs_adhoc_split():
    plans = [_plan("p1", "Morning", PLAN_DATE, [_idea("AAPL")], kind="morning", strategy="momentum")]
    trades = [
        _trade("AAPL", 300),   # matches plan p1
        _trade("MSFT", 100),   # ad-hoc
    ]
    res = attribution_overview(trades, plans, period_days=30)
    pva = res["plan_vs_adhoc"]
    assert pva["plan"]["pnl"] == 300
    assert pva["plan"]["n"] == 1
    assert pva["adhoc"]["pnl"] == 100
    assert pva["adhoc"]["n"] == 1


def test_by_plan_mapping():
    plans = [_plan("p1", "Morning", PLAN_DATE, [_idea("AAPL")])]
    trades = [_trade("AAPL", 300)]
    res = attribution_overview(trades, plans, period_days=30)
    assert len(res["by_plan"]) == 1
    row = res["by_plan"][0]
    assert row["plan_id"] == "p1"
    assert row["title"] == "Morning"
    assert row["pnl"] == 300
    assert row["n_trades"] == 1


def test_by_strategy_from_plan_and_adhoc():
    plans = [_plan("p1", "M", PLAN_DATE, [_idea("AAPL")], strategy="momentum")]
    trades = [
        _trade("AAPL", 300),          # plan -> strategy 'momentum'
        _trade("MSFT", -50),          # ad-hoc -> 'Ad-hoc'
        _trade("NVDA", 80, strategy="mean_rev"),  # explicit strategy on the trade
    ]
    res = attribution_overview(trades, plans, period_days=30)
    by_strat = {s["strategy"]: s for s in res["by_strategy"]}
    assert by_strat["momentum"]["pnl"] == 300
    assert by_strat["momentum"]["n_trades"] == 1
    assert by_strat["Ad-hoc"]["pnl"] == -50
    assert by_strat["mean_rev"]["pnl"] == 80


def test_by_sector_mapping():
    # AAPL -> Technology, MSFT -> Technology, XLE -> Energy, UNKNOWN -> Other
    trades = [
        _trade("AAPL", 100),
        _trade("XLE", 50),
        _trade("ZZZZ", 25),
    ]
    res = attribution_overview(trades, [], period_days=30)
    by_sector = {s["sector"]: s for s in res["by_sector"]}
    assert by_sector["Technology"]["pnl"] == 100
    assert by_sector["Energy"]["pnl"] == 50
    assert by_sector["Other"]["pnl"] == 25


def test_outside_period_is_excluded():
    old_date = OLD_DATE  # far enough back to be outside the 30-day window
    trades = [
        _trade("AAPL", 500, date=TODAY),
        _trade("MSFT", 1000, date=old_date),
    ]
    res = attribution_overview(trades, [], period_days=30)
    assert res["totals"]["total_pnl"] == 500
    assert res["totals"]["n_trades"] == 1
    assert res["by_symbol"][0]["symbol"] == "AAPL"


def test_defensive_missing_fields_never_crash():
    trades = [
        {"symbol": "AAPL"},                       # no pnl -> skipped
        {"symbol": "MSFT", "pnl": 100},           # valid
        None,                                     # not a dict -> skipped
        {"symbol": "NVDA", "pnl": "bad"},         # non-numeric -> skipped
        {"symbol": "TSLA", "pnl": 50, "date": "not-a-date"},  # valid, weird date
    ]
    res = attribution_overview(trades, [None, {}], period_days=30)
    assert res["totals"]["total_pnl"] == 150
    assert res["totals"]["n_trades"] == 2
