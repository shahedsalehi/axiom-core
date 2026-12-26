"""Regression tests for Axiom v0.2 Batch 1 — Capital-Safety & OMS Integrity."""

from __future__ import annotations

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from app.core import db
from app.data import market_hours
from app.execution import intents, oms, state as exec_state
from app.jobs import maintenance
from app.jobs.store import JobStore
from app.portfolio.ledger import LedgerStore
from app.portfolio.policy import DEFAULT_POLICY
from app.portfolio.sync import sync_alpaca


class _FakeBroker:
    configured = True

    def __init__(
        self,
        *,
        equity: float = 100_000.0,
        positions: list[dict] | None = None,
        open_orders: list[dict] | None = None,
        all_orders: list[dict] | None = None,
        fills: list[dict] | None = None,
        quote: float = 100.0,
        fail: Exception | None = None,
    ):
        self.equity = equity
        self._positions = positions or []
        self._open_orders = open_orders or []
        self._all_orders = all_orders if all_orders is not None else list(self._open_orders)
        self._fills = fills or []
        self.quote_price = quote
        self.fail = fail
        self.placed: list[dict] = []

    def account(self) -> dict:
        return {"equity": self.equity, "cash": self.equity, "buying_power": self.equity}

    def positions(self) -> list[dict]:
        return list(self._positions)

    def clock(self) -> dict:
        return {"is_open": True}

    def quote(self, symbol: str) -> dict:
        return {"symbol": symbol, "last": self.quote_price, "ask": self.quote_price, "bid": self.quote_price}

    def orders(self, status: str = "all", limit: int = 100, nested: bool = False, **kw) -> list[dict]:
        rows = self._open_orders if status == "open" else self._all_orders
        if nested:
            return list(rows)
        return [{k: v for k, v in r.items() if k != "legs"} for r in rows]

    def activities(self, activity_types: str = "FILL", limit: int = 100, **kw) -> list[dict]:
        return list(self._fills)

    def place_order(self, **kw) -> dict:
        if self.fail:
            raise self.fail
        self.placed.append(kw)
        return {"id": f"ord-{len(self.placed)}", "status": "accepted"}


def _disable_facts_network(monkeypatch):
    monkeypatch.setattr(
        oms,
        "_facts",
        lambda symbol, entry, stop, want_earnings=True: {
            "atr": 2.0,
            "stop_atr": abs(entry - stop) / 2.0 if entry and stop else 2.0,
            "earnings_in_days": None,
        },
    )


def test_oms_add_failure_preserves_open_position(tmp_path, monkeypatch):
    _disable_facts_network(monkeypatch)
    store = LedgerStore(db_path=str(tmp_path / "axiom.db"))
    held = store.open(
        symbol="AAPL",
        qty=10.0,
        avg_entry=100.0,
        bucket="satellite",
        broker="alpaca",
        account_mode="paper",
        tradable=True,
        stop_plan=95.0,
        target_plan=115.0,
        status="open",
    )
    failing_client = _FakeBroker(
        equity=100_000.0,
        quote=102.0,
        fail=RuntimeError("broker timeout"),
    )
    idea = {
        "symbol": "AAPL",
        "action": "add",
        "side": "long",
        "bucket": "satellite",
        "entry": 102.0,
        "stop": 97.0,
        "target": 115.0,
        "order_type": "limit",
    }
    res = oms.submit(idea, client=failing_client, ledger=store, policy=DEFAULT_POLICY)
    assert res["status"] == "refused"
    after = store.get(held["id"])
    assert after is not None
    assert after["status"] == "open"
    assert after["qty"] == 10.0
    assert any(e["kind"] == "error" for e in store.events(held["id"]))

    # A brand-new pending row MUST still transition to cancelled on broker rejection.
    res_new = oms.submit(
        {**idea, "symbol": "MSFT", "action": "open"},
        client=failing_client,
        ledger=store,
        policy=DEFAULT_POLICY,
    )
    assert res_new["status"] == "refused"
    msft = store.get(res_new["ledger_id"])
    assert msft is not None
    assert msft["status"] == "cancelled"


def test_oms_execute_idea_forwards_intent_id(monkeypatch):
    captured: dict = {}

    def _fake_submit(idea, **kwargs):
        captured.update(kwargs)
        return {"status": "dry_run", "intent_id": kwargs.get("intent_id")}

    monkeypatch.setattr(oms, "submit", _fake_submit)
    res = oms.execute_idea(
        {"symbol": "NVDA", "action": "open", "entry": 100.0, "stop": 95.0, "target": 115.0},
        client=_FakeBroker(),
        policy=DEFAULT_POLICY,
        dry_run=True,
        intent_id="int_123",
    )
    assert res["intent_id"] == "int_123"
    assert captured["intent_id"] == "int_123"


def test_oms_modify_stop_allow_widen_uses_household_nav(tmp_path):
    store = LedgerStore(db_path=str(tmp_path / "axiom.db"))
    # Small position ($1,000) inside a $100,000 cash+equity account.
    # Widening stop from 95 -> 90 on 10 shares increases risk by $100 (0.10% of $100k NAV,
    # well under the 1% satellite budget, whereas against position-only $1k it would look like 10%).
    row = store.open(
        symbol="SPY",
        qty=10.0,
        avg_entry=100.0,
        bucket="satellite",
        broker="alpaca",
        account_mode="paper",
        tradable=True,
        stop_plan=95.0,
        target_plan=120.0,
        status="open",
    )
    client = _FakeBroker(
        equity=100_000.0,
        positions=[{"symbol": "SPY", "qty": "10"}],
        quote=102.0,
    )
    res = oms.modify_stop(
        row["id"],
        90.0,
        client=client,
        ledger=store,
        allow_widen=True,
        dry_run=True,
        account_mode="paper",
    )
    assert res["status"] == "dry_run"
    assert res["stop"] == 90.0


def test_execution_state_note_order_creates_missing_row_and_increments():
    assert exec_state.note_order("fresh_user") == 1
    assert exec_state.note_order("fresh_user") == 2
    assert exec_state.orders_today("fresh_user") == 2


def test_guard_check_filters_by_account_mode(monkeypatch):
    store = LedgerStore()
    # Open a paper position without a stop.
    store.open(
        symbol="TSLA",
        qty=5.0,
        avg_entry=200.0,
        bucket="satellite",
        broker="alpaca",
        account_mode="paper",
        tradable=True,
        stop_plan=190.0,
        status="open",
    )
    monkeypatch.setattr("app.portfolio.ledger.ledger_store", lambda: store)
    monkeypatch.setattr("app.portfolio.policy.load", lambda owner="": DEFAULT_POLICY)
    monkeypatch.setattr("app.portfolio.context.resolve_mode", lambda pol: "live")
    monkeypatch.setattr(
        "app.portfolio.context.broker_context",
        lambda mode: {"configured": True, "client": _FakeBroker(), "stop_symbols": set()},
    )
    out = maintenance.guard_check()
    assert out["ok"] is True
    assert out["mode"] == "live"
    assert out["unprotected"] == []


def test_sync_alpaca_recognizes_held_bracket_stop_and_vwap_multi_fill_exit(tmp_path):
    store = LedgerStore(db_path=str(tmp_path / "axiom.db"))
    row = store.open(
        symbol="USO",
        qty=40.0,
        avg_entry=95.0,
        bucket="satellite",
        broker="alpaca",
        account_mode="paper",
        tradable=True,
        stop_plan=90.0,
        target_plan=110.0,
        status="open",
    )
    # 1) Held bracket child stop only visible in status='all' with nested=True
    bracket_parent = {
        "id": "parent-1",
        "symbol": "USO",
        "status": "filled",
        "side": "buy",
        "legs": [
            {
                "id": "stop-leg-1",
                "symbol": "USO",
                "side": "sell",
                "type": "stop",
                "stop_price": "90.0",
                "qty": "40",
                "status": "held",
                "client_order_id": "axm-stop-1",
            }
        ],
    }
    client_protected = _FakeBroker(
        positions=[{"symbol": "USO", "qty": "40", "avg_entry_price": "95.0", "current_price": "98.0"}],
        open_orders=[],
        all_orders=[bracket_parent],
    )
    res_sync = sync_alpaca(client_protected, store, account_mode="paper")
    assert res_sync["unprotected"] == []

    # 2) Multi-fill close computes quantity-weighted VWAP exit (10 @ 100 + 30 @ 104 => 103.0)
    store.add_order(row["id"], "axm-exit-1", role="exit", qty=40.0, price=100.0, broker_order_id="exit-ord-1")
    client_closed = _FakeBroker(
        positions=[],
        open_orders=[],
        all_orders=[],
        fills=[
            {
                "symbol": "USO",
                "side": "sell",
                "qty": "10",
                "price": "100.0",
                "order_id": "exit-ord-1",
                "client_order_id": "axm-exit-1",
            },
            {
                "symbol": "USO",
                "side": "sell",
                "qty": "30",
                "price": "104.0",
                "order_id": "exit-ord-1",
                "client_order_id": "axm-exit-1",
            },
        ],
    )
    res_close = sync_alpaca(client_closed, store, account_mode="paper")
    assert "USO" in res_close["closed_by_fill"]
    closed = store.get(row["id"])
    assert closed is not None
    assert closed["status"] == "closed"
    assert closed["avg_exit"] == pytest.approx(103.0)


def test_market_hours_memorial_day_and_early_closes():
    # 2026: May has 4 Mondays; Memorial Day is May 25 (NOT June 1!)
    assert market_hours.is_session_date(date(2026, 5, 25)) is False
    assert market_hours.is_session_date(date(2026, 6, 1)) is True
    # 2025: May 26 is Memorial Day
    assert market_hours.is_session_date(date(2025, 5, 26)) is False
    # Black Friday 2026 closes at 13:00 ET
    black_friday = date(2026, 11, 27)
    assert market_hours.session_close_time(black_friday) == time(13, 0)
    et = ZoneInfo("America/New_York")
    assert market_hours.is_market_open(datetime(2026, 11, 27, 12, 30, tzinfo=et)) is True
    assert market_hours.is_market_open(datetime(2026, 11, 27, 13, 5, tzinfo=et)) is False


def test_schema_v32_indexes_and_crash_reapers():
    assert db.CURRENT_SCHEMA_VERSION >= 32
    with db.connect_ready() as conn:
        idx_rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND name IN ('idx_ledger_orders_broker_id', 'idx_positions_ledger_active_lookup')"
        ).fetchall()
        assert {r["name"] for r in idx_rows} == {
            "idx_ledger_orders_broker_id",
            "idx_positions_ledger_active_lookup",
        }

    # Stuck processing intent is reaped
    intent = intents.create("open", {"idea": {"symbol": "SPY"}}, owner="u1", mode="paper")
    assert intents.claim(intent["id"]) is True
    reaped = intents.reap_stuck(max_age_s=0.0, now=10_000_000_000.0)
    assert intent["id"] in reaped
    assert intents.get(intent["id"])["status"] == "refused"

    # Orphaned running cron run is reaped
    jstore = JobStore()
    job = jstore.create(
        {
            "name": "orphaned-test",
            "schedule_kind": "interval",
            "schedule_expr": "60",
            "job_kind": "maintenance",
            "payload": {"task": "guard_check"},
        }
    )
    run_id = jstore.start_run(job["id"])
    assert jstore.get_run(run_id)["status"] == "running"
    count = jstore.reap_orphaned_runs()
    assert count >= 1
    after_run = jstore.get_run(run_id)
    assert after_run["status"] == "error"
    assert after_run["error"] == "interrupted by server restart"
