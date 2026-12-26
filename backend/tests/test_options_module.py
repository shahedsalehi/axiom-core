"""Tests for the W7-C options module (app/modules/options).

Verifies manifest registration, that all 7 /api/options routes live ONLY in the
module router, and exercises the HTTP contract through a STANDALONE mini-app.
File caches are redirected into tmp_path so tests never touch
backend/data_cache.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.modules import ModuleRegistry, load_manifest
from app.modules.options.module import MANIFEST_PATH, register
from app.modules.options.router import ROUTE_INVENTORY, router

EXPECTED_OPTIONS_ROUTES = {
    ("GET", "/api/options/{symbol}/expiries"),
    ("GET", "/api/options/{symbol}/chain"),
    ("GET", "/api/options/{symbol}/analytics"),
    ("POST", "/api/options/{symbol}/snapshot"),
    ("GET", "/api/options/{symbol}/iv-rank"),
    ("GET", "/api/options/{symbol}/term-structure"),
    ("POST", "/api/options/scenario"),
}


@pytest.fixture
def isolated_options_store(tmp_path, monkeypatch):
    """Redirect option chain/snapshot file caches into tmp_path."""
    from app.options.chains import ChainSnapshotStore, OptionChainCache
    import app.options.chains as chains_mod

    cache = OptionChainCache(root=tmp_path / "options")
    snaps = ChainSnapshotStore(root=tmp_path / "options" / "snapshots")
    monkeypatch.setattr(chains_mod, "_cache", cache)
    monkeypatch.setattr(chains_mod, "_snapshots", snaps)
    # also patch DEFAULT_ROOT consumers if any
    monkeypatch.setattr(chains_mod, "DEFAULT_ROOT", tmp_path / "options")
    return {"cache": cache, "snapshots": snaps}


@pytest.fixture
def client(isolated_options_store):
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


# --- module wiring ----------------------------------------------------------------


def test_manifest_parses_with_options_prefix():
    m = load_manifest(MANIFEST_PATH)
    assert m.name == "options"
    assert m.router_prefix == "/api"
    assert m.version and m.description


def test_router_inventory_is_complete():
    """The declared inventory matches the full legacy set of 7 routes."""
    assert EXPECTED_OPTIONS_ROUTES == set(ROUTE_INVENTORY)
    assert len(ROUTE_INVENTORY) == 7


def test_register_wires_router():
    registry = ModuleRegistry()
    register(registry)
    m = registry.get("options")
    assert m.router_prefix == "/api"
    r = registry.router("options")
    methods_paths = set()
    for route in r.routes:
        for meth in (route.methods or set()) - {"HEAD", "OPTIONS"}:
            methods_paths.add((meth, route.path))
    assert methods_paths == EXPECTED_OPTIONS_ROUTES


# --- HTTP contract (standalone mini-app) ----------------------------------------


def _assert_clean(resp):
    assert resp.status_code < 500 or "application/json" in resp.headers.get("content-type", "")


def test_options_expiries_contract(client):
    r = client.get("/api/options/SPY/expiries")
    _assert_clean(r)
    # may be 200 with live network or 400/404 degraded, but never HTML 500
    assert r.headers.get("content-type", "").startswith("application/json") or r.status_code < 500


def test_options_chain_requires_expiry(client):
    # missing required query param -> 422 (validation), still JSON
    r = client.get("/api/options/SPY/chain")
    assert r.status_code == 422
    _assert_clean(r)

    # with dummy expiry – should degrade to 400 JSON, never 500 HTML
    r2 = client.get("/api/options/SPY/chain", params={"expiry": "2025-01-17"})
    _assert_clean(r2)
    assert r2.status_code in (200, 400, 422)


def test_options_analytics_contract(client):
    r = client.get("/api/options/SPY/analytics", params={"expiry": "2025-01-17"})
    _assert_clean(r)
    assert r.status_code in (200, 400, 422)


def test_options_snapshot_contract(client):
    r = client.post("/api/options/SPY/snapshot")
    _assert_clean(r)
    assert r.status_code in (200, 400)


def test_options_iv_rank_and_term_structure(client):
    r1 = client.get("/api/options/SPY/iv-rank")
    _assert_clean(r1)
    assert r1.status_code in (200, 400)

    r2 = client.get("/api/options/SPY/term-structure")
    _assert_clean(r2)
    assert r2.status_code in (200, 400)


def test_options_scenario_contract(client):
    # minimal plausible scenario body
    body = {"spot": 100.0, "days_to_expiry": 30, "legs": [], "rate": 0.05}
    r = client.post("/api/options/scenario", json=body)
    _assert_clean(r)
    # empty legs may still succeed or return 400, but never 500 HTML
    assert r.status_code in (200, 400)

    # missing required fields -> 400
    r2 = client.post("/api/options/scenario", json={})
    _assert_clean(r2)
    assert r2.status_code == 400

    # with a simple leg
    body2 = {
        "spot": 100,
        "days_to_expiry": 30,
        "legs": [{"type": "call", "strike": 105, "quantity": 1}],
    }
    r3 = client.post("/api/options/scenario", json=body2)
    _assert_clean(r3)
    assert r3.status_code in (200, 400)


def test_options_contract_all_routes_probe(client):
    """Probe every options route with minimal requests; none may 500 as HTML."""
    probes = [
        client.get("/api/options/AAPL/expiries"),
        client.get("/api/options/AAPL/chain", params={"expiry": "2025-01-17"}),
        client.get("/api/options/AAPL/analytics", params={"expiry": "2025-01-17"}),
        client.post("/api/options/AAPL/snapshot"),
        client.get("/api/options/AAPL/iv-rank"),
        client.get("/api/options/AAPL/term-structure"),
        client.post("/api/options/scenario", json={"spot": 1, "days_to_expiry": 7, "legs": []}),
    ]
    for resp in probes:
        _assert_clean(resp)
        # ensure JSON content-type when status is error
        if resp.status_code >= 400:
            assert "application/json" in resp.headers.get("content-type", "")
