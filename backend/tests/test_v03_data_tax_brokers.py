"""Tests for Axiom v0.3 — Commercial Data, Schema v33, Splits, US/CA Tax, Secrets Vault & Brokers."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.brokers.ibkr import IBKRBrokerAdapter
from app.brokers.questrade import QuestradeBrokerAdapter
from app.core import db, secrets_vault
from app.data import edgar
from app.data.documents import DocumentStore
from app.data.providers import PolygonProvider, TiingoProvider, resolve_provider
from app.portfolio.ledger import LedgerStore
from app.portfolio.tax import compute_ca_acb_superficial_losses, compute_us_fifo_wash_sales


class _Resp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.content = b"{}"

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


def test_commercial_data_providers_and_fail_closed(monkeypatch):
    with pytest.raises(RuntimeError, match="commercially licensed"):
        resolve_provider(commercial_only=True, providers=[PolygonProvider(api_key=""), TiingoProvider(api_key="")])

    def _mock_get(url, **kw):
        if "/v2/aggs/" in url:
            return _Resp({"results": [{"t": 1735689600000, "o": 100, "h": 105, "l": 99, "c": 104, "v": 1_000_000}]})
        if "/v3/reference/splits" in url:
            return _Resp({"results": [{"execution_date": "2024-06-10", "split_from": 1, "split_to": 10}]})
        if "/v3/reference/dividends" in url:
            return _Resp({"results": [{"ex_dividend_date": "2024-09-12", "cash_amount": 0.25}]})
        if "tiingo.com" in url:
            return _Resp([{"date": "2024-08-01T00:00:00Z", "adjOpen": 50, "adjHigh": 52, "adjLow": 49, "adjClose": 51, "adjVolume": 2000, "splitFactor": 2.0, "divCash": 0.5}])
        raise AssertionError(url)

    monkeypatch.setattr("app.data.http_client.get", _mock_get)

    poly = PolygonProvider(api_key="pk-test")
    chosen = resolve_provider(commercial_only=True, providers=[poly, TiingoProvider(api_key="")])
    assert chosen is poly
    bars = poly.fetch_daily_bars("NVDA", "2025-01-01", "2025-01-10")
    assert len(bars) == 1 and bars[0]["close"] == 104.0
    acts = poly.fetch_corporate_actions("NVDA")
    assert {(a["action_type"], a["ex_date"]) for a in acts} == {("split", "2024-06-10"), ("dividend", "2024-09-12")}

    tiingo = TiingoProvider(api_key="tk-test")
    t_bars = tiingo.fetch_daily_bars("AAPL", "2024-08-01", "2024-08-05")
    assert t_bars[0]["close"] == 51.0
    t_acts = tiingo.fetch_corporate_actions("AAPL")
    assert len(t_acts) == 2


def test_schema_v33_edgar_cache_and_intraday_documents(tmp_path: Path, monkeypatch):
    assert db.CURRENT_SCHEMA_VERSION >= 33
    with db.connect_ready() as conn:
        tables = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {"corporate_actions", "edgar_cache"}.issubset(tables)

    # Intraday document cutoff prevents post-close headlines leaking into pre-market runs
    docs = DocumentStore(db_path=tmp_path / "docs.db")
    docs.save(
        [
            {"title": "premarket", "link": "u1", "date": "2026-11-29T08:00:00Z", "provider": "finnhub"},
            {"title": "postclose", "link": "u2", "date": "2026-11-29T16:15:00Z", "provider": "finnhub"},
        ]
    )
    morning_rows = docs.search(as_of="2026-11-29T09:30:00Z", limit=10)
    assert [r["title"] for r in morning_rows] == ["premarket"]

    # EDGAR cache prevents duplicate HTTP fetches for 24h
    calls = {"n": 0}
    monkeypatch.setattr(edgar, "_cik_map", lambda: {"AAPL": 320193})

    def _fake_edgar_get(url, **kw):
        calls["n"] += 1
        return _Resp({"facts": {"us-gaap": {}}})

    monkeypatch.setattr("app.data.http_client.get", _fake_edgar_get)
    r1 = edgar._facts("AAPL", None)
    r2 = edgar._facts("AAPL", None)
    assert r1["ok"] and r2["ok"] and r2.get("from_cache") is True
    assert calls["n"] == 1


def test_ledger_apply_split(tmp_path: Path):
    store = LedgerStore(db_path=str(tmp_path / "axiom.db"))
    row = store.open(
        symbol="NVDA",
        qty=0.0,
        avg_entry=None,
        bucket="satellite",
        entry_plan=400.0,
        stop_plan=360.0,
        target_plan=520.0,
        status="pending",
    )
    store.add_fill(row["id"], 10.0, 400.0)
    adjusted = store.apply_split("NVDA", 4.0, ex_date="2024-06-10")
    assert adjusted == [row["id"]]
    after = store.get(row["id"])
    assert after is not None
    assert after["qty"] == pytest.approx(40.0)
    assert after["avg_entry"] == pytest.approx(100.0)
    assert after["stop_plan"] == pytest.approx(90.0)
    assert after["initial_stop"] == pytest.approx(90.0)
    assert after["target_plan"] == pytest.approx(130.0)
    lots = store.lots(row["id"])
    assert lots[0]["qty"] == pytest.approx(40.0)
    assert lots[0]["price"] == pytest.approx(100.0)


def test_us_wash_sales_and_ca_acb_superficial_losses():
    trades = [
        {"symbol": "AMD", "side": "buy", "qty": 100, "price": 150.0, "date": "2026-01-10", "currency": "USD"},
        {"symbol": "AMD", "side": "sell", "qty": 100, "price": 120.0, "date": "2026-02-01", "currency": "USD"},
        # Repurchased within 30 days -> wash sale / superficial loss!
        {"symbol": "AMD", "side": "buy", "qty": 100, "price": 122.0, "date": "2026-02-10", "currency": "USD"},
    ]
    us = compute_us_fifo_wash_sales(trades, year=2026)
    assert us["realized_gain_loss"] == pytest.approx(-3000.0)
    assert us["disallowed_loss"] == pytest.approx(3000.0)
    assert us["net_taxable_gain_loss"] == pytest.approx(0.0)
    assert us["dispositions"][0]["wash_sale"] is True

    ca = compute_ca_acb_superficial_losses(trades, default_fx_cad_per_usd=1.40, year=2026)
    assert ca["total_capital_gain_cad"] == pytest.approx(-4200.0)
    assert ca["superficial_loss_denied_cad"] == pytest.approx(4200.0)
    assert ca["net_capital_gain_cad"] == pytest.approx(0.0)
    assert ca["dispositions"][0]["superficial_loss"] is True


def test_secrets_vault_roundtrip_tamper_and_scrub():
    key = "super-secret-master-key-v03"
    sealed = secrets_vault.seal("PKTEST123456", master_key=key)
    assert secrets_vault.is_sealed(sealed)
    assert "PKTEST" not in sealed
    assert secrets_vault.unseal(sealed, master_key=key) == "PKTEST123456"

    with pytest.raises(ValueError):
        secrets_vault.unseal(sealed, master_key="wrong-key")
    tampered = sealed[:-4] + ("AAAA" if not sealed.endswith("AAAA") else "BBBB")
    with pytest.raises(ValueError):
        secrets_vault.unseal(tampered, master_key=key)

    scrubbed = secrets_vault.scrub_secrets_from_dict(
        {"model": "gpt-5", "alpaca_secret": "sk-secret", "nested": {"telegram_bot_token": "123:abc"}}
    )
    assert scrubbed["model"] == "gpt-5"
    assert scrubbed["alpaca_secret"] == "[REDACTED]"
    assert scrubbed["nested"]["telegram_bot_token"] == "[REDACTED]"


def test_ibkr_and_questrade_adapters(monkeypatch):
    def _mock_get(url, **kw):
        if "/summary" in url:
            return _Resp({"netliquidation": {"amount": 250000}, "totalcashvalue": {"amount": 50000}, "buyingpower": {"amount": 100000}, "baseCurrency": "USD"})
        if "/positions/0" in url:
            return _Resp([{"ticker": "SHOP", "position": 20, "avgCost": 100, "mktValue": 2400, "unrealizedPnl": 400, "currency": "CAD"}])
        if "/v1/accounts/" in url and "/balances" in url:
            return _Resp({"combinedBalances": [{"currency": "CAD", "totalEquity": 150000, "cash": 12000, "buyingPower": 12000}]})
        if "/v1/accounts/" in url and "/positions" in url:
            return _Resp({"positions": [{"symbol": "VGRO.TO", "openQuantity": 1000, "averageEntryPrice": 32.0, "currentMarketValue": 38000, "openPnl": 6000}]})
        if "/v1/accounts" in url:
            return _Resp({"accounts": [{"number": "QT-12345"}]})
        raise AssertionError(url)

    def _mock_post(url, **kw):
        if "oauth2/token" in url:
            return _Resp({"access_token": "qt-acc", "api_server": "https://api01.iq.questrade.com", "expires_in": 1800})
        if "/iserver/account/" in url:
            return _Resp([{"order_id": "ib-99", "order_status": "Submitted"}])
        raise AssertionError(url)

    monkeypatch.setattr("app.data.http_client.get", _mock_get)
    monkeypatch.setattr("app.data.http_client.post", _mock_post)

    ibkr = IBKRBrokerAdapter(base_url="https://127.0.0.1:5000", account_id="U123456")
    assert ibkr.configured is True
    assert ibkr.account()["equity"] == 250000.0
    assert ibkr.positions()[0]["symbol"] == "SHOP"
    assert ibkr.submit({"symbol": "AAPL", "qty": 5, "side": "buy"})["id"] == "ib-99"

    qt = QuestradeBrokerAdapter(refresh_token="qt-refresh-1")
    assert qt.configured is True
    qt_acct = qt.account()
    assert qt_acct["equity"] == 150000.0
    assert qt_acct["tradable"] is False
    qt_pos = qt.positions()
    assert qt_pos[0]["symbol"] == "VGRO.TO" and qt_pos[0]["currency"] == "CAD"
    with pytest.raises(NotImplementedError):
        qt.submit({"symbol": "VGRO.TO", "qty": 10})
