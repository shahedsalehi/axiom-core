"""Ops health, module packaging and the broker write surface (plan P4-4/P5-4/P5-5)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.brokers.base import BrokerAdapter


@pytest.fixture
def client():
    import app.main  # noqa: F401 — the app (and its module registry) must be built

    return TestClient(app.main.app)


class _ReadOnly(BrokerAdapter):
    name = "csv-demo"

    def account(self):
        return {}

    def positions(self):
        return []

    def orders(self, limit=50):
        return []

    def cash(self):
        return {"cash": 0.0}


def test_a_read_only_adapter_refuses_writes_loudly():
    """An order that was never sent must not look accepted (P5-5)."""
    adapter = _ReadOnly()
    with pytest.raises(NotImplementedError):
        adapter.submit({"symbol": "SPY", "qty": 1})
    with pytest.raises(NotImplementedError):
        adapter.cancel("o1")
    with pytest.raises(NotImplementedError):
        adapter.replace("o1", limit_price=1.0)
    assert adapter.activities() == []


def test_the_alpaca_adapter_delegates_writes_to_the_client():
    from app.brokers.alpaca import AlpacaBrokerAdapter

    calls = []

    class FakeClient:
        paper = True

        def place_order(self, **kw):
            calls.append(("submit", kw))
            return {"id": "o1", "status": "accepted"}

        def cancel_order(self, oid):
            calls.append(("cancel", oid))
            return {"ok": True}

        def replace_order(self, oid, **kw):
            calls.append(("replace", oid, kw))
            return {"id": oid}

        def activities(self, activity_types="FILL", limit=100):
            return [{"symbol": "SPY", "qty": 1.0}]

    adapter = AlpacaBrokerAdapter(client=FakeClient())
    adapter.submit({"symbol": "SPY", "qty": 3, "side": "buy", "order_class": "oto", "stop_loss": 490.0})
    adapter.cancel("o1")
    adapter.replace("o1", stop_price=495.0)
    assert calls[0][1]["symbol"] == "SPY" and calls[0][1]["stop_loss"] == 490.0
    assert calls[1] == ("cancel", "o1")
    assert adapter.activities()[0]["symbol"] == "SPY"


def test_lab_modules_can_be_disabled_but_core_ones_cannot(monkeypatch):
    import app.main as m

    monkeypatch.setenv("AXIOM_DISABLED_MODULES", "econ, crypto, backtests")
    assert m._module_enabled("econ") is False
    assert m._module_enabled("crypto") is False
    assert m._module_enabled("backtests") is False
    # the desk itself is never switchable off
    assert m._module_enabled("portfolio") is True
    assert m._module_enabled("execution") is True
    assert m._module_enabled("agent") is True
    monkeypatch.setenv("AXIOM_DISABLED_MODULES", "")
    assert m._module_enabled("econ") is True


def test_health_reports_ops_sections(client):
    body = client.get("/api/health").json()
    assert set(body["ops"]) >= {"scheduler", "desk", "ledger", "data"}
    assert "newest_bar" in body["ops"]["data"]
    # The desk section used to call `SessionStore.list(limit=...)`, an argument the
    # method did not accept; the TypeError was caught and reported as "session store
    # unavailable" on a healthy database.
    assert "note" not in body["ops"]["desk"]
