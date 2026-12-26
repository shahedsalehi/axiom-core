"""Position ledger, broker sync and the portfolio HTTP surface (plan P1-2/P1-3/P1-5).

The ledger is the join between an idea and a fill. These tests pin the behaviours that make
it trustworthy: an imported holding is never tradable, a re-import updates instead of
duplicating, a close computes realised P&L and R, and reconciliation reports a mismatch
rather than repairing it.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.portfolio.ledger import LedgerStore, parse_holdings_csv
from app.portfolio.sync import reconcile_report, sync_alpaca


@pytest.fixture
def ledger(tmp_path):
    return LedgerStore(db_path=str(tmp_path / "axiom.db"))


# --- lifecycle ---------------------------------------------------------------------


def test_open_creates_a_row_with_the_thesis_and_a_seq(ledger):
    row = ledger.open(
        symbol="xle",
        qty=100,
        avg_entry=90.0,
        bucket="satellite",
        setup_type="pullback_in_uptrend",
        thesis="energy rotation, stop under the swing low",
        invalidation="close below 85",
        stop_plan=85.0,
        target_plan=100.0,
        horizon_days=15,
    )
    assert row["symbol"] == "XLE" and row["status"] == "open"
    assert row["setup_type"] == "pullback_in_uptrend"
    assert row["stop_plan"] == 85.0 and row["horizon_days"] == 15
    assert row["seq"] >= 1
    assert ledger.get(row["id"])["thesis"].startswith("energy rotation")
    assert [e["kind"] for e in ledger.events(row["id"])] == ["opened"]


def test_open_twice_creates_a_second_lot_and_never_overwrites(ledger):
    """F5: a second entry is a lot, not a rewrite of the held position."""
    first = ledger.open(symbol="XLE", qty=50, avg_entry=90.0, bucket="speculative", setup_type="breakout_base")
    second = ledger.open(symbol="XLE", qty=30, avg_entry=91.0, bucket="satellite")
    assert first["id"] != second["id"]
    rows = ledger.list(status="open")
    assert len(rows) == 2
    # the original row keeps its bucket and setup
    original = ledger.get(first["id"])
    assert original["bucket"] == "speculative" and original["setup_type"] == "breakout_base"
    assert original["qty"] == 50


def test_add_fill_increments_quantity_with_a_weighted_average(ledger):
    row = ledger.open(symbol="XLE", qty=0, avg_entry=None, bucket="satellite", status="pending")
    ledger.add_fill(row["id"], 50, 100.0)
    ledger.add_fill(row["id"], 30, 104.0)
    after = ledger.get(row["id"])
    assert after["qty"] == 80
    assert after["avg_entry"] == pytest.approx((50 * 100 + 30 * 104) / 80)
    assert after["status"] == "open"
    assert after["bucket"] == "satellite"  # a fill never re-buckets a position


def test_close_computes_realised_pl_and_r_multiple(ledger):
    row = ledger.open(symbol="XLE", qty=100, avg_entry=90.0, stop_plan=85.0)
    closed = ledger.close(row["id"], avg_exit=100.0, exit_reason="target")
    assert closed["status"] == "closed"
    assert closed["realized_pl"] == pytest.approx(1000.0)
    assert closed["r_multiple"] == pytest.approx(2.0)  # +$10 on a $5 risk
    assert closed["exit_reason"] == "target"


def test_close_writes_a_journal_entry(ledger):
    from app.agent.journal import trade_journal

    row = ledger.open(symbol="XLE", qty=100, avg_entry=90.0, stop_plan=85.0, setup_type="breakout_base")
    ledger.close(row["id"], avg_exit=100.0, exit_reason="target")
    trades = trade_journal().list()
    assert trades and trades[0]["symbol"] == "XLE"
    assert trades[0]["setup"] == "breakout_base"
    assert trades[0]["r_multiple"] == pytest.approx(2.0)


def test_orders_are_recorded_before_they_are_sent(ledger):
    row = ledger.open(symbol="XLE", qty=100, avg_entry=90.0)
    ledger.add_order(row["id"], "axm-abc", role="entry", qty=100, price=90.0)
    ledger.mark_filled("axm-abc", filled_qty=100, price=90.1)
    orders = ledger.orders(row["id"])
    assert orders[0]["client_order_id"] == "axm-abc"
    assert orders[0]["status"] == "filled" and orders[0]["filled_qty"] == 100


def test_fingerprint_changes_after_a_write(ledger):
    before = ledger.fingerprint()
    ledger.open(symbol="XLE", qty=1, avg_entry=90.0)
    assert ledger.fingerprint() != before


# --- external holdings -------------------------------------------------------------


def test_imported_holding_is_never_tradable(ledger):
    result = ledger.import_holdings(
        [{"symbol": "XIC.TO", "qty": 500, "avg_cost": 28.5, "currency": "CAD"}],
        broker="questrade",
    )
    assert result["imported"] == 1
    row = ledger.list(status="open")[0]
    assert row["tradable"] is False
    assert row["broker"] == "questrade"
    assert row["bucket"] == "core" or row["bucket"] == "satellite"


def test_reimport_updates_the_same_row_and_keeps_it_read_only(ledger):
    ledger.import_holdings([{"symbol": "VOO", "qty": 10, "avg_cost": 300}], broker="questrade")
    result = ledger.import_holdings([{"symbol": "VOO", "qty": 12, "avg_cost": 305}], broker="questrade")
    assert result["updated"] == 1 and result["imported"] == 0
    rows = ledger.list(status="open")
    assert len(rows) == 1 and rows[0]["qty"] == 12 and rows[0]["tradable"] is False


def test_import_skips_a_row_without_a_quantity(ledger):
    result = ledger.import_holdings([{"symbol": "VOO", "qty": 0}], broker="questrade")
    assert result["imported"] == 0 and result["skipped"]


def test_parse_holdings_csv_tolerates_a_questrade_export():
    text = (
        "Symbol,Description,Currency,Quantity,Book Cost,Market Value\n"
        "XIC.TO,iShares Core S&P/TSX,CAD,500,14250.00,15000.00\n"
        "VOO,Vanguard S&P 500 ETF,USD,30,12000.00,13500.00\n"
    )
    rows = parse_holdings_csv(text)
    assert [r["symbol"] for r in rows] == ["XIC.TO", "VOO"]
    assert rows[0]["qty"] == 500.0 and rows[0]["currency"] == "CAD"
    # "Book Cost" is the position total; the per-share cost is total / qty (14250 / 500)
    assert rows[0]["avg_cost"] == "28.5"
    assert rows[0]["book_cost_total"] == "14250.00"


def test_parse_holdings_csv_handles_a_title_line_and_dollar_signs():
    text = 'Positions\n"Symbol","Quantity","Currency","Market Value"\n"GLD","$5","USD","$1,000"\n'
    rows = parse_holdings_csv(text)
    assert rows and rows[0]["symbol"] == "GLD" and rows[0]["qty"] == 5.0


# --- sync --------------------------------------------------------------------------


class _FakeBroker:
    configured = True

    def __init__(self, positions=None, orders=None, fills=None):
        self._positions = positions or []
        self._orders = orders or []
        self._fills = fills or []

    def account(self):
        return {"equity": 50_000.0, "cash": 10_000.0}

    def positions(self):
        return self._positions

    def orders(self, status="all", limit=100, **kw):
        return self._orders

    def activities(self, activity_types="FILL", limit=100):
        return self._fills


def test_sync_imports_an_unknown_broker_position(ledger):
    broker = _FakeBroker(positions=[{"symbol": "MSFT", "qty": "10", "avg_entry_price": "400", "current_price": "410"}])
    summary = sync_alpaca(broker, ledger)
    assert summary["imported"] == 1 and summary["equity"] == 50_000.0
    row = ledger.list(status="open")[0]
    assert row["symbol"] == "MSFT" and row["tradable"] is True


def test_sync_flags_an_unprotected_position(ledger):
    row = ledger.open(symbol="MSFT", qty=10, avg_entry=400.0, stop_plan=380.0)
    broker = _FakeBroker(positions=[{"symbol": "MSFT", "qty": "10", "avg_entry_price": "400"}])
    summary = sync_alpaca(broker, ledger)
    assert summary["unprotected"] == ["MSFT"]
    assert any(e["kind"] == "alert" for e in ledger.events(row["id"]))


def test_sync_does_not_flag_a_position_with_a_live_stop(ledger):
    ledger.open(symbol="MSFT", qty=10, avg_entry=400.0, stop_plan=380.0)
    broker = _FakeBroker(
        positions=[{"symbol": "MSFT", "qty": "10", "avg_entry_price": "400"}],
        orders=[{"symbol": "MSFT", "side": "sell", "type": "stop", "stop_price": "380", "status": "new"}],
    )
    assert sync_alpaca(broker, ledger)["unprotected"] == []


def test_sync_reports_a_ledger_row_missing_at_the_broker(ledger):
    ledger.open(symbol="GONE", qty=10, avg_entry=10.0)
    summary = sync_alpaca(_FakeBroker(), ledger)
    assert summary["ledger_missing_at_broker"] == ["GONE"]
    assert "missing at broker: GONE" in reconcile_report(summary)


def test_sync_applies_a_sell_fill_as_a_close(ledger):
    row = ledger.open(symbol="MSFT", qty=10, avg_entry=400.0, stop_plan=380.0)
    ledger.add_order(row["id"], "axm-sell", role="exit", qty=10)
    broker = _FakeBroker(fills=[{"client_order_id": "axm-sell", "side": "sell", "qty": "10", "price": "420"}])
    summary = sync_alpaca(broker, ledger)
    assert summary["fills_applied"] == 1
    closed = ledger.get(row["id"])
    assert closed["status"] == "closed" and closed["realized_pl"] == pytest.approx(200.0)


# --- HTTP surface ------------------------------------------------------------------


@pytest.fixture
def client():
    import app.main  # noqa: F401 — ensures the module registry has run
    from app.modules.portfolio.router import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_policy_endpoints_roundtrip(client):
    r = client.get("/api/portfolio/policy")
    assert r.status_code == 200
    assert r.json()["policy"]["buckets"]["core"]["target"] == 0.70
    r2 = client.put("/api/portfolio/policy", json={"risk": {"min_reward_risk": 3.0}})
    assert r2.status_code == 200
    assert r2.json()["policy"]["risk"]["min_reward_risk"] == 3.0
    assert "Portfolio policy" in r2.json()["description"]


def test_positions_import_and_allocation(client):
    r = client.post(
        "/api/portfolio/import",
        json={"positions": [{"symbol": "VOO", "qty": 100, "avg_cost": 300, "currency": "USD"}]},
    )
    assert r.status_code == 200 and r.json()["imported"] == 1
    rows = client.get("/api/portfolio/positions").json()["positions"]
    assert rows and rows[0]["tradable"] is False
    alloc = client.get("/api/portfolio/allocation?equity=100000").json()
    assert alloc["buckets"]["core"]["value"] == pytest.approx(30_000.0)


def test_patch_unknown_row_is_404_and_bucket_is_validated(client):
    assert client.patch("/api/portfolio/positions/nope", json={"bucket": "core"}).status_code == 404
    rows = client.post(
        "/api/portfolio/import", json={"positions": [{"symbol": "VOO", "qty": 1}]}
    ).json()
    assert rows["imported"] == 1
    lid = client.get("/api/portfolio/positions").json()["positions"][0]["id"]
    assert client.patch(f"/api/portfolio/positions/{lid}", json={"bucket": "moonshot"}).status_code == 400
    ok = client.patch(f"/api/portfolio/positions/{lid}", json={"bucket": "core", "thesis": "long-term hold"})
    assert ok.status_code == 200 and ok.json()["thesis"] == "long-term hold"


def test_tradable_cannot_be_set_by_hand(client):
    client.post("/api/portfolio/import", json={"positions": [{"symbol": "VOO", "qty": 1}]})
    lid = client.get("/api/portfolio/positions").json()["positions"][0]["id"]
    r = client.patch(f"/api/portfolio/positions/{lid}", json={"tradable": True})
    assert r.status_code == 400


def test_size_endpoint_returns_qty_risk_and_verdict(client):
    r = client.post(
        "/api/portfolio/size",
        json={
            "idea": {"symbol": "XLE", "entry": 100.0, "stop": 95.0, "target": 112.0, "bucket": "satellite"},
            "equity": 50_000,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["size"]["qty"] == 35
    assert body["policy"]["pass"] is True
    assert body["size"]["risk_dollars"] == pytest.approx(175.0)


def test_size_endpoint_refuses_without_equity(client):
    r = client.post(
        "/api/portfolio/size",
        json={"idea": {"symbol": "XLE", "entry": 100.0, "stop": 95.0}},
    )
    # No broker configured in the test env, and no equity passed.
    assert r.status_code == 400


# --- graduation checklist (plan P4-3) ----------------------------------------------


def test_graduation_is_not_ready_on_a_fresh_book(ledger):
    from app.portfolio.graduation import evaluate

    report = evaluate(ledger)
    assert report["ready_for_live"] is False
    assert report["manual"] and report["items"]
    assert any(item["key"] == "paper_days" and not item["ok"] for item in report["items"])


def test_graduation_requires_closed_trades_and_protected_positions(ledger):
    import time

    from app.portfolio import navhistory
    from app.portfolio.graduation import evaluate

    for i in range(16):
        row = ledger.open(symbol=f"SYM{i}", qty=1, avg_entry=10.0, stop_plan=9.0)
        ledger.update(row["id"], opened_at=time.time() - 40 * 86400)
        ledger.close(row["id"], avg_exit=11.0, exit_reason="target")
    # v2 also requires a NAV history (Q5-3): 20 daily snapshots
    for day in range(20):
        navhistory.record(100_000.0 + day * 100, on=f"2026-10-{day + 1:02d}")
    report = evaluate(ledger)
    closed = [i for i in report["items"] if i["key"] == "closed_trades"][0]
    assert closed["ok"] is True
    attributed = [i for i in report["items"] if i["key"] == "attributed_exits"][0]
    assert attributed["ok"] is True
    assert report["ready_for_live"] is True


def test_graduation_endpoint_shape(client):
    body = client.get("/api/portfolio/graduation").json()
    assert "ready_for_live" in body and "items" in body and "manual" in body


# --- Q0-4 / Q1-3: attribution, stop-outs, partial fills ----------------------------


def _leg(store, ledger_id, cid="leg-stop", oid="broker-leg-1", role="stop", qty=10.0, stop=95.0):
    store.add_order(ledger_id, cid, role=role, qty=qty, price=stop, status="new", broker_order_id=oid)


def test_a_stop_leg_fill_closes_the_row_with_pnl_r_and_a_journal_entry(ledger):
    row = ledger.open(symbol="XLE", qty=10, avg_entry=100.0, stop_plan=95.0, setup_type="pullback_in_uptrend")
    ledger.add_order(row["id"], "axm-entry", role="entry", qty=10, price=100.0, status="filled", broker_order_id="parent-1")
    _leg(ledger, row["id"], cid="broker-leg-9", oid="leg-stop", qty=10, stop=95.0)
    broker = _FakeBroker(
        positions=[],
        fills=[{"symbol": "XLE", "side": "sell", "qty": 10.0, "price": 95.0, "order_id": "leg-stop", "client_order_id": ""}],
    )
    summary = sync_alpaca(broker, ledger)
    assert summary["closed_by_fill"] == ["XLE"]
    closed = ledger.get(row["id"])
    assert closed["status"] == "closed"
    assert closed["avg_exit"] == 95.0
    assert closed["realized_pl"] == pytest.approx(-50.0)
    assert closed["r_multiple"] == pytest.approx(-1.0)
    from app.agent.journal import trade_journal

    assert any(t["symbol"] == "XLE" for t in trade_journal().list())


def test_two_partial_sells_close_the_row_only_once(ledger):
    row = ledger.open(symbol="XLE", qty=10, avg_entry=100.0, stop_plan=95.0)
    broker = _FakeBroker(
        positions=[],
        fills=[
            {"symbol": "XLE", "side": "sell", "qty": 4.0, "price": 105.0, "order_id": "o1", "client_order_id": ""},
            {"symbol": "XLE", "side": "sell", "qty": 6.0, "price": 106.0, "order_id": "o2", "client_order_id": ""},
        ],
    )
    # map both broker order ids to the row, as placement would
    ledger.add_order(row["id"], "axm-buy", role="entry", qty=10, status="filled", broker_order_id="buy-1")
    _leg(ledger, row["id"], cid="broker-o1", oid="o1", role="trim", qty=4)
    _leg(ledger, row["id"], cid="broker-o2", oid="o2", role="trim", qty=6)
    summary = sync_alpaca(broker, ledger)
    assert ledger.get(row["id"])["status"] == "closed"
    assert summary["closed_by_fill"].count("XLE") == 1


def test_a_filled_pending_row_keeps_its_bucket(ledger):
    row = ledger.open(symbol="ARKK", qty=0, bucket="speculative", status="pending", setup_type="speculative_momentum")
    broker = _FakeBroker(
        positions=[{"symbol": "ARKK", "qty": "20", "avg_entry_price": "50"}],
        orders=[],
        fills=[],
    )
    sync_alpaca(broker, ledger)
    after = ledger.get(row["id"])
    assert after["bucket"] == "speculative"
    assert after["setup_type"] == "speculative_momentum"
    assert after["status"] == "open"
    assert after["qty"] == 20


def test_an_expired_entry_cancels_the_pending_row(ledger):
    row = ledger.open(symbol="XLE", qty=0, status="pending", bucket="satellite")
    ledger.add_order(row["id"], "axm-entry", role="entry", qty=10, status="new", broker_order_id="dead-1")
    broker = _FakeBroker(
        positions=[],
        orders=[{"id": "dead-1", "symbol": "XLE", "status": "expired", "type": "limit", "side": "buy"}],
    )
    summary = sync_alpaca(broker, ledger)
    assert summary["cancelled_entries"] == ["XLE"]
    assert ledger.get(row["id"])["status"] == "cancelled"
