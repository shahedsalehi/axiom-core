"""Scoreboard, reconcile issues and graduation v2 (review #2 Q5-1/Q1-3/Q5-3)."""

from __future__ import annotations

from datetime import date

import pytest

from app.portfolio import navhistory, scoreboard


def _rows():
    return [
        {"date": "2026-10-01", "household_nav": 100_000.0, "by_bucket": {"satellite": 10_000.0, "speculative": 0.0}},
        {"date": "2026-10-15", "household_nav": 104_000.0, "by_bucket": {"satellite": 12_000.0, "speculative": 0.0}},
        {"date": "2026-10-24", "household_nav": 108_000.0, "by_bucket": {"satellite": 14_000.0, "speculative": 0.0}},
    ]


def test_scoreboard_compares_household_and_active_sleeve_to_the_benchmark(monkeypatch):
    rows = [{**row, "household_flow": 0, "active_flow": 0} for row in _rows()]
    monkeypatch.setattr(navhistory, "history", lambda owner="", days=400: rows)
    monkeypatch.setattr(scoreboard, "_benchmark_return", lambda symbol, start, end: 5.0)
    out = scoreboard.build(owner="", policy={"scoreboard": {"benchmark": "VOO"}})
    assert out["ready"] is True
    assert out["household"]["return_pct"] == pytest.approx(8.0)
    assert out["benchmark"]["return_pct"] == 5.0
    # active sleeve: 10k -> 12k (+20%) -> 14k (+16.7%) compounded
    assert out["active"]["return_pct"] == pytest.approx(40.0, rel=0.01)
    assert out["alpha_pct"] == pytest.approx(35.0, rel=0.02)


def test_reconciled_inflow_is_not_portfolio_gain(monkeypatch):
    rows = _rows()[:2]
    monkeypatch.setattr(navhistory, "history", lambda **kwargs: rows)
    monkeypatch.setattr(scoreboard, "_benchmark_return", lambda *args: 0)
    assert scoreboard.build()["active"]["return_pct"] is None
    rows[-1].update(household_flow=4000, active_flow=2000)
    result = scoreboard.build()
    assert result["household"]["return_pct"] == result["active"]["return_pct"] == result["alpha_pct"] == 0


def test_reconciliation_requires_snapshot_in_owner_scope():
    navhistory.record(100, owner="editor", on="2026-10-15")
    with pytest.raises(ValueError, match="No existing NAV"):
        navhistory.record_flows("2026-10-15", 0, 0, "Statement", owner="other")
    navhistory.record_flows("2026-10-15", 12.5, -2.5, "Statement", owner="editor")
    row = navhistory.history(owner="editor", days=1000)[0]
    assert (row["household_flow"], row["active_flow"]) == (12.5, -2.5)


def test_scoreboard_without_history_says_so(monkeypatch):
    monkeypatch.setattr(navhistory, "history", lambda owner="", days=400: [])
    out = scoreboard.build()
    assert out["ready"] is False and "no NAV history" in out["note"]


def test_nav_history_honors_explicit_reporting_date():
    for day in ("2026-10-31", "2026-11-01", "2026-12-01", "2026-12-02"):
        navhistory.record(100, owner="fixture", on=day)
    result = navhistory.history(owner="fixture", days=30, through=date(2026, 12, 1))
    assert [row["date"] for row in result] == ["2026-11-01", "2026-12-01"]


def test_reconcile_issues_are_replaced_by_each_sync(tmp_path):
    from app.portfolio.ledger import LedgerStore
    from app.portfolio.sync import sync_alpaca

    ledger = LedgerStore(db_path=str(tmp_path / "axiom.db"))
    ledger.open(symbol="GONE", qty=10, avg_entry=10.0)

    class Broker:
        configured = True

        def account(self):
            return {"equity": 50_000.0}

        def positions(self):
            return []

        def orders(self, status="all", limit=100, **kw):
            return []

        def activities(self, *a, **k):
            return []

    sync_alpaca(Broker(), ledger)
    issues = ledger.open_issues()
    assert issues and issues[0]["kind"] == "missing_at_broker"
    # the position is closed, so the next sync finds nothing and resolves it
    ledger.update(ledger.list(status="open")[0]["id"], status="closed")
    sync_alpaca(Broker(), ledger)
    assert ledger.open_issues() == []


def test_graduation_v2_requires_attributed_exits_and_clean_reconcile(tmp_path):
    from app.portfolio.graduation import evaluate
    from app.portfolio.ledger import LedgerStore

    ledger = LedgerStore(db_path=str(tmp_path / "axiom.db"))
    row = ledger.open(symbol="XLE", qty=10, avg_entry=100.0, stop_plan=95.0, status="pending")
    ledger.add_fill(row["id"], 10, 100.0)
    ledger.close(row["id"], avg_exit=105.0, exit_reason="target")
    report = evaluate(ledger)
    keys = {i["key"]: i for i in report["items"]}
    assert keys["attributed_exits"]["ok"] is False  # 1 of 15
    assert keys["attributed_exits"]["detail"].startswith("1 attributed")
    assert keys["reconcile_clean"]["ok"] is True
