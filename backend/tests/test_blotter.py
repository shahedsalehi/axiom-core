"""Tests for the live trade blotter + plan-vs-execution (feature #7)."""

from __future__ import annotations

import pytest

from app.blotter import blotter, plan_vs_execution


class _FakeClient:
    configured = True

    def __init__(self, orders=None):
        self._orders = orders or []

    def orders(self, status="all", limit=50, symbol=""):
        return self._orders


def _factory(orders_by_mode):
    def make(mode):
        return _FakeClient(orders_by_mode.get(bool(mode), []))

    return make


class _NoKeyClient:
    configured = False

    def orders(self, status="all", limit=50, symbol=""):
        return []


class _EmptyBook:
    def list(self):
        return []


class _FakePlanStore:
    def __init__(self, ideas):
        self._ideas = ideas
        self._summaries = [{"id": "p1", "date": "2026-08-17", "title": "Test plan"}]

    def list(self, limit=50):
        return self._summaries

    def get(self, pid):
        return {"id": pid, "trade_plan": self._ideas}


def test_empty_blotter_graceful(monkeypatch):
    monkeypatch.setattr("app.data.paper.paper_book", lambda: _EmptyBook())
    res = blotter(client_factory=lambda mode: _NoKeyClient())
    assert res["count"] == 0
    assert res["orders"] == []
    assert res["sources"] == []
    assert res["working_count"] == 0
    assert res["note"]


def test_blotter_normalizes_alpaca_orders(monkeypatch):
    monkeypatch.setattr("app.data.paper.paper_book", lambda: _EmptyBook())
    orders = [
        {
            "id": "ord1",
            "symbol": "AAPL",
            "qty": "10",
            "filled_qty": "10",
            "side": "buy",
            "type": "limit",
            "order_class": "bracket",
            "limit_price": "150.25",
            "stop_price": None,
            "status": "filled",
            "time_in_force": "day",
            "filled_avg_price": "150.10",
            "submitted_at": "2026-08-17T13:00:00Z",
            "filled_at": "2026-08-17T13:01:00Z",
        },
        {
            "id": "ord2",
            "symbol": "MSFT",
            "qty": "5",
            "filled_qty": "2",
            "side": "sell",
            "type": "limit",
            "order_class": None,
            "limit_price": "430.00",
            "stop_price": None,
            "status": "partially_filled",
            "time_in_force": "day",
            "filled_avg_price": "429.50",
            "submitted_at": "2026-08-17T14:00:00Z",
        },
    ]
    res = blotter(limit=100, paper=True, client_factory=_factory({True: orders}))
    assert res["count"] == 2
    assert res["sources"] == ["alpaca-paper"]
    rows = {r["id"]: r for r in res["orders"]}
    a = rows["ord1"]
    assert a["source"] == "alpaca" and a["account"] == "paper"
    assert a["avg_fill_price"] == 150.10
    assert a["filled_qty"] == 10 and a["qty"] == 10
    assert a["status"] == "filled"
    assert a["working"] is False and a["partial"] is False
    assert a["commission"] is None
    b = rows["ord2"]
    assert b["working"] is True and b["partial"] is True
    assert b["filled_qty"] == 2 and b["qty"] == 5
    assert b["avg_fill_price"] == 429.50
    # working orders sort to the top
    assert res["orders"][0]["id"] == "ord2"
    assert res["working_count"] == 1
    assert res["filled_count"] == 1
    assert res["partial_count"] == 1


def test_blotter_live_only_excludes_paper_book(monkeypatch):
    monkeypatch.setattr("app.data.paper.paper_book", lambda: _EmptyBook())
    orders = [
        {
            "id": "live1",
            "symbol": "NVDA",
            "qty": "3",
            "filled_qty": "0",
            "side": "buy",
            "type": "market",
            "order_class": None,
            "status": "new",
            "time_in_force": "day",
            "submitted_at": "2026-08-17T16:00:00Z",
        }
    ]
    res = blotter(limit=100, paper=False, client_factory=_factory({False: orders}))
    assert res["count"] == 1
    row = res["orders"][0]
    assert row["source"] == "alpaca" and row["account"] == "live"
    assert row["working"] is True
    assert res["sources"] == ["alpaca-live"]


def test_blotter_includes_paper_book(monkeypatch):
    entries = [
        {"id": "abc", "symbol": "tsla", "qty": 12.0, "avg_cost": 250.5, "created_at": 1750000000.0, "strategy": "trend", "error": None},
        {"id": "bad", "symbol": "nflx", "qty": 0.0, "avg_cost": 0.0, "created_at": 1750001000.0, "strategy": "meanrev", "error": "no data"},
    ]

    class _Book:
        def list(self):
            return entries

    monkeypatch.setattr("app.data.paper.paper_book", lambda: _Book())
    res = blotter(limit=100, paper=True, client_factory=_factory({}))
    rows = {r["id"]: r for r in res["orders"]}
    p = rows["paper-abc"]
    assert p["source"] == "paper" and p["account"] == "paper-book"
    assert p["avg_fill_price"] == 250.5
    assert p["filled_qty"] == 12 and p["qty"] == 12
    assert p["status"] == "filled" and p["working"] is False
    assert p["symbol"] == "TSLA"
    assert p["side"] == "buy"
    assert rows["paper-bad"]["status"] == "failed"
    assert "paper-book" in res["sources"]


def test_blotter_partial_source_failure_never_raises(monkeypatch):
    monkeypatch.setattr("app.data.paper.paper_book", lambda: _EmptyBook())

    class _BoomClient:
        configured = True

        def orders(self, status="all", limit=50, symbol=""):
            raise RuntimeError("network down")

    res = blotter(limit=100, paper=True, client_factory=lambda mode: _BoomClient())
    assert res["count"] == 0
    assert res["note"] and "unavailable" in res["note"]


def test_plan_vs_execution_slippage(monkeypatch):
    import app.agent.plan as plan_mod

    ideas = [
        {"symbol": "AAPL", "side": "buy", "entry": 150.00, "size": 10},
        {"symbol": "MSFT", "side": "buy", "entry": 430.00, "size": 5},
        {"symbol": "TSLA", "side": "sell", "entry": 250.00, "size": 4},
        {"symbol": "GOOG", "side": "buy", "entry": 180.00, "size": 8},
    ]
    monkeypatch.setattr(plan_mod, "plan_store", lambda: _FakePlanStore(ideas))

    fills = [
        {"id": "f1", "symbol": "AAPL", "side": "buy", "qty": "10", "filled_qty": "10", "filled_avg_price": "150.50", "filled_at": "2026-08-17T15:00:00Z", "status": "filled"},
        {"id": "f2", "symbol": "MSFT", "side": "buy", "qty": "5", "filled_qty": "2", "filled_avg_price": "431.00", "filled_at": "2026-08-17T15:01:00Z", "status": "filled"},
        {"id": "f3", "symbol": "TSLA", "side": "sell", "qty": "4", "filled_qty": "4", "filled_avg_price": "249.50", "filled_at": "2026-08-17T15:02:00Z", "status": "filled"},
    ]
    res = plan_vs_execution(client_factory=_factory({True: fills}))
    rows = {r["symbol"]: r for r in res["rows"]}

    aapl = rows["AAPL"]
    assert aapl["status"] == "filled"
    assert aapl["fill_price"] == 150.50
    assert aapl["slippage"] == pytest.approx(0.50)
    assert aapl["slippage_bps"] == pytest.approx(0.50 / 150.00 * 10000)
    assert aapl["filled_pct"] == pytest.approx(1.0)

    msft = rows["MSFT"]
    assert msft["status"] == "partial"
    assert msft["slippage"] == pytest.approx(1.00)
    assert msft["filled_pct"] == pytest.approx(0.4)

    tsla = rows["TSLA"]
    assert tsla["status"] == "filled"
    assert tsla["slippage"] == pytest.approx(0.50)  # sold 0.50 below plan = adverse

    goog = rows["GOOG"]
    assert goog["status"] == "no_fill"
    assert goog["fill_price"] is None
    assert goog["slippage"] is None

    assert res["summary"]["ideas"] == 4
    assert res["summary"]["filled"] == 0
    assert res["summary"]["estimated"] == 3
    assert res["summary"]["partial"] == 0
    assert res["summary"]["no_fill"] == 1
    assert res["summary"]["avg_slippage_bps"] is None


def test_plan_vs_execution_no_plans_graceful(monkeypatch):
    import app.agent.plan as plan_mod

    monkeypatch.setattr(plan_mod, "plan_store", lambda: _FakePlanStore([]))
    res = plan_vs_execution(client_factory=_factory({}))
    assert res["rows"] == []
    assert res["summary"]["ideas"] == 0
    assert res["note"]


def test_linked_fills_follow_each_idea_on_a_reused_position(monkeypatch):
    from app.agent import plan as plan_mod
    from app.portfolio.ledger import ledger_store

    ideas = [
        {"idea_id": key, "symbol": "XLE", "side": "buy", "entry": 100, "size": "5%"}
        for key in ("first", "second", "unplaced")
    ]
    monkeypatch.setattr(plan_mod, "plan_store", lambda: _FakePlanStore(ideas))
    ledger = ledger_store()
    position = ledger.open(symbol="XLE", qty=2, avg_entry=100, plan_id="p1", idea_id="first")
    ledger.add_order(position["id"], "cid-1", qty=2, broker_order_id="broker-1", plan_id="p1", idea_id="first")
    ledger.add_order(position["id"], "cid-2", qty=4, plan_id="p1", idea_id="second")
    ledger.add_order(position["id"], "cid-2", qty=4, status="accepted")
    fills = [
        {"id": "broker-1", "symbol": "XLE", "side": "buy", "qty": "2", "filled_qty": "2", "filled_avg_price": "101"},
        {"id": "broker-2", "client_order_id": "cid-2", "symbol": "XLE", "side": "buy", "qty": "4",
         "filled_qty": "2", "filled_avg_price": "102"},
        {"id": "unrelated", "symbol": "XLE", "side": "buy", "qty": "4", "filled_qty": "4", "filled_avg_price": "109"},
    ]
    result = plan_vs_execution(client_factory=_factory({True: fills}))
    by_idea = {r["idea_id"]: r for r in result["rows"]}
    assert by_idea["first"]["fill_price"] == 101
    assert by_idea["second"]["attribution"] == "ledger"
    assert by_idea["second"]["fill_price"] == 102
    assert by_idea["second"]["filled_pct"] == 0.5
    assert by_idea["unplaced"]["status"] == "no_fill"
    assert result["summary"]["filled"] == 2
    assert result["summary"]["partial"] == 1
    assert result["summary"]["avg_slippage_bps"] == 150


def test_legacy_fill_cannot_be_assigned_to_duplicate_ideas(monkeypatch):
    from app.agent import plan as plan_mod

    idea = {"symbol": "XLE", "side": "buy", "entry": 100, "size": "5%"}
    monkeypatch.setattr(plan_mod, "plan_store", lambda: _FakePlanStore([idea, idea]))
    orders = [{"id": "standalone", "symbol": "XLE", "side": "buy", "qty": "2", "filled_qty": "2",
               "filled_avg_price": "101", "filled_at": "2026-08-17T15:00:00Z"}]
    result = plan_vs_execution(client_factory=_factory({True: orders}))
    assert [row["status"] for row in result["rows"]] == ["no_fill", "no_fill"]
    assert result["summary"]["estimated"] == 0


def test_exact_broker_snapshot_is_usable_when_feed_is_unconfigured(monkeypatch):
    from app.agent import plan as plan_mod
    from app.portfolio.ledger import ledger_store

    ideas = [{"idea_id": "cached", "symbol": "XLE", "side": "buy", "entry": 100, "size": "5%"}]
    monkeypatch.setattr(plan_mod, "plan_store", lambda: _FakePlanStore(ideas))
    ledger = ledger_store()
    position = ledger.open(symbol="XLE", qty=3, avg_entry=100.4)
    ledger.add_order(
        position["id"], "cached-1", qty=4, broker_order_id="broker-cached", plan_id="p1", idea_id="cached",
        raw={"id": "broker-cached", "side": "buy", "qty": "4", "filled_qty": "3", "filled_avg_price": "100.4"},
    )
    result = plan_vs_execution(client_factory=lambda mode: _NoKeyClient())
    assert result["rows"][0]["filled_pct"] == 0.75
    assert result["rows"][0]["fill_price"] == pytest.approx(100.4)


def test_plan_vs_execution_never_raises(monkeypatch):
    import app.agent.plan as plan_mod

    def boom_store():
        raise RuntimeError("store exploded")

    monkeypatch.setattr(plan_mod, "plan_store", boom_store)
    res = plan_vs_execution(client_factory=lambda mode: _NoKeyClient())
    assert res["rows"] == []
    assert res["note"]


# ---------- E3: a single bad row must not take down the blotter ----------


def test_blotter_skips_invalid_paper_entries(monkeypatch):
    entries = [
        None,
        "garbage",
        {"id": "ok", "symbol": "AAPL", "qty": 10.0, "avg_cost": 200.0, "created_at": 1750000000.0, "error": None},
        {"id": "z", "symbol": "msft", "qty": 5.0, "avg_cost": 400.0, "created_at": 1750000100.0, "error": None},
    ]

    class _Book:
        def list(self):
            return entries

    monkeypatch.setattr("app.data.paper.paper_book", lambda: _Book())
    res = blotter(limit=100, paper=True, client_factory=_factory({}))
    assert sorted(r["id"] for r in res["orders"]) == ["paper-ok", "paper-z"]
    assert res["note"] and "skipped" in res["note"]


def test_blotter_skips_none_alpaca_orders(monkeypatch):
    monkeypatch.setattr("app.data.paper.paper_book", lambda: _EmptyBook())
    orders = [
        None,
        {"id": "o1", "symbol": "AAPL", "qty": "1", "filled_qty": "0", "side": "buy", "type": "market", "status": "new", "submitted_at": "2026-08-17T16:00:00Z"},
    ]
    res = blotter(limit=100, paper=True, client_factory=_factory({True: orders}))
    assert [r["id"] for r in res["orders"]] == ["o1"]
    assert res["note"] and "skipped" in res["note"]


# ---------- E11: single symbol normalization everywhere ----------


def test_blotter_normalizes_alpaca_symbols(monkeypatch):
    monkeypatch.setattr("app.data.paper.paper_book", lambda: _EmptyBook())
    orders = [
        {"id": "o1", "symbol": " aapl ", "qty": "1", "filled_qty": "0", "side": "buy", "type": "market", "status": "new", "submitted_at": "2026-08-17T16:00:00Z"},
    ]
    res = blotter(limit=100, paper=True, client_factory=_factory({True: orders}))
    assert res["orders"][0]["symbol"] == "AAPL"


def test_norm_symbol_helper():
    from app.blotter import _norm_symbol

    assert _norm_symbol(" aapl ") == "AAPL"
    assert _norm_symbol(None) == ""
    assert _norm_symbol(123) == "123"


# ---------- E13: naive timestamps are assumed UTC ----------


def test_iso_ts_naive_assumed_utc():
    from app.blotter import _iso_ts

    assert _iso_ts("2026-01-01T00:00:00") == _iso_ts("2026-01-01T00:00:00Z")
    assert _iso_ts("2026-01-01T00:00:00+02:00") == _iso_ts("2026-01-01T00:00:00Z") - 7200


# ---------- E19: zero-qty non-error paper entries are flat, not ghost orders ----------


def test_blotter_skips_flat_zero_qty_paper_entries(monkeypatch):
    entries = [
        {"id": "flat", "symbol": "AAPL", "qty": 0.0, "avg_cost": 0.0, "created_at": 1750000000.0, "error": None},
        {"id": "real", "symbol": "MSFT", "qty": 5.0, "avg_cost": 400.0, "created_at": 1750000100.0, "error": None},
    ]

    class _Book:
        def list(self):
            return entries

    monkeypatch.setattr("app.data.paper.paper_book", lambda: _Book())
    res = blotter(limit=100, paper=True, client_factory=_factory({}))
    assert [r["id"] for r in res["orders"]] == ["paper-real"]


# ---------- E4/E5: plan-vs-execution account mode + partial detection ----------


def test_plan_vs_execution_respects_paper_param(monkeypatch):
    import app.agent.plan as plan_mod

    ideas = [{"symbol": "AAPL", "side": "buy", "entry": 150.0, "size": 10}]
    monkeypatch.setattr(plan_mod, "plan_store", lambda: _FakePlanStore(ideas))
    live_fills = [
        {"id": "l1", "symbol": "AAPL", "side": "buy", "qty": "10", "filled_qty": "10", "filled_avg_price": "151.0", "filled_at": "2026-08-17T15:00:00Z", "status": "filled"},
    ]
    res = plan_vs_execution(client_factory=_factory({False: live_fills}), paper=False)
    row = res["rows"][0]
    assert row["status"] == "filled"
    assert row["fill_price"] == 151.0


def test_plan_vs_execution_merges_both_accounts_by_default(monkeypatch):
    import app.agent.plan as plan_mod

    ideas = [
        {"symbol": "AAPL", "side": "buy", "entry": 150.0, "size": 10},
        {"symbol": "MSFT", "side": "buy", "entry": 430.0, "size": 5},
    ]
    monkeypatch.setattr(plan_mod, "plan_store", lambda: _FakePlanStore(ideas))
    paper_fills = [
        {"id": "p1", "symbol": "AAPL", "side": "buy", "qty": "10", "filled_qty": "10", "filled_avg_price": "151.0", "filled_at": "2026-08-17T15:00:00Z", "status": "filled"},
    ]
    live_fills = [
        {"id": "l1", "symbol": "MSFT", "side": "buy", "qty": "5", "filled_qty": "5", "filled_avg_price": "431.0", "filled_at": "2026-08-17T15:01:00Z", "status": "filled"},
    ]
    res = plan_vs_execution(client_factory=_factory({True: paper_fills, False: live_fills}))
    by_sym = {r["symbol"]: r for r in res["rows"]}
    assert by_sym["AAPL"]["fill_price"] == 151.0
    assert by_sym["MSFT"]["fill_price"] == 431.0
    assert res["summary"]["estimated"] == 2


def test_plan_vs_execution_ignores_zero_filled_orders(monkeypatch):
    import app.agent.plan as plan_mod

    ideas = [{"symbol": "AAPL", "side": "buy", "entry": 150.0, "size": 10}]
    monkeypatch.setattr(plan_mod, "plan_store", lambda: _FakePlanStore(ideas))
    fills = [
        {"id": "z1", "symbol": "AAPL", "side": "buy", "qty": "10", "filled_qty": "0", "filled_at": "2026-08-17T15:00:00Z", "status": "new"},
        {"id": "f1", "symbol": "AAPL", "side": "buy", "qty": "10", "filled_qty": "6", "filled_avg_price": "150.5", "filled_at": "2026-08-17T15:01:00Z", "status": "filled"},
    ]
    res = plan_vs_execution(client_factory=_factory({True: fills}))
    row = res["rows"][0]
    assert row["status"] == "partial"
    assert row["filled_pct"] == pytest.approx(0.6)


def test_plan_vs_execution_requests_all_order_statuses(monkeypatch):
    import app.agent.plan as plan_mod

    ideas = [{"symbol": "AAPL", "side": "buy", "entry": 150.0, "size": 10}]
    monkeypatch.setattr(plan_mod, "plan_store", lambda: _FakePlanStore(ideas))

    class _RecordingClient(_FakeClient):
        def __init__(self, orders=None):
            super().__init__(orders or [])
            self.requests = []

        def orders(self, status="all", limit=50, symbol=""):
            self.requests.append(status)
            return self._orders

    made = []

    def factory(mode):
        c = _RecordingClient()
        made.append(c)
        return c

    res = plan_vs_execution(client_factory=factory)
    assert res["rows"][0]["status"] == "no_fill"
    assert all(r == "all" for c in made for r in c.requests) and made


# ---------- E12: fills are bounded to the plan's creation date ----------


def test_plan_vs_execution_filters_fills_by_plan_date(monkeypatch):
    import app.agent.plan as plan_mod

    summaries = [{"id": "p1", "date": "2024-01-01", "title": "Old plan"}]

    class _Store(_FakePlanStore):
        def __init__(self, ideas):
            super().__init__(ideas)
            self._summaries = summaries

    ideas = [{"symbol": "AAPL", "side": "buy", "entry": 150.0, "size": 10}]
    monkeypatch.setattr(plan_mod, "plan_store", lambda: _Store(ideas))
    fills = [
        {"id": "old", "symbol": "AAPL", "side": "buy", "qty": "10", "filled_qty": "10", "filled_avg_price": "140.0", "filled_at": "2023-12-31T00:00:00Z", "status": "filled"},
        {"id": "new", "symbol": "AAPL", "side": "buy", "qty": "10", "filled_qty": "10", "filled_avg_price": "152.0", "filled_at": "2024-01-02T00:00:00Z", "status": "filled"},
    ]
    res = plan_vs_execution(client_factory=_factory({True: fills}))
    row = res["rows"][0]
    assert row["fill_price"] == 152.0
    assert row["slippage"] == pytest.approx(2.0)
    assert row["plan_id"] == "p1"
    assert row["plan_date"] == "2024-01-01"


# ---------- E14: market orders (no entry price) are counted separately ----------


def test_plan_vs_execution_market_order_no_reference_price(monkeypatch):
    import app.agent.plan as plan_mod

    ideas = [{"symbol": "AAPL", "side": "buy", "size": 10}]
    monkeypatch.setattr(plan_mod, "plan_store", lambda: _FakePlanStore(ideas))
    fills = [
        {"id": "f1", "symbol": "AAPL", "side": "buy", "qty": "10", "filled_qty": "10", "filled_avg_price": "151.0", "filled_at": "2026-08-17T15:00:00Z", "status": "filled"},
    ]
    res = plan_vs_execution(client_factory=_factory({True: fills}))
    row = res["rows"][0]
    assert row["status"] == "filled"
    assert row["slippage"] is None
    assert row["slippage_bps"] is None
    assert row["reason"] == "market order — no reference price"
    assert res["summary"]["n_market_order"] == 0
    assert row["attribution"] == "estimated"


# ---------- E4 FINISH: the /api/blotter/plan-vs-execution route forwards `paper` ----------


def test_api_blotter_plan_vs_execution_forwards_paper_param(monkeypatch):
    from app.blotter import plan_vs_execution as _real  # noqa: F401  (ensure importable)
    from app.main import api_blotter_plan_vs_execution

    seen = []

    def fake(client_factory=None, paper=None, owner=None):
        seen.append(paper)
        return {"rows": [], "summary": {}, "note": ""}

    monkeypatch.setattr("app.blotter.plan_vs_execution", fake)

    api_blotter_plan_vs_execution(paper=True)
    assert seen == [True]

    api_blotter_plan_vs_execution(paper=False)
    assert seen == [True, False]
