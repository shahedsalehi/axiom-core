"""Household NAV: two numbers, two jobs (review #2 Q1-1)."""

from __future__ import annotations

import pytest

from app.portfolio.nav import household_nav, mark_for, nav_for_sizing
from app.portfolio.policy import normalize


def _row(**over):
    row = {
        "symbol": "VOO",
        "qty": 100,
        "avg_entry": 300.0,
        "bucket": "core",
        "broker": "questrade",
        "account_mode": "live",
        "status": "open",
        "tradable": False,
        "currency": "USD",
    }
    row.update(over)
    return row


def test_household_nav_adds_external_holdings_to_the_account_without_double_counting():
    rows = [
        _row(symbol="VOO", qty=100, avg_entry=300.0),  # external, $30k at cost
        _row(symbol="XLE", qty=100, avg_entry=90.0, broker="alpaca", tradable=True, bucket="satellite"),
    ]
    # Alpaca equity is authoritative for its own positions; the external core is added on top.
    nav = household_nav(rows, account_equity=25_000.0, buying_power=25_000.0)
    assert nav["tradable_equity"] == 25_000.0
    assert nav["external_holdings"] == pytest.approx(30_000.0)
    assert nav["household_nav"] == pytest.approx(55_000.0)


def test_a_250k_household_with_a_25k_account_reads_ten_percent_not_hundreds():
    core = [_row(symbol="XEQT.TO", qty=3000, avg_entry=30.0, currency="CAD")]
    rows = core + [_row(symbol="XLE", qty=100, avg_entry=90.0, broker="alpaca", tradable=True)]
    nav = household_nav(rows, account_equity=25_000.0, fx=0.72)
    assert nav["fx_cad_usd"] == pytest.approx(0.72)
    assert nav["external_holdings"] == pytest.approx(3000 * 30.0 * 0.72)
    # 64.8k external + 25k account; a 10% satellite slice is 10% of THIS, not of 25k
    assert nav["household_nav"] == pytest.approx(64_800 + 25_000)
    assert (nav["household_nav"] * 0.10) / 30_000 > 0.2  # sanity: not the old 100%


def test_an_imported_market_value_is_used_before_cost():
    row = _row(symbol="XEQT.TO", qty=1000, avg_entry=25.0, market_value=32_000.0)
    price, source = mark_for(row, None)
    assert price == pytest.approx(32.0)
    assert source == "imported_value"


def test_a_cost_mark_is_reported_as_stale():
    row = _row(symbol="MYSTERY", qty=10, avg_entry=5.0, market_value=None)
    nav = household_nav([row], account_equity=None)
    assert "MYSTERY" in nav["stale_marks"]


def test_marks_beat_cost_and_are_fx_converted():
    row = _row(symbol="XIC.TO", qty=100, avg_entry=30.0, currency="CAD")
    nav = household_nav([row], account_equity=None, marks={"XIC.TO": 35.0}, fx=0.72)
    assert nav["external_holdings"] == pytest.approx(100 * 35.0 * 0.72)


def test_nav_for_sizing_respects_the_policy_basis():
    rows = [_row(symbol="VOO", qty=100, avg_entry=300.0)]
    pol = normalize({"risk": {"nav_basis": "household"}})
    got = nav_for_sizing(rows, account_equity=25_000.0, policy=pol)
    assert got["risk_nav"] == pytest.approx(55_000.0)
    assert got["account_equity"] == 25_000.0
    pol2 = normalize({"risk": {"nav_basis": "account"}})
    got2 = nav_for_sizing(rows, account_equity=25_000.0, policy=pol2)
    assert got2["risk_nav"] == pytest.approx(25_000.0)


def test_a_book_cost_only_csv_does_not_inflate_nav(tmp_path):
    from app.portfolio.ledger import LedgerStore, parse_holdings_csv

    text = "Symbol,Currency,Quantity,Book Cost\nXIC.TO,CAD,500,14250.00\n"
    rows = parse_holdings_csv(text)
    assert rows[0]["avg_cost"] == "28.5"
    ledger = LedgerStore(db_path=str(tmp_path / "axiom.db"))
    ledger.import_holdings(rows, broker="questrade")
    nav = household_nav(ledger.list(status="open"), account_equity=None, fx=0.72)
    # 500 × $28.50 × 0.72 — not 500 × $14,250
    assert nav["external_holdings"] == pytest.approx(500 * 28.5 * 0.72)


# --- Q1-2: lots and FIFO realisation -------------------------------------------------


def test_fifo_realisation_is_exact_on_an_add_and_a_trim(tmp_path):
    from app.portfolio.ledger import LedgerStore

    ledger = LedgerStore(db_path=str(tmp_path / "axiom.db"))
    row = ledger.open(symbol="XLE", qty=0, bucket="satellite", status="pending", stop_plan=95.0)
    ledger.add_fill(row["id"], 50, 100.0)
    ledger.add_fill(row["id"], 30, 104.0)
    after = ledger.get(row["id"])
    assert after["qty"] == 80
    assert after["avg_entry"] == pytest.approx((50 * 100 + 30 * 104) / 80)
    assert after["initial_stop"] == 95.0

    realized = ledger.realize_fifo(row["id"], 40, 110.0)
    # FIFO: 40 from the first lot @100 → (110-100)*40
    assert realized == pytest.approx(400.0)
    lots = ledger.lots(row["id"])
    assert lots[0]["closed_qty"] == 40
    assert lots[1]["closed_qty"] == 0


def test_r_uses_the_initial_stop_not_a_tightened_one(tmp_path):
    from app.portfolio.ledger import LedgerStore

    ledger = LedgerStore(db_path=str(tmp_path / "axiom.db"))
    row = ledger.open(symbol="XLE", qty=0, stop_plan=90.0, status="pending")
    ledger.add_fill(row["id"], 10, 100.0)
    # tighten the stop to breakeven, then exit at 110: R is still measured against the $10 risk
    ledger.update(row["id"], stop_plan=100.0)
    closed = ledger.close(row["id"], avg_exit=110.0, exit_reason="target")
    assert closed["r_multiple"] == pytest.approx(1.0)
