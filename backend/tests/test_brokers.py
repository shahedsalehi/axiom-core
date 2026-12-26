"""Multi-broker aggregation tests (feature #27).

Covers the broker adapter abstraction: canonical normalization shapes,
aggregation totals math, the never-raise contract (a failing adapter must not
block the rest), graceful empty registry, and CSV demo adapter parsing.
No network is touched — all adapters are in-memory fakes.
"""

from __future__ import annotations

import csv

import pytest

from app.brokers import (
    BrokerAdapter,
    aggregate_cash,
    aggregate_orders,
    aggregate_positions,
    account_summary,
    list_brokers,
    normalize_order,
    normalize_position,
)
from app.brokers.base import ORDER_KEYS, POSITION_KEYS, _created_key, _num
from app.brokers.extra import CsvBrokerAdapter
from app.brokers.alpaca import AlpacaBrokerAdapter
from app.brokers.registry import _adapters_from


class _FakeBroker(BrokerAdapter):
    def __init__(self, name, positions=None, orders=None, cash=None):
        self.name = name
        self._positions = positions or []
        self._orders = orders or []
        self._cash = cash

    def account(self):
        return {"broker": self.name, "status": "ok", "cash": self._cash}

    def positions(self):
        return list(self._positions)

    def orders(self, limit=50):
        return list(self._orders)[:limit]

    def cash(self):
        return {"broker": self.name, "cash": self._cash or 0.0, "currency": "USD"}


class _BrokenBroker(_FakeBroker):
    def account(self):
        raise RuntimeError("account down")

    def positions(self):
        raise RuntimeError("positions down")

    def orders(self, limit=50):
        raise RuntimeError("orders down")

    def cash(self):
        raise RuntimeError("cash down")


def _two_brokers():
    a = _FakeBroker(
        "fake-a",
        positions=[
            {"symbol": "AAPL", "qty": 10, "avg_price": 150, "market_value": 1550, "unrealized_pl": 50},
            {"symbol": "MSFT", "qty": 5, "avg_price": 300, "market_value": 1600, "unrealized_pl": 100},
        ],
        orders=[
            {"id": "a1", "symbol": "AAPL", "side": "buy", "qty": 10, "filled_qty": 10, "avg_fill_price": 150, "status": "filled", "created": 1700000000},
            {"id": "a2", "symbol": "MSFT", "side": "sell", "qty": 5, "filled_qty": 0, "avg_fill_price": None, "limit_price": 310, "status": "new", "created": 1700000001},
        ],
        cash=25000.0,
    )
    b = _FakeBroker(
        "fake-b",
        positions=[
            {"symbol": "NVDA", "qty": 2, "avg_price": 100, "market_value": 220, "unrealized_pl": 20},
        ],
        orders=[
            {"id": "b1", "symbol": "NVDA", "side": "buy", "qty": 2, "filled_qty": 2, "avg_fill_price": 100, "status": "filled", "created": 1699999999},
        ],
        cash=5000.0,
    )
    return [a, b]


# ---------- normalization shapes ----------


def test_normalize_position_canonical_keys():
    row = normalize_position({}, broker="b")
    assert set(row) == set(POSITION_KEYS)
    assert row["broker"] == "b"
    assert row["qty"] == 0.0
    assert row["avg_price"] is None
    assert row["market_value"] is None
    assert row["unrealized_pl"] is None
    assert row["currency"] == "USD"


def test_normalize_position_fills_defaults_from_raw():
    row = normalize_position({"symbol": "aapl", "qty": "3", "avg_price": "100.5"}, broker="b")
    assert row["symbol"] == "AAPL"
    assert row["qty"] == 3.0
    assert row["avg_price"] == 100.5
    assert row["broker"] == "b"


def test_normalize_order_canonical_keys():
    row = normalize_order({}, broker="b")
    assert set(row) == set(ORDER_KEYS)
    assert row["broker"] == "b"
    assert row["status"] == "new"
    assert row["commission"] is None


# ---------- aggregation totals ----------


def test_aggregate_positions_totals_math():
    [a, b] = _two_brokers()
    res = aggregate_positions(adapters=[a, b])
    assert len(res["positions"]) == 3
    assert res["totals"]["positions"] == 3
    assert res["totals"]["market_value"] == pytest.approx(1550 + 1600 + 220)
    assert res["totals"]["unrealized_pl"] == pytest.approx(50 + 100 + 20)
    brokers = {p["broker"] for p in res["positions"]}
    assert brokers == {"fake-a", "fake-b"}


def test_aggregate_positions_tags_rows_even_without_raw_broker():
    a = _FakeBroker("fake-a", positions=[{"symbol": "AAPL", "qty": 1, "market_value": 100}])
    res = aggregate_positions(adapters=[a])
    assert res["positions"][0]["broker"] == "fake-a"


def test_aggregate_orders_sorted_and_capped():
    [a, b] = _two_brokers()
    res = aggregate_orders(limit=10, adapters=[a, b])
    assert res["count"] == 3
    assert res["orders"][0]["id"] == "a2"  # newest first
    assert {o["broker"] for o in res["orders"]} == {"fake-a", "fake-b"}
    capped = aggregate_orders(limit=2, adapters=[a, b])
    assert capped["count"] == 2


def test_aggregate_cash_totals():
    [a, b] = _two_brokers()
    res = aggregate_cash(adapters=[a, b])
    assert res["total"] == pytest.approx(30000.0)
    assert [r["name"] for r in res["brokers"]] == ["fake-a", "fake-b"]


# ---------- never-raise contract ----------


def test_failing_adapter_does_not_block_others():
    [a, b] = _two_brokers()
    broken = _BrokenBroker("broken", cash=None)
    pos = aggregate_positions(adapters=[a, broken, b])
    assert len(pos["positions"]) == 3
    assert pos["totals"]["positions"] == 3
    assert {p["broker"] for p in pos["positions"]} == {"fake-a", "fake-b"}
    ords = aggregate_orders(adapters=[a, broken, b])
    assert ords["count"] == 3
    cash = aggregate_cash(adapters=[a, broken, b])
    assert cash["total"] == pytest.approx(30000.0)
    brokers = list_brokers(adapters=[a, broken, b])
    by_name = {br["name"]: br for br in brokers}
    assert by_name["fake-a"]["status"] == "ok"
    assert by_name["broken"]["status"] == "error"
    assert "account down" in by_name["broken"]["note"]


def test_account_summary_with_broken_broker():
    [a, b] = _two_brokers()
    broken = _BrokenBroker("broken", cash=None)
    res = account_summary(adapters=[a, broken, b])
    assert res["totals"]["positions"] == 3
    assert res["totals"]["orders"] == 3
    assert res["totals"]["cash"] == pytest.approx(30000.0)
    assert res["totals"]["market_value"] == pytest.approx(1550 + 1600 + 220)
    assert len(res["brokers"]) == 3


# ---------- graceful empty ----------


def test_empty_registry_graceful():
    pos = aggregate_positions(adapters=[])
    assert pos == {"positions": [], "totals": {"market_value": 0.0, "unrealized_pl": 0.0, "positions": 0}}
    ords = aggregate_orders(adapters=[])
    assert ords == {"orders": [], "count": 0}
    cash = aggregate_cash(adapters=[])
    assert cash == {"brokers": [], "total": 0.0}
    brokers = list_brokers(adapters=[])
    assert brokers == []
    summary = account_summary(adapters=[])
    assert summary["brokers"] == []
    assert summary["totals"]["positions"] == 0
    assert summary["totals"]["cash"] == 0.0


# ---------- CSV demo adapter ----------


def _write_samples(tmp_path, positions=None, account=None):
    pos_path = tmp_path / "positions.csv"
    with pos_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=["symbol", "qty", "avg_price", "market_value", "unrealized_pl", "currency", "updated_at"]
        )
        writer.writeheader()
        for row in positions or []:
            writer.writerow(row)
    acct_path = tmp_path / "account.csv"
    with acct_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["account_number", "status", "currency", "equity", "cash"])
        writer.writeheader()
        for row in account or []:
            writer.writerow(row)
    return tmp_path


def test_csv_adapter_parses_sample_files(tmp_path):
    directory = _write_samples(
        tmp_path,
        positions=[
            {"symbol": "AAPL", "qty": 120, "avg_price": "168.25", "market_value": "20400.00", "unrealized_pl": "432.00", "currency": "USD", "updated_at": "2026-08-14T20:00:00Z"}
        ],
        account=[{"account_number": "CSV-DEMO-0001", "status": "ok", "currency": "USD", "equity": "152000.00", "cash": "25000.00"}],
    )
    adapter = CsvBrokerAdapter(directory=directory)
    positions = adapter.positions()
    assert len(positions) == 1
    assert set(positions[0]) == set(POSITION_KEYS)
    assert positions[0]["broker"] == "csv-demo"
    assert positions[0]["symbol"] == "AAPL"
    assert positions[0]["qty"] == 120.0
    assert positions[0]["market_value"] == 20400.0
    assert positions[0]["avg_price"] == 168.25
    acct = adapter.account()
    assert acct["status"] == "ok"
    assert acct["cash"] == 25000.0
    cash = adapter.cash()
    assert cash == {"broker": "csv-demo", "cash": 25000.0, "currency": "USD"}
    assert adapter.orders() == []


def test_csv_adapter_missing_dir_graceful(tmp_path):
    empty = tmp_path / "does-not-exist"
    adapter = CsvBrokerAdapter(directory=empty)
    assert adapter.positions() == []
    assert adapter.orders() == []
    assert adapter.cash()["cash"] == 0.0
    assert adapter.account()["status"] == "empty"


def test_csv_adapter_aggregates_with_fake_broker(tmp_path):
    directory = _write_samples(
        tmp_path,
        positions=[{"symbol": "TSLA", "qty": 10, "market_value": "2500.00", "unrealized_pl": "-50.00", "currency": "USD"}],
        account=[{"account_number": "X", "status": "ok", "currency": "USD", "equity": "50000", "cash": "10000"}],
    )
    fake = _FakeBroker("fake-a", positions=[{"symbol": "AAPL", "qty": 1, "market_value": 200, "unrealized_pl": 5}], cash=1000.0)
    res = aggregate_positions(adapters=[fake, CsvBrokerAdapter(directory=directory)])
    assert res["totals"]["positions"] == 2
    assert res["totals"]["market_value"] == pytest.approx(2700.0)
    cash = aggregate_cash(adapters=[fake, CsvBrokerAdapter(directory=directory)])
    assert cash["total"] == pytest.approx(11000.0)


# ---------- base.py helpers ----------


def test_num_rejects_bool():
    assert _num(True) is None
    assert _num(False) is None
    assert _num(1) == 1.0
    assert _num("2.5") == 2.5


def test_created_key_naive_iso_assumed_utc():
    aware = _created_key("2026-08-18T12:00:00+00:00")
    naive = _created_key("2026-08-18T12:00:00")
    zed = _created_key("2026-08-18T12:00:00Z")
    assert naive == pytest.approx(aware)
    assert zed == pytest.approx(aware)


# ---------- AlpacaBrokerAdapter with a fake client ----------


class _FakeAlpacaClient:
    configured = True

    def __init__(self, account=None, positions=None, orders=None):
        self._account = account if account is not None else {}
        self._positions = positions or []
        self._orders = orders or []

    def account(self):
        return dict(self._account)

    def positions(self):
        return [dict(p) for p in self._positions]

    def orders(self, status="all", limit=50):
        return [dict(o) for o in self._orders][:limit]


class _FakePaperBook:
    def __init__(self, entries=None):
        self._entries = entries or []

    def list(self):
        return list(self._entries)


def _patch_book(monkeypatch, entries):
    monkeypatch.setattr("app.data.paper.paper_book", lambda: _FakePaperBook(entries))


def test_alpaca_cash_reports_account_cash_only(monkeypatch):
    client = _FakeAlpacaClient(account={"cash": "15000.00", "equity": "50000"})
    _patch_book(
        monkeypatch,
        [
            {"id": "p1", "symbol": "AAPL", "qty": 10, "avg_cost": 150, "cash": 100000.0, "paper_equity": 98500.0, "last_close": 149.0, "live_price": 149.0},
            {"id": "p2", "symbol": "MSFT", "qty": 0, "avg_cost": 0, "cash": 100000.0, "paper_equity": 100000.0, "last_close": 300.0},
        ],
    )
    a = AlpacaBrokerAdapter(paper=True, client=client)
    cash = a.cash()
    assert cash["cash"] == 15000.0  # NOT 15000 + 100000 + 100000
    assert cash["paper_equity"] == pytest.approx(98500.0 + 100000.0)
    assert cash["paper_entries"] == 2
    res = aggregate_cash(adapters=[a])
    assert res["total"] == pytest.approx(15000.0)


def test_alpaca_cash_computes_paper_equity_without_stored_nav(monkeypatch):
    client = _FakeAlpacaClient(account={"cash": "1000.00"})
    _patch_book(
        monkeypatch,
        [
            # no paper_equity field: NAV derived from cash + qty*mark
            {"id": "p1", "symbol": "AAPL", "qty": 10, "avg_cost": 150, "cash": 90000.0, "last_close": 149.0, "live_price": 149.0},
        ],
    )
    a = AlpacaBrokerAdapter(paper=True, client=client)
    cash = a.cash()
    assert cash["cash"] == 1000.0
    assert cash["paper_equity"] == pytest.approx(90000.0 + 10 * 149.0)


def test_alpaca_orders_filters_flat_and_tags_source(monkeypatch):
    client = _FakeAlpacaClient(
        orders=[
            {"id": "real-1", "symbol": "AAPL", "side": "buy", "type": "market", "qty": 10, "filled_qty": 10, "filled_avg_price": "149.5", "status": "filled", "submitted_at": 1700000000}
        ]
    )
    _patch_book(
        monkeypatch,
        [
            {"id": "p1", "symbol": "MSFT", "qty": 5, "avg_cost": 310, "cash": 90000.0, "created_at": 1700000001.5, "last_close": 311.0, "live_price": 311.0},
            {"id": "p2", "symbol": "FLAT", "qty": 0, "avg_cost": 0, "created_at": 1700000002.5, "last_close": 10.0},
        ],
    )
    a = AlpacaBrokerAdapter(paper=True, client=client)
    orders = a.orders()
    ids = [o["id"] for o in orders]
    assert "real-1" in ids
    assert "paper-p1" in ids
    assert "paper-p2" not in ids  # flat entry -> no qty-0 "new" order
    paper = next(o for o in orders if o["id"] == "paper-p1")
    assert paper["source"] == "paper-book"
    assert paper["qty"] == 5.0
    assert paper["status"] == "filled"
    assert paper["created"] == 1700000001.5
    assert orders[0]["id"] == "paper-p1"  # newest first
    agg = aggregate_orders(adapters=[a])
    assert agg["count"] == 2
    assert any(o["source"] == "paper-book" for o in agg["orders"])


def test_alpaca_orders_dedupes_by_id(monkeypatch):
    client = _FakeAlpacaClient(orders=[])
    _patch_book(
        monkeypatch,
        [
            {"id": "dup", "symbol": "MSFT", "qty": 5, "avg_cost": 310, "created_at": 1700000001.5, "last_close": 311.0, "live_price": 311.0},
            {"id": "dup", "symbol": "MSFT", "qty": 5, "avg_cost": 310, "created_at": 1700000000.5, "last_close": 311.0, "live_price": 311.0},
        ],
    )
    a = AlpacaBrokerAdapter(paper=True, client=client)
    orders = a.orders()
    assert len(orders) == 1


def test_alpaca_positions_filters_zero_qty(monkeypatch):
    client = _FakeAlpacaClient(
        positions=[
            {"symbol": "AAPL", "qty": 10, "avg_entry_price": 149, "market_value": 1500, "unrealized_pl": 10}
        ]
    )
    _patch_book(
        monkeypatch,
        [
            {"id": "p1", "symbol": "MSFT", "qty": 5, "avg_cost": 310, "last_close": 311.0, "live_price": 311.0, "unrealized_pnl": 5.0},
            {"id": "p2", "symbol": "GONE", "qty": 0, "avg_cost": 0, "last_close": 10.0, "live_price": 10.0, "unrealized_pnl": 0.0},
        ],
    )
    a = AlpacaBrokerAdapter(paper=True, client=client)
    positions = a.positions()
    syms = [p["symbol"] for p in positions]
    assert "AAPL" in syms
    assert "MSFT" in syms
    assert "GONE" not in syms
    res = aggregate_positions(adapters=[a])
    assert res["totals"]["positions"] == 2
    assert res["totals"]["market_value"] == pytest.approx(1500.0 + 5 * 311.0)


# ---------- registry: demo adapter opt-in + guarded construction ----------


def _fake_alpaca_factory(monkeypatch):
    monkeypatch.setattr("app.data.alpaca.make_client", lambda paper=True: _FakeAlpacaClient())


def test_registry_demo_disabled_by_default(monkeypatch):
    monkeypatch.delenv("AX_DEMO_BROKER", raising=False)
    _fake_alpaca_factory(monkeypatch)
    adapters = _adapters_from(None, paper=False)
    assert all(a.name != "csv-demo" for a in adapters)
    cash = aggregate_cash(paper=False)
    assert all(b["name"] != "csv-demo" for b in cash["brokers"])


def test_registry_demo_enabled_via_env(monkeypatch, tmp_path):
    monkeypatch.setenv("AX_DEMO_BROKER", "1")
    _fake_alpaca_factory(monkeypatch)
    directory = _write_samples(
        tmp_path,
        positions=[],
        account=[{"account_number": "X", "status": "ok", "currency": "USD", "equity": "50000", "cash": "10000"}],
    )
    monkeypatch.setattr("app.brokers.extra.SAMPLE_DIR", directory)
    cash = aggregate_cash(paper=False)
    names = [b["name"] for b in cash["brokers"]]
    assert "csv-demo" in names
    demo = next(b for b in cash["brokers"] if b["name"] == "csv-demo")
    assert demo["cash"] == 10000.0
    assert cash["total"] == pytest.approx(10000.0)


def test_registry_demo_enabled_via_include_demo(monkeypatch):
    monkeypatch.delenv("AX_DEMO_BROKER", raising=False)
    _fake_alpaca_factory(monkeypatch)
    adapters = _adapters_from(None, paper=False, include_demo=True)
    assert any(a.name == "csv-demo" for a in adapters)
    adapters_off = _adapters_from(None, paper=False, include_demo=False)
    assert all(a.name != "csv-demo" for a in adapters_off)


def test_broken_adapter_constructor_skipped_gracefully(monkeypatch):
    def _boom(paper=False):
        raise RuntimeError("config corrupt")

    monkeypatch.setattr("app.data.alpaca.make_client", _boom)
    adapters = _adapters_from(None, paper=True)
    assert adapters == []
    assert account_summary(paper=True)["brokers"] == []
    assert aggregate_cash(paper=True) == {"brokers": [], "total": 0.0}


# ---------- list_brokers / aggregate_cash edge shapes ----------


def test_list_brokers_empty_status_not_error(tmp_path):
    empty = tmp_path / "does-not-exist"
    adapter = CsvBrokerAdapter(directory=empty)
    res = list_brokers(adapters=[adapter])
    assert res[0]["status"] == "empty"
    assert res[0]["note"]


class _StringCashBroker(_FakeBroker):
    def cash(self):
        return "1000"  # not a dict


def test_aggregate_cash_guards_bad_cash_shapes():
    good = _FakeBroker("good", cash=25000.0)
    bad = _StringCashBroker("bad")
    junk = _FakeBroker("junk", cash="nope")
    res = aggregate_cash(adapters=[good, bad, junk])
    assert res["total"] == pytest.approx(25000.0)
    by_name = {b["name"]: b for b in res["brokers"]}
    assert by_name["bad"]["cash"] == 0.0
    assert by_name["junk"]["cash"] == 0.0