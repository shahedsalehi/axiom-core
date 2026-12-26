"""The execution service (plan P2-5/P2-9/P2-10).

These tests are the safety net for real money: each one pins a failure that used to be
possible — an order sized from a guessed NAV, a stop that never reached the broker, a trim
that became a buy, a live order without arming, a double-click that double-ordered.
"""

from __future__ import annotations

import pytest

from app.execution import oms
from app.execution import state as exec_state
from app.portfolio.ledger import LedgerStore
from app.portfolio.policy import save


class FakeBroker:
    """A tiny in-memory Alpaca. Records every call so a test can assert what was sent."""

    configured = True

    def __init__(self, *, equity=50_000.0, positions=None, orders=None, clock_open=True, quote=100.0, fail=None, fills=None):
        self.equity = equity
        self._positions = positions or []
        self._orders = orders or []
        self._fills = fills or []
        self.clock_open = clock_open
        self.quote_price = quote
        self.fail = fail
        self.placed: list[dict] = []
        self.replaced: list[tuple] = []
        self.cancelled: list[str] = []
        self.closed: list[str] = []

    def account(self):
        return {"equity": self.equity, "cash": self.equity, "buying_power": self.equity}

    def positions(self):
        return self._positions

    def clock(self):
        return {"is_open": self.clock_open}

    def quote(self, symbol):
        return {"symbol": symbol, "last": self.quote_price, "ask": self.quote_price}

    def orders(self, status="all", limit=100, **kw):
        return list(self._orders)

    def place_order(self, **kw):
        if self.fail:
            raise self.fail
        self.placed.append(kw)
        # A market sell with a recorded fill is filled synchronously, which is what a liquid
        # paper order looks like. Protective legs stay working.
        if (
            kw.get("side") == "sell"
            and kw.get("order_type") == "market"
            and self._fills
            and self._fills[-1].get("side", "sell") == "sell"
        ):
            return {"id": f"ord-{len(self.placed)}", "status": "filled", "filled_avg_price": self._fills[-1]["price"]}
        return {"id": f"ord-{len(self.placed)}", "status": "accepted"}

    def close_position(self, symbol):
        self.closed.append(symbol)
        return {"ok": True}

    def activities(self, activity_types="FILL", limit=100):
        return list(self._fills)

    def replace_order(self, order_id, **kw):
        self.replaced.append((order_id, kw))
        return {"id": order_id, "status": "replaced"}

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        return {"ok": True}


#: A broker position for the exit tests. The OMS now refuses a trim/close/stop when the
#: broker does not hold the symbol, so an empty `positions()` is no longer a valid fixture
#: for a "sell" test.
XLE_HELD = [{"symbol": "XLE", "qty": 1000}]
NVDA_HELD = [{"symbol": "NVDA", "qty": 1000}]


@pytest.fixture
def ledger(tmp_path):
    return LedgerStore(db_path=str(tmp_path / "axiom.db"))


@pytest.fixture(autouse=True)
def _clean_exec_state(monkeypatch, tmp_path):
    """Each test starts un-halted and un-armed (the state table is the app DB)."""
    from app.execution import state as st

    st.resume("")


def _idea(**over):
    idea = {
        "symbol": "XLE",
        "side": "long",
        "instrument": "etf",
        "entry": 100.0,
        "stop": 95.0,
        "target": 112.0,
        "stop_atr": 1.6,
        "set_atr": True,
        "setup_type": "pullback_in_uptrend",
        "thesis": "energy rotation",
        "invalidation": "close below 95",
        "horizon_days": 15,
    }
    idea.update(over)
    return idea


# --- the happy path ----------------------------------------------------------------


def test_submit_sizes_from_the_risk_budget_and_writes_the_ledger(ledger):
    broker = FakeBroker()
    result = oms.submit(_idea(), client=broker, ledger=ledger)
    assert result["status"] == "placed"
    sent = broker.placed[0]
    # NAV 50k, 0.75% = $375, $5 per share ⇒ 75 by risk, 7% cap ⇒ 35 shares.
    assert sent["qty"] == 35
    assert sent["order_class"] == "bracket"
    assert sent["time_in_force"] == "gtc"
    assert sent["stop_loss"] == 95.0 and sent["take_profit"] == 112.0
    assert sent["client_order_id"].startswith("axm-")
    row = ledger.get(result["ledger_id"])
    assert row["symbol"] == "XLE" and row["stop_plan"] == 95.0
    assert row["setup_type"] == "pullback_in_uptrend"
    assert ledger.orders(row["id"])[0]["client_order_id"] == sent["client_order_id"]


def test_dry_run_computes_everything_and_sends_nothing(ledger):
    broker = FakeBroker()
    result = oms.submit(_idea(), client=broker, ledger=ledger, dry_run=True)
    assert result["status"] == "dry_run" and broker.placed == []
    assert result["qty"] == 35 and result["risk_dollars"] == pytest.approx(175.0)
    assert ledger.list() == []


def test_client_order_id_is_stable_for_the_same_idea_and_plan(ledger):
    a = oms.submit(_idea(plan_id="p1", idea_id="i1"), client=FakeBroker(), ledger=ledger, dry_run=True)
    b = oms.submit(_idea(plan_id="p1", idea_id="i1"), client=FakeBroker(), ledger=ledger, dry_run=True)
    assert a["client_order_id"] == b["client_order_id"]


def test_a_market_entry_with_a_stop_becomes_an_oto_not_a_dropped_stop(ledger):
    broker = FakeBroker()
    result = oms.submit(_idea(entry=None), client=broker, ledger=ledger)
    assert result["status"] == "placed"
    sent = broker.placed[0]
    assert sent["order_type"] == "market"
    assert sent["order_class"] == "oto" and sent["stop_loss"] == 95.0


# --- refusals ----------------------------------------------------------------------


def test_refuses_without_equity_and_never_guesses_a_nav(ledger):
    broker = FakeBroker(equity=None)
    result = oms.submit(_idea(), client=broker, ledger=ledger)
    assert result["status"] == "refused" and result["stage"] == "account"
    assert broker.placed == []


def test_refuses_a_short_sale(ledger):
    result = oms.submit(_idea(side="short"), client=FakeBroker(), ledger=ledger)
    assert result["status"] == "refused" and result["stage"] == "instrument"


def test_refuses_an_equity_idea_without_a_stop(ledger):
    result = oms.submit(_idea(stop=None), client=FakeBroker(), ledger=ledger)
    assert result["status"] == "refused" and "stop" in result["reason"]


def test_refuses_a_stop_inside_the_noise_band(ledger):
    result = oms.submit(_idea(stop_atr=0.3), client=FakeBroker(), ledger=ledger)
    assert result["status"] == "refused" and result["stage"] == "policy"
    assert any(c["rule"] == "stop_distance" for c in result["checks"])


def test_refuses_when_the_market_is_closed(ledger):
    result = oms.submit(_idea(), client=FakeBroker(clock_open=False), ledger=ledger)
    assert result["status"] == "refused" and result["stage"] == "hours"


def test_refuses_a_stale_entry_far_from_the_last_trade(ledger):
    result = oms.submit(_idea(entry=130.0, stop=120.0, target=160.0), client=FakeBroker(quote=100.0), ledger=ledger)
    assert result["status"] == "refused" and result["stage"] == "quote"


def test_halt_blocks_every_submission(exec_state_test=None):
    exec_state.halt("testing", "")
    broker = FakeBroker()
    result = oms.submit(_idea(), client=broker)
    assert result["status"] == "refused" and result["stage"] == "halt"
    assert broker.placed == []
    exec_state.resume("")


def test_live_submission_requires_arming(ledger):
    broker = FakeBroker()
    result = oms.submit(_idea(), client=broker, ledger=ledger, account_mode="live")
    assert result["status"] == "refused" and result["stage"] == "live_gate"
    assert broker.placed == []


def test_trade_budget_warns_but_still_places(ledger):
    save({"cadence": {"max_trades_per_week": 1}}, "")
    ledger.open(symbol="OLD", qty=1, avg_entry=10.0, broker="alpaca", account_mode="paper")
    broker = FakeBroker()
    result = oms.submit(_idea(), client=broker, ledger=ledger)
    assert result["status"] == "placed"
    assert any(c["rule"] == "trade_budget" for c in result["checks"])


def test_cash_account_limits_entries_per_session(ledger):
    save({"account": {"type": "cash", "max_open_entries_same_session": 0}}, "")
    result = oms.submit(_idea(), client=FakeBroker(), ledger=ledger)
    assert result["status"] == "refused" and result["stage"] == "cash"


def test_duplicate_client_order_id_is_reported_not_failed(ledger):
    from app.data.alpaca import AlpacaError

    broker = FakeBroker(fail=AlpacaError("Alpaca 422: client_order_id must be unique"))
    result = oms.submit(_idea(), client=broker, ledger=ledger)
    assert result["status"] == "already_submitted"


# --- options -----------------------------------------------------------------------


def test_option_idea_is_sized_by_the_premium(ledger):
    broker = FakeBroker()
    idea = {
        "symbol": "AAPL",
        "instrument": "call",
        "side": "long",
        "entry": 200.0,
        "stop": 190.0,
        "premium": 2.40,
        "dte": 45,
        "spread_pct": 3.0,
        "occ": "AAPL260116C00200000",
        "bucket": "speculative",
    }
    result = oms.submit(idea, client=broker, ledger=ledger)
    assert result["status"] == "placed"
    sent = broker.placed[0]
    # speculative 0.50% of 50k = $250; one contract costs $240 ⇒ 1 contract, $240 at risk.
    assert sent["qty"] == 1
    assert sent["limit_price"] == 2.40
    assert sent.get("stop_loss") is None and sent.get("order_class") is None


def test_option_outside_the_dte_window_is_refused(ledger):
    broker = FakeBroker()
    idea = {"symbol": "AAPL", "instrument": "call", "entry": 200.0, "premium": 2.4, "dte": 5, "occ": "X"}
    result = oms.submit(idea, client=broker, ledger=ledger)
    assert result["status"] == "refused" and result["stage"] == "quote"


# --- trims and closes --------------------------------------------------------------


def test_trim_refuses_when_the_broker_holds_no_position(ledger):
    """A stale ledger row must never become a SELL into an empty account (short)."""
    row = ledger.open(symbol="XLE", qty=100, avg_entry=90.0, stop_plan=85.0)
    broker = FakeBroker(positions=[])
    result = oms.trim(row["id"], 0.5, client=broker, ledger=ledger)
    assert result["status"] == "refused" and result["stage"] == "broker_position"
    assert "holds no position" in result["reason"]
    assert broker.placed == [] and broker.cancelled == []


def test_close_and_stop_also_refuse_a_stale_ledger_row(ledger):
    row = ledger.open(symbol="XLE", qty=10, avg_entry=90.0, stop_plan=85.0)
    broker = FakeBroker(positions=[])
    assert oms.close_position(row["id"], client=broker, ledger=ledger)["stage"] == "broker_position"
    assert oms.modify_stop(row["id"], 90.0, client=broker, ledger=ledger)["stage"] == "broker_position"
    assert broker.placed == []


def test_trim_cancels_legs_first_then_sells_and_rearms_a_stop(ledger):
    """Order of operations: legs reserve the qty, so cancel → sell → re-place (F7)."""
    row = ledger.open(symbol="XLE", qty=100, avg_entry=90.0, stop_plan=85.0)
    broker = FakeBroker(
        positions=XLE_HELD,
        orders=[{"id": "stop-1", "symbol": "XLE", "stop_price": "85", "type": "stop", "side": "sell"}],
    )
    result = oms.trim(row["id"], 0.5, client=broker, ledger=ledger)
    assert result["status"] == "trimmed"
    assert broker.cancelled == ["stop-1"]  # legs first
    sent = broker.placed[0]
    assert sent["side"] == "sell" and sent["qty"] == 50 and sent["order_type"] == "market"
    # protection re-armed for the remaining 50, as a stop
    rearm = broker.placed[1]
    assert rearm["side"] == "sell" and rearm["qty"] == 50 and rearm["order_type"] == "stop"
    assert ledger.get(row["id"])["qty"] == 50


def test_trim_to_zero_closes_with_the_real_fill_price(ledger):
    row = ledger.open(symbol="XLE", qty=10, avg_entry=90.0, stop_plan=85.0)
    broker = FakeBroker(
        positions=XLE_HELD,
        fills=[{"symbol": "XLE", "side": "sell", "qty": 10.0, "price": 95.0}],
    )
    result = oms.trim(row["id"], 1.0, client=broker, ledger=ledger)
    assert result["status"] == "closed"
    closed = ledger.get(row["id"])
    assert closed["status"] == "closed"
    assert closed["realized_pl"] == pytest.approx(50.0)  # (95-90)*10
    assert closed["r_multiple"] == pytest.approx(1.0)


def test_close_position_records_the_exit_not_just_a_status(ledger):
    row = ledger.open(symbol="XLE", qty=10, avg_entry=90.0, stop_plan=85.0)
    broker = FakeBroker(
        positions=XLE_HELD,
        orders=[{"id": "stop-1", "symbol": "XLE", "stop_price": "85", "side": "sell"}],
        fills=[{"symbol": "XLE", "side": "sell", "qty": 10.0, "price": 95.0}],
    )
    result = oms.close_position(row["id"], client=broker, ledger=ledger)
    assert result["status"] == "closed"
    # The close sells this ledger row's quantity; `DELETE /positions/{symbol}` would liquidate
    # a second ledger row that happens to share the symbol.
    assert broker.closed == []
    assert broker.placed[0]["side"] == "sell" and broker.placed[0]["qty"] == 10
    assert broker.cancelled == ["stop-1"]  # legs cancelled first
    closed = ledger.get(row["id"])
    assert closed["status"] == "closed"
    assert closed["avg_exit"] == 95.0 and closed["realized_pl"] == pytest.approx(50.0)


def test_modify_stop_replaces_only_a_sell_stop_and_records_it(ledger):
    row = ledger.open(symbol="XLE", qty=10, avg_entry=90.0, stop_plan=85.0)
    broker = FakeBroker(
        positions=XLE_HELD,
        orders=[{"id": "stop-1", "symbol": "XLE", "stop_price": "85", "side": "sell"}],
    )
    result = oms.modify_stop(row["id"], 90.0, client=broker, ledger=ledger)
    assert result["status"] == "stop_moved"
    assert broker.replaced[0] == ("stop-1", {"stop_price": 90.0})
    assert ledger.get(row["id"])["stop_plan"] == 90.0


def test_modify_stop_ignores_a_buy_stop_and_refuses_widening(ledger):
    row = ledger.open(symbol="XLE", qty=10, avg_entry=90.0, stop_plan=85.0)
    broker = FakeBroker(
        positions=XLE_HELD,
        orders=[{"id": "buy-stop", "symbol": "XLE", "stop_price": "95", "side": "buy"}],
    )
    # a buy-stop is not this position's protection, so a new sell-stop is PLACED
    result = oms.modify_stop(row["id"], 88.0, client=broker, ledger=ledger)
    assert result["status"] == "stop_moved"
    assert broker.replaced == []
    assert broker.placed and broker.placed[0]["side"] == "sell" and broker.placed[0]["order_type"] == "stop"
    # widening (down) is refused
    widened = oms.modify_stop(row["id"], 80.0, client=broker, ledger=ledger)
    assert widened["status"] == "refused" and "increases risk" in widened["reason"]


def test_modify_stop_refuses_a_stop_at_or_above_the_last_price(ledger):
    row = ledger.open(symbol="XLE", qty=10, avg_entry=90.0, stop_plan=85.0)
    result = oms.modify_stop(
        row["id"], 100.0, client=FakeBroker(positions=XLE_HELD, quote=100.0), ledger=ledger
    )
    assert result["status"] == "refused" and "immediately" in result["reason"]


def test_cash_account_refuses_when_buying_power_is_short(ledger):
    """Unsettled proceeds are not reusable, so buying power is read at submit time (P2-10)."""
    save({"account": {"type": "cash", "max_open_entries_same_session": 5}}, "")
    broker = FakeBroker()
    broker.account = lambda: {"equity": 50_000.0, "cash": 10_000.0, "buying_power": 100.0}
    result = oms.submit(_idea(), client=broker, ledger=ledger)
    assert result["status"] == "refused" and result["stage"] == "cash"
    assert "settlement" in result["reason"]
    assert broker.placed == []


# --- Q0: routing, queueing, leg attribution ----------------------------------------


def test_trim_of_an_imported_holding_is_refused(ledger):
    ledger.import_holdings([{"symbol": "VOO", "qty": 10}], broker="questrade")
    row = ledger.list(status="open")[0]
    result = oms.trim(row["id"], 0.5, client=FakeBroker(), ledger=ledger)
    assert result["status"] == "refused" and result["stage"] == "not_tradable"


def test_execute_idea_routes_verdicts_instead_of_buying_them(ledger):
    """F4: a plan's trim/close/hold/rejected/skip entries must not become opens."""
    held = ledger.open(symbol="NVDA", qty=100, avg_entry=100.0, stop_plan=95.0)
    broker = FakeBroker(
        equity=250_000.0,
        positions=NVDA_HELD,
        fills=[{"symbol": "NVDA", "side": "sell", "qty": 25.0, "price": 110.0}],
    )
    plan = [
        {"symbol": "XLE", "action": "open", "entry": 100.0, "stop": 95.0, "target": 112.0, "bucket": "satellite"},
        {"symbol": "NVDA", "action": "trim", "ledger_id": held["id"], "fraction": 0.25},
        {"symbol": "NVDA", "action": "close", "ledger_id": held["id"]},
        {"symbol": "GLD", "action": "tighten_stop", "ledger_id": held["id"], "new_stop": 99.0},
        {"symbol": "SPY", "action": "hold"},
        {"symbol": "QQQ", "action": "open", "rejected_reason": "an entry needs a stop"},
        {"symbol": "IWM", "action": "open", "entry": 200.0, "stop": 190.0, "sizing": "skip"},
    ]
    results = [oms.execute_idea(i, client=broker, ledger=ledger) for i in plan]
    statuses = [r["status"] for r in results]
    assert statuses[0] == "placed"
    assert statuses[1] == "trimmed"
    assert statuses[2] in ("closed", "closing")
    assert statuses[3] == "stop_moved"
    assert statuses[4] == "skipped"
    assert statuses[5] == "skipped" and "rejected" in results[5]["reason"]
    assert statuses[6] == "skipped" and "risk desk" in results[6]["reason"]
    buys = [p for p in broker.placed if p["side"] == "buy"]
    assert len(buys) == 1


def test_execute_idea_applies_the_risk_desk_multiplier(ledger):
    broker = FakeBroker()
    idea = {"symbol": "XLE", "action": "open", "entry": 100.0, "stop": 50.0, "target": 200.0, "bucket": "satellite"}
    half = oms.execute_idea({**idea, "sizing": "half"}, client=broker, ledger=ledger, dry_run=True)
    full = oms.execute_idea({**idea, "sizing": "full"}, client=broker, ledger=ledger, dry_run=True)
    assert half["status"] == "dry_run" and full["status"] == "dry_run"
    assert half["qty"] == full["qty"] // 2


def test_closed_market_queues_when_asked(ledger):
    broker = FakeBroker(clock_open=False)
    result = oms.submit(_idea(), client=broker, ledger=ledger, queue_if_closed=True)
    assert result["status"] == "queued" and broker.placed == []
    assert "order window" in result["reason"]


def test_client_orders_carry_their_legs_for_attribution(ledger):
    class LegBroker(FakeBroker):
        def place_order(self, **kw):
            self.placed.append(kw)
            return {
                "id": "parent-1",
                "status": "accepted",
                "legs": [
                    {"id": "leg-stop", "side": "sell", "type": "stop", "qty": kw["qty"], "stop_price": 95.0},
                    {"id": "leg-tp", "side": "sell", "type": "limit", "qty": kw["qty"], "limit_price": 112.0},
                ],
            }

    broker = LegBroker()
    result = oms.submit(_idea(), client=broker, ledger=ledger)
    assert result["status"] == "placed"
    orders = ledger.orders(result["ledger_id"])
    by_broker = {o["broker_order_id"]: o for o in orders}
    assert by_broker["leg-stop"]["role"] == "stop"
    assert by_broker["leg-tp"]["role"] == "target"
    assert ledger.ledger_id_for_broker_order("leg-stop") == result["ledger_id"]


def test_household_nav_sizes_risk_but_the_account_caps_the_position(ledger):
    """Two NAVs (review #2 §4.1): risk on 250k, position capped by the 25k account."""
    broker = FakeBroker(equity=25_000.0)
    idea = _idea(entry=100.0, stop=90.0, target=130.0)  # $10 per share, R:R 3
    result = oms.submit(idea, client=broker, ledger=ledger, risk_nav=250_000.0, account_equity=25_000.0, dry_run=True)
    # risk: 0.75% of 250k = $1,875 -> 187 shares; account cap 35% of 25k = $8,750 -> 87 shares
    assert result["status"] == "dry_run"
    assert result["qty"] == 87
    assert result["size"]["binding_cap"] == "account"


def test_scaleout_tranches_split_the_position_and_all_stops_sum_to_it(ledger):
    """Q3-2: the arm helper itself (the fill path is covered by the lifecycle test)."""
    from app.execution.scaleouts import arm

    broker = FakeBroker()
    row = ledger.open(symbol="XLE", qty=70, avg_entry=100.0, stop_plan=95.0)
    result = arm(
        dict(row),
        [{"price": 108.0, "fraction": 0.5}, {"price": 112.0, "fraction": 0.5}],
        client=broker,
        ledger=ledger,
    )
    assert result["status"] == "armed"
    ocos = [p for p in broker.placed if p.get("order_class") == "oco"]
    assert len(ocos) == 2 and sum(o["qty"] for o in ocos) == 70
    assert all(o["stop_loss"] == 95.0 for o in ocos)
    roles = [o["role"] for o in ledger.orders(row["id"])]
    assert "target_1" in roles and "target_2" in roles


def test_a_failed_scaleout_restores_a_stop_for_the_whole_position(ledger):
    """If no tranche can be placed, the cancelled stop must come back in the same call."""
    from app.execution.scaleouts import arm

    class _NoOco(FakeBroker):
        def place_order(self, **kwargs):
            if kwargs.get("order_class") == "oco":
                raise RuntimeError("options/order endpoint down")
            return super().place_order(**kwargs)

    broker = _NoOco()
    row = ledger.open(symbol="XLE", qty=70, avg_entry=100.0, stop_plan=95.0)
    result = arm(
        dict(row),
        [{"price": 108.0, "fraction": 0.5}, {"price": 112.0, "fraction": 0.5}],
        client=broker,
        ledger=ledger,
    )
    assert result["status"] == "refused" and result["stop_restored"] is True
    stops = [p for p in broker.placed if p.get("order_type") == "stop"]
    assert len(stops) == 1 and stops[0]["qty"] == 70 and stops[0]["stop_price"] == 95.0
    assert "stop" in [o["role"] for o in ledger.orders(row["id"])]


# --- bracket legs, unreadable books and restore-on-failure -----------------------------


def test_trim_sees_a_brackets_child_stop(ledger):
    """A bracket's legs are children; reading only top-level orders missed them entirely."""
    row = ledger.open(symbol="XLE", qty=100, avg_entry=90.0, stop_plan=85.0)
    broker = FakeBroker(
        positions=XLE_HELD,
        orders=[
            {
                "id": "parent-1",
                "symbol": "XLE",
                "side": "buy",
                "order_class": "bracket",
                "status": "filled",
                "legs": [
                    {"id": "child-stop", "side": "sell", "type": "stop", "stop_price": "85", "status": "new"},
                    {"id": "child-target", "side": "sell", "type": "limit", "limit_price": "100", "status": "new"},
                ],
            }
        ]
    )
    result = oms.trim(row["id"], 0.5, client=broker, ledger=ledger)
    assert result["status"] == "trimmed"
    assert set(broker.cancelled) == {"child-stop", "child-target"}
    assert any(p.get("order_type") == "stop" and p["qty"] == 50 for p in broker.placed)
    assert "child-stop" not in [o.get("broker_order_id") for o in ledger.orders(row["id"]) if o.get("status") == "new"]


def test_trim_refuses_when_the_order_book_cannot_be_read(ledger):
    """Unknown is not 'no legs': cancelling nothing would let a reserved qty reject the sell."""
    class _Blind(FakeBroker):
        def orders(self, status="all", limit=100, **kw):
            raise RuntimeError("order endpoint down")

    row = ledger.open(symbol="XLE", qty=100, avg_entry=90.0, stop_plan=85.0)
    broker = _Blind(positions=XLE_HELD)
    result = oms.trim(row["id"], 0.5, client=broker, ledger=ledger)
    assert result["status"] == "refused" and result["stage"] == "broker"
    assert broker.placed == [] and broker.cancelled == []
    assert ledger.get(row["id"])["qty"] == 100


def test_a_failed_trim_puts_the_cancelled_stop_back(ledger):
    class _RejectSell(FakeBroker):
        failed = False

        def place_order(self, **kwargs):
            if kwargs.get("side") == "sell" and kwargs.get("order_type") == "market" and not self.failed:
                self.failed = True
                raise RuntimeError("insufficient qty available")
            return super().place_order(**kwargs)

    row = ledger.open(symbol="XLE", qty=100, avg_entry=90.0, stop_plan=85.0)
    broker = _RejectSell(
        positions=XLE_HELD,
        orders=[{"id": "stop-1", "symbol": "XLE", "stop_price": "85", "side": "sell"}],
    )
    result = oms.trim(row["id"], 0.5, client=broker, ledger=ledger)
    assert result["status"] == "refused"
    assert result["protection_restored"] is True
    assert broker.cancelled == ["stop-1"]
    restored = [p for p in broker.placed if p.get("order_type") == "stop"]
    assert len(restored) == 1 and restored[0]["qty"] == 100
    assert ledger.get(row["id"])["status"] == "open"


def test_a_failed_close_puts_the_cancelled_stop_back(ledger):
    class _RejectClose(FakeBroker):
        def place_order(self, **kwargs):
            if kwargs.get("side") == "sell" and kwargs.get("order_type") == "market":
                raise RuntimeError("market closed")
            return super().place_order(**kwargs)

    row = ledger.open(symbol="XLE", qty=10, avg_entry=90.0, stop_plan=85.0)
    broker = _RejectClose(
        positions=XLE_HELD,
        orders=[{"id": "stop-1", "symbol": "XLE", "stop_price": "85", "side": "sell"}],
    )
    result = oms.close_position(row["id"], client=broker, ledger=ledger)
    assert result["status"] == "refused" and result["protection_restored"] is True
    assert [p for p in broker.placed if p.get("order_type") == "stop"]


def test_modify_stop_moves_every_scaleout_stop(ledger):
    row = ledger.open(symbol="XLE", qty=70, avg_entry=100.0, stop_plan=95.0)
    broker = FakeBroker(
        positions=XLE_HELD,
        orders=[
            {"id": "stop-a", "symbol": "XLE", "stop_price": "95", "side": "sell", "type": "stop"},
            {"id": "stop-b", "symbol": "XLE", "stop_price": "95", "side": "sell", "type": "stop"},
        ],
    )
    result = oms.modify_stop(row["id"], 98.0, client=broker, ledger=ledger)
    assert result["status"] == "stop_moved"
    assert [r[0] for r in broker.replaced] == ["stop-a", "stop-b"]
