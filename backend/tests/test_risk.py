"""Tests for the pre-trade risk gate (feature #4).

Pure rule tests drive ``app.risk.run_precheck`` with fake account/positions/
orders/history dicts; the endpoint test uses FastAPI's TestClient with a fake
Alpaca client injected via ``app.main._alpaca_client``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import risk as risk_module

ACCOUNT = {"equity": 100_000.0, "last_equity": 100_000.0, "pattern_day_trader": False}


def _base_payload(**over):
    payload = {
        "symbol": "SPY",
        "side": "long",
        "qty": 100,
        "entry": 401.5,
        "stop": 386.0,
        "target": 425.0,
        "risk_pct": 2.0,
    }
    payload.update(over)
    return payload


def _run(payload=None, **over):
    """Call run_precheck with a realistic default data context."""
    payload = payload or _base_payload()
    ctx = dict(
        configured=True,
        account=dict(ACCOUNT),
        positions=[],
        orders=[],
        history_3m=None,
        history_1d=None,
    )
    ctx.update(over)
    return risk_module.run_precheck(
        symbol=payload["symbol"],
        side=payload["side"],
        qty=payload["qty"],
        entry=payload["entry"],
        stop=payload["stop"],
        target=payload["target"],
        risk_pct=payload["risk_pct"],
        **ctx,
    )


def _check_for(result, rule):
    return next(c for c in result["checks"] if c["rule"] == rule)


# --- rule 1: position size -------------------------------------------------

def test_ok_trade_passes():
    result = _run(_base_payload(qty=50))
    assert result["pass"] is True
    assert not any(c["severity"] == "block" and c["status"] == "fail" for c in result["checks"])
    pos = _check_for(result, "position_size")
    assert pos["status"] == "pass"  # 50 * 15.5 = $775 < 2% of $100k


def test_oversize_blocks():
    result = _run(_base_payload(qty=200))
    pos = _check_for(result, "position_size")
    assert pos["severity"] == "block" and pos["status"] == "fail"  # 200 * 15.5 = $3100 > $2000
    assert result["pass"] is False


def test_oversize_double_block_message():
    result = _run(_base_payload(qty=300))
    pos = _check_for(result, "position_size")
    assert pos["severity"] == "block" and pos["status"] == "fail"  # $4650 > 2 * $2000
    assert "4%" in pos["message"]


def test_suggested_qty_math():
    result = _run(_base_payload(qty=100))
    # 2% of 100k = $2000 risk budget; risk per share = |401.5 - 386| = 15.5
    expected = 2000.0 / 15.5
    assert result["suggested_qty"] == pytest.approx(expected, rel=1e-4)


def test_a_suggested_qty_can_be_used_without_failing_the_same_check():
    """The ticket sets qty to `suggested_qty`; rounding up made that immediately fail."""
    first = _run(_base_payload(qty=None))
    suggested = first["suggested_qty"]
    assert suggested is not None
    assert suggested * 15.5 <= 2000.0 + 1e-9
    again = _run(_base_payload(qty=suggested))
    assert _check_for(again, "position_size")["status"] == "pass"
    # Another rule (e.g. single-name exposure) may still object; the sizing rule itself
    # must never reject the quantity it just suggested.


def test_equity_override_sizes_the_ticket_without_faking_a_daily_loss():
    """The ticket's Account value is the sizing basis; P&L stays on the broker account."""
    result = _run(
        _base_payload(qty=16.129, risk_pct=1.0),
        equity_override=25_000.0,
    )
    # $250 budget / $15.50 risk per share
    assert result["suggested_qty"] == pytest.approx(16.129, rel=1e-4)
    assert _check_for(result, "position_size")["status"] == "pass"
    # Broker equity is still 100k and last_equity is 100k: not a 75% down day.
    assert _check_for(result, "daily_loss")["status"] == "pass"
    assert "25,000" in _check_for(result, "account_risk")["message"]


# --- options: the premium is the max loss (x100) ---------------------------

def test_option_risk_counts_the_contract_multiplier():
    result = _run(
        _base_payload(entry=5.2, stop=2.0, target=8.0, qty=2, risk_pct=1.0),
        multiplier=100.0,
    )
    # 2 contracts x $5.20 x 100 = $1,040 > 1% of $100k ($1,000)
    pos = _check_for(result, "position_size")
    assert pos["severity"] == "block" and pos["status"] == "fail"
    assert "contracts" in pos["message"]
    assert result["suggested_qty"] == 1


def test_option_suggested_contracts_are_whole():
    result = _run(
        _base_payload(entry=5.2, stop=2.0, target=8.0, qty=None, risk_pct=2.0),
        multiplier=100.0,
    )
    # $2,000 / $520 = 3.84 -> 3 contracts, never a fraction
    assert result["suggested_qty"] == 3
    assert _check_for(result, "position_size")["status"] == "pass"


def test_option_exposure_uses_notional_not_premium():
    result = _run(
        _base_payload(entry=5.2, stop=2.0, target=8.0, qty=100, risk_pct=50.0),
        multiplier=100.0,
    )
    # 100 x 5.20 x 100 = $52,000 = 52% of equity
    c = _check_for(result, "max_position_value")
    assert c["severity"] == "block" and c["status"] == "fail"


def test_option_budget_below_one_contract_says_so():
    result = _run(
        _base_payload(entry=5.2, stop=2.0, target=8.0, qty=1, risk_pct=1.0),
        account={"equity": 25_000.0, "last_equity": 25_000.0},
        multiplier=100.0,
    )
    pos = _check_for(result, "position_size")
    assert pos["severity"] == "block" and pos["status"] == "fail"
    assert "one contract costs $520.00" in pos["message"]
    assert result["suggested_qty"] == 0.0


def test_precheck_for_reads_the_contract_multiplier_from_the_idea():
    order = {
        "symbol": "SPY",
        "qty": 2,
        "idea": {
            "instrument": "option_long_call",
            "entry": 5.2,
            "stop": 2.0,
            "target": 8.0,
            "risk_pct": 1.0,
        },
    }
    result = risk_module.precheck_for(_FakeClient(), order)
    assert _check_for(result, "position_size")["status"] == "fail"
    assert result["suggested_qty"] == 1


def test_suggested_qty_when_no_qty():
    result = _run(_base_payload(qty=None))
    pos = _check_for(result, "position_size")
    assert pos["status"] == "pass"
    assert result["suggested_qty"] is not None
    assert result["pass"] is True


def test_no_stop_cannot_size():
    result = _run(_base_payload(stop=None))
    pos = _check_for(result, "position_size")
    assert pos["status"] == "pass" and pos["severity"] == "warn"
    assert result["suggested_qty"] is None


# --- rule 2: account availability -----------------------------------------

def test_missing_alpaca_does_not_fail():
    result = _run(_base_payload(qty=50), configured=False, account=None, positions=None, orders=None, history_3m=None, history_1d=None)
    assert result["pass"] is True
    acc = _check_for(result, "account_risk")
    assert acc["status"] == "pass"
    assert "not configured" in acc["message"]
    assert result["suggested_qty"] is None  # no equity to size against


def test_configured_account_reported():
    result = _run(_base_payload(qty=50))
    acc = _check_for(result, "account_risk")
    assert acc["status"] == "pass" and "$100,000" in acc["message"]


# --- rule 3: max position value -------------------------------------------

def test_position_value_warn_then_block():
    warn = _run(_base_payload(qty=70))  # 70 * 401.5 = $28,105 = 28.1% > 25%
    c = _check_for(warn, "max_position_value")
    assert c["severity"] == "warn" and c["status"] == "fail"
    assert warn["pass"] is True  # warn does not block

    block = _run(_base_payload(qty=200))  # 200 * 401.5 = $80,300 = 80.3% > 50%
    c = _check_for(block, "max_position_value")
    assert c["severity"] == "block" and c["status"] == "fail"
    assert block["pass"] is False


# --- rule 4: concentration -------------------------------------------------

def test_concentration_warn():
    positions = [{"symbol": "SPY", "market_value": 30_000.0}]
    result = _run(_base_payload(qty=50), positions=positions)
    # 30k existing + 20k new = 50k = 50% of equity -> block (>35%)
    c = _check_for(result, "concentration")
    assert c["status"] == "fail"
    assert result["pass"] is False


def test_concentration_clear_when_no_positions():
    result = _run(_base_payload(qty=50), positions=[])
    c = _check_for(result, "concentration")
    assert c["status"] == "pass"


# --- rule 5: daily loss ----------------------------------------------------

def test_daily_loss_warn():
    result = _run(_base_payload(qty=50), account={"equity": 94_000.0, "last_equity": 100_000.0})
    c = _check_for(result, "daily_loss")
    assert c["severity"] == "warn" and c["status"] == "fail"  # down 6% > 5%
    assert result["pass"] is True


def test_daily_loss_block():
    result = _run(_base_payload(qty=50), account={"equity": 90_000.0, "last_equity": 100_000.0})
    c = _check_for(result, "daily_loss")
    assert c["severity"] == "block" and c["status"] == "fail"  # down 10% > 8%
    assert result["pass"] is False


def test_daily_loss_uses_history():
    history = {"points": [{"equity": 100_000.0}, {"equity": 100_000.0}, {"equity": 91_000.0}]}
    result = _run(_base_payload(qty=50), account={"equity": 91_000.0, "last_equity": 100_000.0}, history_1d=history)
    c = _check_for(result, "daily_loss")
    assert c["severity"] == "block" and c["status"] == "fail"  # down 9% from points[-2]
    assert result["pass"] is False


# --- rule 6: drawdown ------------------------------------------------------

def test_drawdown_warn_and_block():
    peak = [{"equity": 120_000.0}, {"equity": 120_000.0}, {"equity": 115_000.0}]
    warn = _run(_base_payload(qty=50), account={"equity": 107_000.0}, history_3m={"points": peak})
    c = _check_for(warn, "drawdown")
    assert c["severity"] == "warn" and c["status"] == "fail"  # (120k-107k)/120k = 10.8% > 10%
    assert warn["pass"] is True

    block = _run(_base_payload(qty=50), account={"equity": 100_000.0}, history_3m={"points": peak})
    c = _check_for(block, "drawdown")
    assert c["severity"] == "block" and c["status"] == "fail"  # 16.7% > 15%
    assert block["pass"] is False


def test_drawdown_skipped_without_history():
    result = _run(_base_payload(qty=50), history_3m=None)
    c = _check_for(result, "drawdown")
    assert c["status"] == "pass"


# --- rule 7: PDT -----------------------------------------------------------

def _dt_iso(days_ago=0):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


def _filled_roundtrip(symbols):
    orders = []
    for sym in symbols:
        orders.append({"symbol": sym, "side": "buy", "status": "filled", "filled_at": _dt_iso()})
        orders.append({"symbol": sym, "side": "sell", "status": "filled", "filled_at": _dt_iso()})
    return orders


def test_pdt_warn_when_over_limit():
    orders = _filled_roundtrip(["AAA", "BBB", "CCC", "DDD"])  # 4 day trades
    account = {"equity": 50_000.0, "pattern_day_trader": True}
    result = _run(_base_payload(qty=50), account=account, orders=orders)
    c = _check_for(result, "pdt")
    assert c["severity"] == "warn" and c["status"] == "fail"  # 4 + 1 > 3, warn only
    assert result["pass"] is True


def test_pdt_clear_when_not_pdt():
    result = _run(_base_payload(qty=50), account=dict(ACCOUNT), orders=_filled_roundtrip(["AAA"]))
    c = _check_for(result, "pdt")
    assert c["status"] == "pass"


def test_count_day_trades():
    assert risk_module.count_day_trades(None) == 0
    assert risk_module.count_day_trades([]) == 0
    assert risk_module.count_day_trades(_filled_roundtrip(["AAA", "BBB"])) == 2
    # a single-sided order is not a day trade
    single = [{"symbol": "AAA", "side": "buy", "status": "filled", "filled_at": _dt_iso()}]
    assert risk_module.count_day_trades(single) == 0


# --- endpoint (handler called directly; TestClient needs httpx, not installed)

class _FakeClient:
    """Stand-in AlpacaClient returning canned, JSON-safe data."""

    configured = True

    def account(self):
        return {"equity": 100_000.0, "last_equity": 100_000.0, "pattern_day_trader": False}

    def positions(self):
        return []

    def orders(self, status="all", limit=50, symbol=""):
        return []

    def portfolio_history(self, period="1M", timeframe="1D"):
        return {"points": [{"t": 1, "equity": 100_000.0}, {"t": 2, "equity": 100_000.0}]}


class _UnconfiguredClient(_FakeClient):
    configured = False


@pytest.fixture
def app_main(monkeypatch):
    import app.main as main

    return main


def test_endpoint_precheck_ok(app_main, monkeypatch):
    monkeypatch.setattr("app.main._alpaca_client", lambda paper=None: _FakeClient())
    body = app_main.api_risk_precheck(_base_payload(qty=50))
    assert body["pass"] is True
    assert {c["rule"] for c in body["checks"]} >= {"position_size", "account_risk", "max_position_value", "concentration", "daily_loss", "drawdown", "pdt"}
    assert body["suggested_qty"] == pytest.approx(2000.0 / 15.5, rel=1e-4)


def test_endpoint_uses_the_ticket_account_value_and_risk_usd(app_main, monkeypatch):
    monkeypatch.setattr("app.main._alpaca_client", lambda paper=None: _FakeClient())
    payload = _base_payload(
        qty=None,
        risk_pct=None,
        risk_usd=250.0,
        account_value=25_000.0,
    )
    suggested = app_main.api_risk_precheck(payload)
    # $250 / $15.50 per share, floored so using it always fits
    assert suggested["suggested_qty"] == pytest.approx(16.129, rel=1e-4)
    assert suggested["pass"] is True
    account = next(c for c in suggested["checks"] if c["rule"] == "account_risk")
    assert "25,000" in account["message"]

    too_big = app_main.api_risk_precheck(_base_payload(qty=99.14, risk_pct=None, risk_usd=250.0, account_value=25_000.0))
    pos = next(c for c in too_big["checks"] if c["rule"] == "position_size")
    assert pos["status"] == "fail" and "exceeds" in pos["message"]
    # The broker was 100k flat, so the ticket's 25k must not read as a 75% daily loss.
    daily = next(c for c in too_big["checks"] if c["rule"] == "daily_loss")
    assert daily["status"] == "pass"


def test_endpoint_option_multiplier_prices_the_premium(app_main, monkeypatch):
    monkeypatch.setattr("app.main._alpaca_client", lambda paper=None: _FakeClient())
    body = app_main.api_risk_precheck(
        _base_payload(
            symbol="SPY",
            qty=2,
            entry=5.2,
            stop=2.0,
            target=8.0,
            risk_pct=1.0,
            instrument="option_long_call",
        )
    )
    pos = next(c for c in body["checks"] if c["rule"] == "position_size")
    assert pos["status"] == "fail"
    assert body["suggested_qty"] == 1


def test_endpoint_unconfigured_still_200(app_main, monkeypatch):
    monkeypatch.setattr("app.main._alpaca_client", lambda paper=None: _UnconfiguredClient())
    body = app_main.api_risk_precheck(_base_payload(qty=50))
    assert body["pass"] is True
    assert any("not configured" in c["message"] for c in body["checks"])


def test_endpoint_never_500s_on_alpaca_error(app_main, monkeypatch):
    class _BrokenClient(_FakeClient):
        def account(self):
            raise RuntimeError("broker down")

    monkeypatch.setattr("app.main._alpaca_client", lambda paper=None: _BrokenClient())
    body = app_main.api_risk_precheck(_base_payload(qty=50))
    assert body["pass"] is True
