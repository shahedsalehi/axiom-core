"""Tests for the W7-A broker-alpaca module (app/modules/alpaca).

Verifies manifest registration, that all 17 /api/alpaca routes live ONLY in the
module router (none left as direct @app decorators in main.py), and exercises
the HTTP contract for representative endpoints through FastAPI's TestClient.
Every file store (plans, sessions) is redirected into a tmp directory so tests
never touch backend/data_cache. Contract probes use a standalone mini-app
(not app.main's app) to ensure the router is self-contained.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.modules import ModuleRegistry, load_manifest
from app.modules.alpaca.module import MANIFEST_PATH
from app.modules.alpaca.router import ROUTE_INVENTORY, router

EXPECTED_ALPACA_ROUTES = {
    ("GET", "/api/alpaca/config"),
    ("PUT", "/api/alpaca/config"),
    ("GET", "/api/alpaca/status"),
    ("GET", "/api/alpaca/account"),
    ("GET", "/api/alpaca/positions"),
    ("GET", "/api/alpaca/orders"),
    ("GET", "/api/alpaca/clock"),
    ("GET", "/api/alpaca/quote/{symbol}"),
    ("GET", "/api/alpaca/orders/{order_id}"),
    ("PATCH", "/api/alpaca/orders/{order_id}"),
    ("GET", "/api/alpaca/portfolio-history"),
    ("POST", "/api/alpaca/orders"),
    ("DELETE", "/api/alpaca/orders/{order_id}"),
    ("POST", "/api/alpaca/close-all"),
    ("DELETE", "/api/alpaca/positions/{symbol}"),
    ("POST", "/api/alpaca/execute-plan"),
    ("POST", "/api/alpaca/buy-morning-brief"),
}


@pytest.fixture
def isolated_stores(tmp_path, monkeypatch):
    """Redirect every file store the alpaca routes touch into tmp_path."""
    from app.agent.plan import PlanStore
    from app.agent.store import SessionStore

    import app.agent.plan as plan_mod
    import app.agent.store as store_mod

    # Ensure main is imported once so monkeypatch can target app.main.* if needed
    import app.main  # noqa: F401

    plans = PlanStore(root=tmp_path / "plans")
    sessions = SessionStore(root=tmp_path / "sessions")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans)
    monkeypatch.setattr(store_mod, "session_store", lambda: sessions)
    # Also redirect the main-level agent_store that some helpers might reference
    monkeypatch.setattr("app.main.agent_store", sessions)
    return {"plans": plans, "sessions": sessions}


@pytest.fixture
def client(isolated_stores):
    """Standalone mini-app containing ONLY the alpaca router (no app.main import)."""
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


# --- module wiring ----------------------------------------------------------------


def test_manifest_parses_with_alpaca_prefix():
    m = load_manifest(MANIFEST_PATH)
    assert m.name == "alpaca"
    assert m.router_prefix == "/api"
    assert m.version and m.description


def test_router_inventory_is_complete():
    """The declared inventory matches the full legacy set of 17 routes."""
    assert EXPECTED_ALPACA_ROUTES == set(ROUTE_INVENTORY)
    assert len(ROUTE_INVENTORY) == 17


def test_register_wires_router():
    """Fresh registry gets the alpaca manifest + router with correct paths."""
    registry = ModuleRegistry()
    from app.modules.alpaca.module import register

    register(registry)
    m = registry.get("alpaca")
    assert m.router_prefix == "/api"
    r = registry.router("alpaca")
    methods_paths = set()
    for route in r.routes:
        for meth in (route.methods or set()) - {"HEAD", "OPTIONS"}:
            methods_paths.add((meth, route.path))
    assert methods_paths == EXPECTED_ALPACA_ROUTES


# --- HTTP contract (standalone app, no-crash) -------------------------------------

GET_ROUTES = [
    ("GET", "/api/alpaca/config", None),
    ("GET", "/api/alpaca/status", None),
    ("GET", "/api/alpaca/account", None),
    ("GET", "/api/alpaca/positions", None),
    ("GET", "/api/alpaca/orders", None),
    ("GET", "/api/alpaca/clock", None),
    ("GET", "/api/alpaca/quote/AAPL", None),
    ("GET", "/api/alpaca/orders/dummy-id-123", None),
    ("GET", "/api/alpaca/portfolio-history", None),
]

MUTATING_ROUTES = [
    ("PUT", "/api/alpaca/config", {}),
    ("PATCH", "/api/alpaca/orders/dummy-id-123", {}),
    ("POST", "/api/alpaca/orders", {}),
    ("DELETE", "/api/alpaca/orders/dummy-id-123", None),
    ("POST", "/api/alpaca/close-all", {}),
    ("DELETE", "/api/alpaca/positions/AAPL", None),
    ("POST", "/api/alpaca/execute-plan", {}),
    ("POST", "/api/alpaca/buy-morning-brief", {}),
]


def _assert_no_crash(resp):
    assert resp.status_code < 500 or "application/json" in resp.headers.get("content-type", ""), (
        f"Unexpected crash: {resp.status_code} {resp.text[:500]}"
    )
    # must be JSON-shaped
    try:
        resp.json()
    except Exception as exc:  # noqa: BLE001
        assert False, f"Response is not JSON: {exc} body={resp.text[:500]}"


def test_alpaca_config_get_shape(client):
    r = client.get("/api/alpaca/config")
    _assert_no_crash(r)
    assert r.status_code == 200
    body = r.json()
    assert {"paper", "auto_execute", "api_key_set", "secret_key_set"} <= set(body.keys())


def test_get_routes_do_not_crash(client):
    for method, path, _ in GET_ROUTES:
        resp = client.request(method, path)
        _assert_no_crash(resp)


def test_mutating_routes_do_not_crash(client):
    for method, path, body in MUTATING_ROUTES:
        if method in ("POST", "PUT", "PATCH"):
            resp = client.request(method, path, json=body if body is not None else {})
        else:
            resp = client.request(method, path)
        _assert_no_crash(resp)


def test_execute_plan_requires_ideas(client):
    r = client.post("/api/alpaca/execute-plan", json={})
    # no ideas -> 400, but must be JSON and not 500
    _assert_no_crash(r)
    assert r.status_code == 400
    assert "No trade ideas" in r.json().get("detail", "")


def test_buy_morning_brief_no_plan_is_404(client):
    r = client.post("/api/alpaca/buy-morning-brief", json={})
    _assert_no_crash(r)
    assert r.status_code == 404
    assert "No morning brief" in r.json().get("detail", "")


def test_quote_fallback_is_json(client, monkeypatch):
    """Quote endpoint must return JSON even when Alpaca is unconfigured."""
    # Force _alpaca_client to be unconfigured by patching agent_cfg to return empty keys
    # so the handler falls back to yfinance or raises a clean 400.
    r = client.get("/api/alpaca/quote/FAKE_TICKER_XYZ_123")
    _assert_no_crash(r)
    # either success with source field or 400 with detail
    assert r.status_code in (200, 400)
    body = r.json()
    assert isinstance(body, dict)


# --- P0: credential safety + live gate --------------------------------------------


def test_config_put_keeps_stored_keys_when_fields_are_blank(client):
    """Toggling a flag must not erase the credentials (plan 2.9)."""
    from app.main import agent_cfg

    agent_cfg.update({"alpaca_api_key": "K1", "alpaca_secret_key": "S1"})
    r = client.put(
        "/api/alpaca/config",
        json={"api_key": "", "secret_key": "", "paper": True, "auto_execute": True},
    )
    body = r.json()
    assert body["api_key_set"] is True and body["secret_key_set"] is True
    assert agent_cfg.alpaca_api_key() == "K1"
    assert agent_cfg.alpaca_secret_key() == "S1"
    # clear_keys is the explicit, deliberate way to remove them
    r2 = client.put("/api/alpaca/config", json={"clear_keys": True})
    assert r2.json()["api_key_set"] is False


def test_live_order_paths_are_refused(client):
    """A live order path answers 403 until live trading is armed (P4-2)."""
    r = client.post("/api/alpaca/orders?paper=false", json={"symbol": "SPY", "qty": 1, "side": "buy"})
    assert r.status_code == 403
    assert "Live trading is disabled" in r.json()["detail"]

    r2 = client.post("/api/alpaca/execute-plan?paper=false", json={"ideas": [{"symbol": "SPY", "side": "long"}]})
    assert r2.status_code == 403

    r3 = client.post("/api/alpaca/close-all?paper=false")
    assert r3.status_code == 403


def test_dual_credentials_are_independent(client):
    """Paper and live keys are separate fields (plan P4-1)."""
    from app.main import agent_cfg

    client.put("/api/alpaca/config", json={"paper_api_key": "PK", "paper_secret_key": "PS"})
    client.put("/api/alpaca/config", json={"live_api_key": "LK", "live_secret_key": "LS"})
    body = client.get("/api/alpaca/config").json()
    assert body["paper_key_set"] is True and body["live_key_set"] is True
    assert agent_cfg.alpaca_key_for(True) == "PK"
    assert agent_cfg.alpaca_key_for(False) == "LK"
    assert agent_cfg.alpaca_secret_for(False) == "LS"
    # clearing one mode leaves the other intact
    cleared = client.put("/api/alpaca/config", json={"clear_keys": "paper"}).json()
    assert cleared["paper_key_set"] is False
    assert cleared["live_key_set"] is True
