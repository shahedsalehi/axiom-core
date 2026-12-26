"""The full trade lifecycle against a stateful fake broker (review #2 Q0-0b, Q5-4).

This is the test that would have caught "a stop-out never closes the ledger row": it drives the
same code path a paper soak does — order, fill, protect, stop-out, sync — and asserts on the
ledger, not on a mocked call.
"""

from __future__ import annotations

import pytest

from app.execution import oms
from app.portfolio.ledger import LedgerStore
from app.portfolio.monitor import unprotected_symbols
from app.portfolio.sync import sync_alpaca
from tests.fakes.fake_alpaca import FakeAlpaca


@pytest.fixture
def broker():
    b = FakeAlpaca(equity=100_000.0, cash=100_000.0)
    b.set_price("XLE", 100.0)
    return b


@pytest.fixture
def ledger(tmp_path):
    return LedgerStore(db_path=str(tmp_path / "axiom.db"))


def _idea(**over):
    idea = {
        "symbol": "XLE",
        "side": "long",
        "instrument": "etf",
        "entry": 100.0,
        "stop": 95.0,
        "target": 112.0,
        "horizon_days": 15,
        "setup_type": "pullback_in_uptrend",
        "bucket": "satellite",
    }
    idea.update(over)
    return idea


def test_entry_fill_stop_out_closes_the_trade_end_to_end(broker, ledger):
    # 1. entry: a limit order that the fake fills immediately (market open, price at the limit)
    result = oms.submit(_idea(), client=broker, ledger=ledger)
    assert result["status"] == "placed"
    row = ledger.get(result["ledger_id"])
    # NAV 100k, satellite risk 0.75% = $750, $5/share = 150 by risk; 7% cap = 70 shares.
    assert row["qty"] == 70 and row["status"] == "open" and row["stop_plan"] == 95.0
    # legs were recorded by their broker ids, so a leg fill is attributable
    roles = {o["role"] for o in ledger.orders(row["id"])}
    assert {"entry", "stop", "target"} <= roles

    # 2. the price falls through the stop: the fake fires the stop leg and books a fill
    fills = broker.advance("XLE", 94.0)
    assert fills, "the stop leg should have fired"

    # 3. sync attributes that fill to the position and closes it with P&L and R
    summary = sync_alpaca(broker, ledger)
    assert summary["closed_by_fill"] == ["XLE"]
    closed = ledger.get(row["id"])
    assert closed["status"] == "closed"
    assert closed["avg_exit"] == 95.0
    assert closed["realized_pl"] == pytest.approx((95.0 - 100.0) * 70)
    assert closed["r_multiple"] == pytest.approx(-1.0)

    # 4. open risk dropped, and the position is no longer "missing at the broker"
    assert oms.open_risk_pct(ledger, 100_000.0) == 0.0
    assert summary["ledger_missing_at_broker"] == []
    assert unprotected_symbols(ledger.list(status="open"), set()) == []


def test_target_hit_also_closes_the_row(broker, ledger):
    result = oms.submit(_idea(), client=broker, ledger=ledger)
    broker.advance("XLE", 112.5)
    sync_alpaca(broker, ledger)
    closed = ledger.get(result["ledger_id"])
    assert closed["status"] == "closed"
    assert closed["avg_exit"] == 112.0
    assert closed["r_multiple"] == pytest.approx(2.4)


def test_a_multi_target_entry_arms_one_oco_per_tranche(broker, ledger):
    """Q3-2: two targets become two OCOs whose stops together cover the whole position."""
    result = oms.submit(
        _idea(targets=[{"price": 108.0, "fraction": 0.5}, {"price": 112.0, "fraction": 0.5}]),
        client=broker,
        ledger=ledger,
    )
    assert result["status"] == "placed"
    row = ledger.get(result["ledger_id"])
    assert row["qty"] == 70

    open_orders = broker.orders(status="open", nested=True)
    ocos = [o for o in open_orders if o.get("order_class") == "oco"]
    assert len(ocos) == 2
    assert sum(float(o["qty"]) for o in ocos) == 70
    stop_qty = 0.0
    for parent in ocos:
        stops = [leg for leg in (parent.get("legs") or []) if leg.get("type") == "stop"]
        assert len(stops) == 1 and float(stops[0]["stop_price"]) == 95.0
        stop_qty += float(stops[0]["qty"])
    assert stop_qty == 70, "the tranche stops must sum to the position, not each cover it"

    # The first target fires: only that tranche's stop is cancelled, the rest stays protected.
    broker.advance("XLE", 108.5)
    sync_alpaca(broker, ledger)
    after = ledger.get(row["id"])
    assert after["status"] == "open" and after["qty"] == pytest.approx(35)
    still_open = [o for o in broker.orders(status="open", nested=True) if o.get("order_class") == "oco"]
    assert len(still_open) == 1 and float(still_open[0]["qty"]) == pytest.approx(35)


def test_a_trim_after_entry_leaves_protection_for_the_remainder(broker, ledger):
    result = oms.submit(_idea(), client=broker, ledger=ledger)
    row = ledger.get(result["ledger_id"])
    broker.set_price("XLE", 104.0)
    trimmed = oms.trim(row["id"], 0.5, client=broker, ledger=ledger)
    assert trimmed["status"] == "trimmed"
    after = ledger.get(row["id"])
    # 70 → 35 sold, 35 protected by a fresh stop order
    assert after["qty"] == 35
    open_sells = [
        o
        for o in broker.orders(status="open", nested=True)
        if o["symbol"] == "XLE" and o["side"] == "sell"
    ]
    assert open_sells, "the remainder must have a protective sell order"


def test_a_second_entry_adds_to_the_position_without_overwriting_it(broker, ledger):
    first = oms.submit(_idea(), client=broker, ledger=ledger)
    broker.set_price("XLE", 101.0)
    second = oms.submit(_idea(entry=101.0, stop=96.0), client=broker, ledger=ledger)
    # same position, quantity added only by the fills
    assert second["ledger_id"] == first["ledger_id"]
    row = ledger.get(first["ledger_id"])
    # 70 shares at 100 (7% cap), then 69 at 101 (the cap binds again) — total 139
    assert row["qty"] == 139
    assert row["bucket"] == "satellite"
    assert row["avg_entry"] == pytest.approx((100.0 * 70 + 101.0 * 69) / 139)


def test_duplicate_client_order_id_is_one_order(broker, ledger):
    first = oms.submit(_idea(), client=broker, ledger=ledger, dry_run=True)
    cid = first["client_order_id"]
    broker.place_order(
        symbol="XLE", qty=1, side="buy", order_type="limit", limit_price=100.0, client_order_id=cid
    )
    with pytest.raises(Exception) as exc:
        broker.place_order(
            symbol="XLE", qty=1, side="buy", order_type="limit", limit_price=100.0, client_order_id=cid
        )
    assert "client_order_id" in str(exc.value)


def test_the_same_lifecycle_runs_in_live_mode(monkeypatch, broker, ledger):
    """Q5-4: no code change between paper and live — only the gate."""
    from app.agent.config import AgentConfig
    from app.execution import state as exec_state

    AgentConfig().update({"alpaca_live_enabled": True})
    exec_state.arm("", actor="test", account_last4="4242", days=1)
    try:
        paper_result = oms.submit(_idea(), client=broker, ledger=ledger, account_mode="paper")
        live_result = oms.submit(_idea(symbol="XLE"), client=broker, ledger=ledger, account_mode="live")
        assert paper_result["status"] == "placed"
        assert live_result["status"] in ("placed", "already_submitted")
        # same ledger semantics: one open position in each mode, both protected
        open_rows = ledger.list(status="open")
        assert open_rows
        assert all(r["stop_plan"] == 95.0 for r in open_rows)
    finally:
        AgentConfig().update({"alpaca_live_enabled": False})
        exec_state.disarm("")


def test_the_guard_restores_a_missing_stop_and_trails_up(monkeypatch, broker, ledger):
    """Q1-7/Q3-3: risk-reducing automation only — restore, never loosen."""
    from app.jobs import maintenance

    row = ledger.open(symbol="XLE", qty=10, avg_entry=100.0, stop_plan=95.0, tradable=True)
    broker._positions["XLE"] = {
        "symbol": "XLE", "qty": 10, "avg_entry_price": 100.0, "current_price": 106.0,
        "market_value": 1060.0, "unrealized_pl": 60.0, "side": "long",
    }
    broker.set_price("XLE", 106.0)

    monkeypatch.setattr("app.portfolio.context.broker_context", lambda mode: {
        "mode": mode, "configured": True, "equity": 100_000.0, "buying_power": 50_000.0,
        "stop_symbols": set(), "client": broker, "error": "",
    })
    result = maintenance.guard(force=True)
    assert any(r["symbol"] == "XLE" for r in result["restored"])
    # +1.2R: the stop moves to breakeven, never below the old stop
    assert any(t["symbol"] == "XLE" and t["to"] >= 100.0 for t in result["trailed"])
    after = ledger.get(row["id"])
    assert after["stop_plan"] >= 100.0
