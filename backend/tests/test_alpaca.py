"""Tests for the Alpaca integration (paper/live client + plan->order planner)."""

from __future__ import annotations

import pytest

from app.data.alpaca import AlpacaClient, execute_orders, plan_to_orders
from app.data import http_client

#: The pristine audit seam. The Alpaca client routes every call through
#: ``http_client.request`` (so the ledger sees it); a test that stubs it by
#: assignment restores this afterwards rather than leaving a live double behind.
_REAL_REQUEST = http_client.request


class _Resp:
    status_code = 200

    def __init__(self, payload=None, text=None):
        self._payload = payload if payload is not None else {}
        self._text = text or ""

    def json(self):
        return self._payload

    @property
    def text(self):
        return self._text or str(self._payload)


def _client(monkeypatch, handler=None):
    """A client with requests.request stubbed; record calls for assertions."""
    calls = []

    def fake_request(method, url, params=None, json=None, headers=None, timeout=None):
        calls.append({"method": method, "url": url, "json": json})
        if handler:
            return handler(method, url, params, json, headers)
        return _Resp()

    monkeypatch.setattr(http_client, "request", fake_request)
    client = AlpacaClient(api_key="K", secret="S", paper=True)
    return client, calls


def test_client_not_configured():
    c = AlpacaClient(api_key="", secret="")
    assert c.configured is False
    with pytest.raises(Exception):
        c.account()


def test_agent_and_blotter_clients_use_the_settings_keys():
    """The tools used to build a keyless client and report 'Alpaca is not configured'."""
    from app.agent.config import AgentConfig
    from app.agent.tools._base import _alpaca
    from app.blotter import _default_client_factory

    cfg = AgentConfig()
    cfg.update({"alpaca_paper_key": "PKTEST", "alpaca_paper_secret": "SKTEST"})

    agent_client = _alpaca(True)
    assert agent_client.configured is True
    assert (agent_client.api_key, agent_client.secret, agent_client.paper) == (
        "PKTEST",
        "SKTEST",
        True,
    )

    blotter_client = _default_client_factory(True)
    assert blotter_client.configured is True
    assert blotter_client.api_key == "PKTEST" and blotter_client.paper is True


def test_broker_context_sees_a_held_bracket_stop(monkeypatch):
    """A filled bracket's stop leg is `held`, not `open`; the guard must not call it naked."""
    from app.portfolio import context as ctx

    class _Client:
        configured = True

        def account(self):
            return {"equity": 100_000.0, "buying_power": 100_000.0}

        def orders(self, status="all", limit=500, nested=False):
            if status == "open":
                return [
                    {
                        "symbol": "USO",
                        "status": "new",
                        "limit_price": 185.0,
                        "stop_price": None,
                        "legs": [],
                    }
                ]
            return [
                {
                    "symbol": "USO",
                    "status": "filled",
                    "legs": [
                        {"status": "new", "limit_price": 185.0, "stop_price": None},
                        {"status": "held", "stop_price": 153.88},
                    ],
                }
            ]

    monkeypatch.setattr(ctx, "client_for_mode", lambda mode: _Client())
    out = ctx.broker_context("paper")
    assert out["configured"] is True
    assert out["stop_symbols"] == {"USO"}


def test_alpaca_orders_open_includes_held_bracket_legs(monkeypatch):
    """The chat tool must show the stop that protects a filled bracket, not just the target."""
    from app.agent.tools import broker

    class _Client:
        def orders(self, status="all", limit=50, nested=False):
            if status == "open":
                return [
                    {
                        "id": "tp",
                        "symbol": "USO",
                        "side": "sell",
                        "status": "new",
                        "limit_price": 185.0,
                        "stop_price": None,
                    }
                ]
            return [
                {
                    "id": "parent",
                    "symbol": "USO",
                    "status": "filled",
                    "legs": [
                        {"id": "tp", "status": "new", "limit_price": 185.0},
                        {"id": "stop", "status": "held", "stop_price": 153.88},
                    ],
                }
            ]

    monkeypatch.setattr(broker, "_policy_client", lambda: (_Client(), "paper"))
    out = broker.t_alpaca_orders({"status": "open"})
    by_id = {o["id"]: o for o in out["orders"]}
    assert set(by_id) == {"tp", "stop"}
    assert by_id["stop"]["stop_price"] == 153.88
    assert by_id["stop"]["symbol"] == "USO"


def test_place_order_market(monkeypatch):
    client, calls = _client(
        monkeypatch,
        lambda m, u, p, j, h: _Resp(
            {"id": "o1", "symbol": "GLD", "qty": "10", "side": "buy", "type": "market", "status": "accepted", "time_in_force": "day"}
        ),
    )
    order = client.place_order("GLD", 10, "buy")
    assert order["id"] == "o1" and order["symbol"] == "GLD" and order["status"] == "accepted"
    body = calls[0]["json"]
    assert body["symbol"] == "GLD" and body["qty"] == "10" and body["side"] == "buy"
    assert body["type"] == "market"
    assert "https://paper-api.alpaca.markets/v2/orders" in calls[0]["url"]


def test_place_order_bracket(monkeypatch):
    client, calls = _client(monkeypatch, lambda m, u, p, j, h: _Resp({"id": "b1", "order_class": "bracket", "status": "accepted"}))
    client.place_order("SPY", 5, "buy", order_type="limit", limit_price=500.0, stop_loss=495.0, take_profit=510.0)
    body = calls[0]["json"]
    assert body["order_class"] == "bracket"
    assert body["stop_loss"] == {"stop_price": "495.0"}
    assert body["take_profit"] == {"limit_price": "510.0"}
    assert body["limit_price"] == "500.0"


def test_place_order_bracket_requires_limit():
    c = AlpacaClient(api_key="K", secret="S")
    with pytest.raises(ValueError):
        # Both legs â bracket, which Alpaca only accepts with a limit entry.
        c.place_order("SPY", 5, "buy", order_type="market", stop_loss=490.0, take_profit=510.0)


def test_place_order_market_with_one_leg_is_oto(monkeypatch):
    """A market entry with only a stop is an OTO â not a bracket, and not a bare stop_price."""
    client, calls = _client(monkeypatch, lambda m, u, p, j, h: _Resp({"id": "o2", "order_class": "oto", "status": "accepted"}))
    client.place_order("SPY", 5, "buy", order_type="market", stop_loss=490.0)
    body = calls[0]["json"]
    assert body["order_class"] == "oto"
    assert body["stop_loss"] == {"stop_price": "490.0"}
    assert "stop_price" not in body  # the field Alpaca ignores on a market order


def test_place_order_invalid_inputs():
    c = AlpacaClient(api_key="K", secret="S")
    with pytest.raises(ValueError):
        c.place_order("", 5, "buy")
    with pytest.raises(ValueError):
        c.place_order("SPY", 0, "buy")
    with pytest.raises(ValueError):
        c.place_order("SPY", 5, "hold")


def test_plan_to_orders_scenarios():
    ideas = [
        # limit + bracket (entry, stop, target)
        {"symbol": "GLD", "side": "long", "entry": 400.0, "stop": 395.0, "target": 415.0, "size": "25 shares"},
        # market buy, % sizing
        {"symbol": "SPY", "side": "long", "size": "5%", "entry": 500.0},
        # dollar sizing
        {"symbol": "QQQ", "side": "buy", "size": "$10,000", "entry": 480.0},
        # short
        {"symbol": "TLT", "side": "short", "entry": 95.0},
        # skip: options
        {"symbol": "AAPL260116C00200000", "side": "buy"},
        # skip: non-US
        {"symbol": "RY.TO", "side": "buy"},
        # skip: unknown side
        {"symbol": "GLD", "side": "hold"},
        # skip: no size and no price
        {"symbol": "UNKNOWN", "side": "buy"},
    ]
    orders = plan_to_orders(ideas, equity=100_000.0)
    by_index = {o["index"]: o for o in orders}

    gld = by_index[0]
    assert gld["action"] == "buy" and gld["qty"] == 25.0
    assert gld["side"] == "buy"  # display-friendly side (regression: UI read o.side)
    assert gld["order_type"] == "limit" and gld["order_class"] == "bracket"
    assert gld["stop_loss"] == 395.0 and gld["take_profit"] == 415.0

    spy = by_index[1]
    assert spy["qty"] == pytest.approx(100_000 * 0.05 / 500.0, rel=1e-6)

    qqq = by_index[2]
    assert qqq["qty"] == pytest.approx(10_000 / 480.0, abs=1e-3)

    tlt = by_index[3]
    # §8.3: a bearish view is an inverse ETF or a long put, never a short sale.
    assert tlt["action"] == "skip" and "short selling" in tlt["reason"]

    assert by_index[4]["action"] == "skip"  # options
    assert by_index[5]["action"] == "skip"  # non-US
    assert by_index[6]["action"] == "skip"  # unknown side
    assert by_index[7]["action"] == "skip"  # no size + no price


def test_execute_orders_dry_run():
    orders = [
        {"symbol": "GLD", "action": "buy", "qty": 10.0, "order_type": "market"},
        {"symbol": "X", "action": "skip", "reason": "nope"},
    ]
    client = AlpacaClient(api_key="K", secret="S")
    results = execute_orders(orders, client, dry_run=True)
    assert results[0]["dry_run"] is True and results[0]["placed"] is False
    assert results[1]["action"] == "skip" and results[1]["placed"] is False


def test_execute_orders_places(monkeypatch):
    client, calls = _client(monkeypatch, lambda m, u, p, j, h: _Resp({"id": "x", "status": "accepted"}))
    orders = [{"symbol": "GLD", "action": "buy", "qty": 5.0, "order_type": "market"}]
    results = execute_orders(orders, client, dry_run=False)
    assert results[0]["placed"] is True and results[0]["order_id"] == "x"
    assert calls[0]["method"] == "POST"


def test_account_and_positions_parsing(monkeypatch):
    client, _ = _client(
        monkeypatch,
        lambda m, u, p, j, h: _Resp(
            {
                "equity": "100000.5",
                "cash": "50000",
                "buying_power": "150000",
                "long_market_value": "50000.25",
                "status": "ACTIVE",
            }
        ),
    )
    acc = client.account()
    assert acc["equity"] == 100000.5 and acc["cash"] == 50000.0 and acc["buying_power"] == 150000.0

    client2, _ = _client(
        monkeypatch,
        lambda m, u, p, j, h: _Resp(
            [
                {
                    "symbol": "GLD",
                    "qty": "10",
                    "avg_entry_price": "400.0",
                    "current_price": "410.0",
                    "market_value": "4100.0",
                    "unrealized_pl": "100.0",
                    "unrealized_plpc": "0.025",
                    "side": "long",
                }
            ]
        ),
    )
    pos = client2.positions()
    assert len(pos) == 1 and pos[0]["symbol"] == "GLD" and pos[0]["unrealized_pl"] == 100.0


def test_api_error_raised():
    class _Err:
        status_code = 403

        def json(self):
            return {"message": "Forbidden: bad key"}

        @property
        def text(self):
            return '{"message": "Forbidden: bad key"}'

    def fake_request(*a, **k):
        return _Err()

    http_client.request = fake_request
    c = AlpacaClient(api_key="K", secret="S")
    with pytest.raises(Exception) as excinfo:
        c.account()
    assert "Forbidden" in str(excinfo.value)
    http_client.request = _REAL_REQUEST  # leave clean


def test_plan_to_orders_close_action():
    """Portfolio-review plans can request CLOSES (action='close')."""
    orders = plan_to_orders(
        [
            {"symbol": "GLD", "action": "close"},
            {"symbol": "SPY", "side": "long", "entry": 500, "size": "5 shares"},
        ],
        equity=100_000,
    )
    by_index = {o["index"]: o for o in orders}
    assert by_index[0]["action"] == "close" and by_index[0]["symbol"] == "GLD"
    assert by_index[1]["action"] == "buy"


def test_execute_orders_close(monkeypatch):
    """execute_orders sends a close_position for action='close'."""
    calls = []

    def fake_request(method, url, params=None, json=None, headers=None, timeout=None):
        calls.append({"method": method, "url": url})
        return _Resp()

    monkeypatch.setattr(http_client, "request", fake_request)
    client = AlpacaClient(api_key="K", secret="S")
    results = execute_orders([{"symbol": "GLD", "action": "close"}], client, dry_run=False)
    assert results[0]["placed"] is True
    assert any(c["method"] == "DELETE" and "/positions/GLD" in c["url"] for c in calls)
    # dry-run close is not sent
    calls.clear()
    results = execute_orders([{"symbol": "GLD", "action": "close"}], client, dry_run=True)
    assert results[0]["placed"] is False
    assert calls == []


def test_replace_order(monkeypatch):
    """replace_order PATCHes only the provided fields and parses the response."""
    calls = []

    def fake_request(method, url, params=None, json=None, headers=None, timeout=None):
        calls.append({"method": method, "url": url, "json": json})
        return _Resp({"id": "o1", "symbol": "GLD", "limit_price": "404.0", "qty": "100", "side": "buy", "type": "limit", "status": "accepted"})

    monkeypatch.setattr(http_client, "request", fake_request)
    client = AlpacaClient(api_key="K", secret="S")
    order = client.replace_order("o1", limit_price=404.0)
    assert calls[0]["method"] == "PATCH" and "/v2/orders/o1" in calls[0]["url"]
    assert calls[0]["json"] == {"limit_price": "404.0"}  # qty/stop untouched
    assert order["limit_price"] == 404.0 and order["status"] == "accepted"

    with pytest.raises(ValueError):
        client.replace_order("o1")  # nothing to update


def test_quote_uses_data_base(monkeypatch):
    calls = []

    def fake_request(method, url, params=None, json=None, headers=None, timeout=None):
        calls.append(url)
        if "quotes/latest" in url:
            return _Resp({"symbol": "GLD", "quote": {"bp": 402.0, "ap": 402.3, "bs": 12, "as": 40, "t": 123}})
        return _Resp({"symbol": "GLD", "trade": {"p": 402.1, "t": 123}})

    monkeypatch.setattr(http_client, "request", fake_request)
    client = AlpacaClient(api_key="K", secret="S")
    q = client.quote("GLD")
    assert q["bid"] == 402.0 and q["ask"] == 402.3 and q["last"] == 402.1
    assert any("data.alpaca.markets" in u for u in calls)
    assert any("/v2/stocks/GLD/quotes/latest" in u for u in calls)


# ---------------------------------------------------------------------------
# Swing-desk P0-1 regressions (order construction)
# ---------------------------------------------------------------------------


def test_bracket_orders_are_gtc_by_default(monkeypatch):
    """A day bracket loses its legs at the close: the default must be gtc (2.1)."""
    client, calls = _client(monkeypatch, lambda *a: _Resp({"id": "b", "status": "accepted"}))
    client.place_order("SPY", 5, "buy", order_type="limit", limit_price=500.0, stop_loss=495.0, take_profit=510.0)
    assert calls[0]["json"]["time_in_force"] == "gtc"


def test_fractional_qty_with_legs_is_refused():
    c = AlpacaClient(api_key="K", secret="S")
    with pytest.raises(ValueError):
        c.place_order("SPY", 2.5, "buy", order_type="limit", limit_price=500.0, stop_loss=495.0)
    with pytest.raises(ValueError):
        c.place_order("SPY", 5, "buy", order_type="market", extended_hours=True)


def test_market_entry_with_stop_becomes_oto_not_dropped():
    orders = plan_to_orders(
        [{"symbol": "GLD", "side": "long", "stop": 390.0, "size": "10 shares"}],
        equity=100_000,
    )
    o = orders[0]
    assert o["order_class"] == "oto" and o["stop_loss"] == 390.0
    assert "stop_price" not in o


def test_trim_is_a_sell_of_the_held_fraction_never_a_buy():
    orders = plan_to_orders(
        [{"symbol": "NVDA", "side": "long", "action": "sell", "size": "50%"}],
        equity=100_000,
        held_qty={"NVDA": 100},
    )
    o = orders[0]
    assert o["action"] == "sell" and o["intent"] == "trim" and o["side"] == "sell"
    assert o["qty"] == 50.0  # 50% of 100 shares, NOT 50% of equity


def test_trim_without_held_qty_is_skipped():
    orders = plan_to_orders([{"symbol": "NVDA", "action": "trim", "size": "50%"}], equity=100_000)
    assert orders[0]["action"] == "skip" and "position size" in orders[0]["reason"]


def test_bare_number_size_is_refused():
    orders = plan_to_orders([{"symbol": "GLD", "side": "long", "entry": 100.0, "size": "5000"}], equity=100_000)
    assert orders[0]["action"] == "skip" and "interpret size" in orders[0]["reason"]


def test_risk_budget_caps_the_allocation():
    orders = plan_to_orders(
        [{"symbol": "GLD", "side": "long", "entry": 100.0, "stop": 90.0, "size": "5%", "risk_pct": 1.0}],
        equity=100_000,
    )
    o = orders[0]
    # risk ? 1,000 / 10 = 100 shares; allocation 5% ? 50 shares; the smaller wins.
    assert o["qty"] == 50.0 and o["order_class"] == "oto"


def test_risk_desk_skip_is_not_ordered():
    orders = plan_to_orders(
        [{"symbol": "GLD", "side": "long", "entry": 100.0, "stop": 95.0, "size": "10 shares", "sizing": "skip"}],
        equity=100_000,
    )
    assert orders[0]["action"] == "skip" and "risk desk" in orders[0]["reason"]


def test_half_sizing_halves_the_quantity():
    orders = plan_to_orders(
        [{"symbol": "GLD", "side": "long", "entry": 100.0, "stop": 95.0, "size": "10 shares", "sizing": "half"}],
        equity=100_000,
    )
    assert orders[0]["qty"] == 5.0


def test_client_order_id_is_deterministic():
    idea = [{"symbol": "GLD", "side": "long", "entry": 100.0, "stop": 95.0, "size": "5 shares"}]
    a = plan_to_orders(idea, id_seed="plan-1")
    b = plan_to_orders(idea, id_seed="plan-1")
    assert a[0]["client_order_id"] == b[0]["client_order_id"]
    assert a[0]["client_order_id"].startswith("axm-")


def test_execute_orders_passes_tif_and_client_order_id(monkeypatch):
    client, calls = _client(monkeypatch, lambda *a: _Resp({"id": "x", "status": "accepted"}))
    results = execute_orders(
        [{"symbol": "GLD", "action": "buy", "qty": 5.0, "order_type": "market", "time_in_force": "gtc", "client_order_id": "axm-1"}],
        client,
    )
    body = calls[0]["json"]
    assert body["time_in_force"] == "gtc" and body["client_order_id"] == "axm-1"
    assert results[0]["placed"] is True


def test_execute_orders_reports_already_submitted(monkeypatch):
    from app.data.alpaca import AlpacaError

    client = AlpacaClient(api_key="K", secret="S")

    def boom(**kw):
        raise AlpacaError("Alpaca 422: client_order_id must be unique")

    monkeypatch.setattr(client, "place_order", boom)
    r = execute_orders([{"symbol": "GLD", "action": "buy", "qty": 5.0, "client_order_id": "axm-1"}], client)
    assert r[0]["already_submitted"] is True and r[0]["placed"] is False
    assert "error" not in r[0]


def test_execute_orders_risk_gate_blocks(monkeypatch):
    import app.risk as risk_mod

    client = AlpacaClient(api_key="K", secret="S")
    sent = []
    monkeypatch.setattr(
        risk_mod,
        "precheck_for",
        lambda c, o, risk_pct=1.0: {
            "pass": False,
            "checks": [{"severity": "block", "status": "fail", "message": "too concentrated"}],
            "suggested_qty": None,
        },
    )
    monkeypatch.setattr(client, "place_order", lambda **kw: sent.append(kw) or {})
    r = execute_orders([{"symbol": "GLD", "action": "buy", "qty": 5.0}], client, enforce_risk=True)
    assert r[0]["blocked"] is True and "too concentrated" in r[0]["error"]
    assert sent == []


def test_execute_orders_gate_failure_fails_closed(monkeypatch):
    import app.risk as risk_mod

    client = AlpacaClient(api_key="K", secret="S")
    sent = []

    def boom(*a, **k):
        raise RuntimeError("gate down")

    monkeypatch.setattr(risk_mod, "precheck_for", boom)
    monkeypatch.setattr(client, "place_order", lambda **kw: sent.append(kw) or {})
    r = execute_orders([{"symbol": "GLD", "action": "buy", "qty": 5.0}], client, enforce_risk=True)
    assert r[0]["blocked"] is True and sent == []


def test_execute_orders_refuses_a_short_sale(monkeypatch):
    client = AlpacaClient(api_key="K", secret="S")
    sent = []
    monkeypatch.setattr(client, "place_order", lambda **kw: sent.append(kw) or {})
    r = execute_orders([{"symbol": "TLT", "action": "sell", "qty": 5.0}], client)
    assert r[0]["placed"] is False and "short selling" in r[0]["error"]
    assert sent == []


def test_precheck_for_reads_the_universe_sector():
    """Concentration must know the sector of symbols outside the legacy 30-name map."""
    from app.risk import _sector_of, precheck_for

    assert _sector_of("XLE") == "Energy"

    class Fake:
        configured = True

        def account(self):
            return {"equity": 100_000.0, "last_equity": 100_000.0, "pattern_day_trader": False}

        def positions(self):
            return [{"symbol": "XOM", "market_value": "30000", "qty": "300", "current_price": "100"}]

        def orders(self, status="all", limit=100):
            return []

        def portfolio_history(self, period="1M", timeframe="1D"):
            return {"points": [{"equity": 100_000.0}]}

        def quote(self, symbol):
            return {"last": 100.0}

    gate = precheck_for(Fake(), {"symbol": "XLE", "action": "buy", "qty": 100, "limit_price": 100.0})
    assert isinstance(gate["pass"], bool)
    conc = [c for c in gate["checks"] if c["rule"] == "concentration"]
    assert conc and "Energy" in conc[0]["message"]


def test_snapshot_json_is_always_valid_json():
    import json as _json

    from app.modules.agent.router import _snapshot_json

    big = {f"k{i}": "x" * 5000 for i in range(10)}
    big["news"] = [{"title": "x" * 2000}] * 20
    text = _snapshot_json(big, limit=4000)
    parsed = _json.loads(text)
    assert isinstance(parsed, dict)


def test_brief_symbols_prefers_the_watchlist_then_the_core_tier():
    from app.modules.agent.router import _brief_symbols

    assert _brief_symbols(["gld", "spy"]) == ["GLD", "SPY"]
    core = _brief_symbols(None)
    assert core and all(s for s in core)
    assert len(core) <= 20
