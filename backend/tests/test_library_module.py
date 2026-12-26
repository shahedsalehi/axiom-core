"""Tests for the W7-C strategy-library module (app/modules/library).

Verifies manifest registration, that all 8 /api/library routes live ONLY in the
module router, and exercises the HTTP contract for representative endpoints
through a STANDALONE mini-app. Every store the library routes touch is
redirected into a tmp directory so tests never touch backend/data_cache.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.modules import ModuleRegistry, load_manifest
from app.modules.library.module import MANIFEST_PATH, register
from app.modules.library.router import ROUTE_INVENTORY, router

EXPECTED_LIBRARY_ROUTES = {
    ("POST", "/api/library"),
    ("POST", "/api/library/{sid}/record"),
    ("GET", "/api/library"),
    ("POST", "/api/library/compare"),
    ("GET", "/api/library/presets"),
    ("GET", "/api/library/{sid}"),
    ("DELETE", "/api/library/{sid}"),
    ("POST", "/api/library/presets/import"),
}


@pytest.fixture
def isolated_library_store(tmp_path, monkeypatch):
    """Redirect the library store into tmp_path."""
    from app.engine.strategylib import StrategyLibrary

    import app.main as main_mod

    lib = StrategyLibrary(root=tmp_path / "strategies")
    monkeypatch.setattr(main_mod, "strategylib", lib)
    # Also patch strategylib module's PRESETS reference if needed – stays same
    return lib


@pytest.fixture
def client(isolated_library_store):
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


# --- module wiring ----------------------------------------------------------------


def test_manifest_parses_with_library_prefix():
    m = load_manifest(MANIFEST_PATH)
    assert m.name == "library"
    assert m.router_prefix == "/api"
    assert m.version and m.description


def test_router_inventory_is_complete():
    """The declared inventory matches the full legacy set of 8 routes."""
    assert EXPECTED_LIBRARY_ROUTES == set(ROUTE_INVENTORY)
    assert len(ROUTE_INVENTORY) == 8


def test_register_wires_router():
    registry = ModuleRegistry()
    register(registry)
    m = registry.get("library")
    assert m.router_prefix == "/api"
    r = registry.router("library")
    methods_paths = set()
    for route in r.routes:
        for meth in (route.methods or set()) - {"HEAD", "OPTIONS"}:
            methods_paths.add((meth, route.path))
    assert methods_paths == EXPECTED_LIBRARY_ROUTES


# --- HTTP contract (standalone mini-app) ----------------------------------------


def _assert_clean(resp):
    # live data calls without credentials must degrade to clean JSON, never HTML
    assert resp.status_code < 500 or "application/json" in resp.headers.get("content-type", "")


def test_library_list_empty(client):
    r = client.get("/api/library")
    assert r.status_code == 200
    assert "strategies" in r.json()
    _assert_clean(r)


def test_library_presets(client):
    r = client.get("/api/library/presets")
    assert r.status_code == 200
    assert "presets" in r.json()
    _assert_clean(r)


def test_library_create_get_delete_roundtrip(client):
    # minimal plausible StrategySaveRequest shape
    body = {
        "strategy": "sma_cross",
        "kind": "single",
        "symbol": "SPY",
        "start": "2020-01-01",
        "end": "2020-06-01",
    }
    created = client.post("/api/library", json=body)
    _assert_clean(created)
    assert created.status_code == 200
    sid = created.json()["id"]
    assert sid

    # get
    got = client.get(f"/api/library/{sid}")
    assert got.status_code == 200
    assert got.json()["id"] == sid
    _assert_clean(got)

    # record a snapshot
    rec = client.post(f"/api/library/{sid}/record", json={"metrics": {"sharpe": 1.2}, "equity": []})
    _assert_clean(rec)
    assert rec.status_code == 200
    assert rec.json()["snapshots"] >= 1

    # compare
    cmp = client.post("/api/library/compare", json={"ids": [sid]})
    _assert_clean(cmp)
    # may be 200 or 400 depending on compare logic, but never 500+HTML
    assert cmp.status_code in (200, 400)

    # list should now contain sid
    listed = client.get("/api/library")
    assert listed.status_code == 200
    assert any(s["id"] == sid for s in listed.json()["strategies"])

    # delete
    deleted = client.delete(f"/api/library/{sid}")
    assert deleted.status_code == 200
    assert deleted.json() == {"ok": True}

    # get after delete -> 404
    assert client.get(f"/api/library/{sid}").status_code == 404
    assert client.delete(f"/api/library/{sid}").status_code == 404


def test_library_compare_requires_ids(client):
    r = client.post("/api/library/compare", json={"ids": []})
    assert r.status_code == 400
    _assert_clean(r)


def test_library_record_missing_is_404(client):
    r = client.post("/api/library/nope/record", json={"metrics": {"sharpe": 1}, "equity": []})
    assert r.status_code == 404
    _assert_clean(r)


def test_library_presets_import(client):
    # without snapshot – no market data needed
    r = client.post("/api/library/presets/import", json={"preset_id": "golden-cross", "with_snapshot": False})
    _assert_clean(r)
    assert r.status_code == 200
    assert "id" in r.json()
    assert r.json()["snapshot"] is False

    # unknown preset -> 404
    r2 = client.post("/api/library/presets/import", json={"preset_id": "__nope__"})
    assert r2.status_code == 404
    _assert_clean(r2)


def test_library_contract_all_routes_probe(client):
    """Probe every library route with a plausible minimal request; none may 500 as HTML."""
    probes = [
        client.get("/api/library"),
        client.get("/api/library/presets"),
        client.get("/api/library/dummy-sid"),
        client.delete("/api/library/dummy-sid"),
        client.post("/api/library", json={"strategy": "sma_cross"}),
        client.post("/api/library/dummy-sid/record", json={}),
        client.post("/api/library/compare", json={}),
        client.post("/api/library/presets/import", json={"preset_id": "golden-cross"}),
    ]
    for resp in probes:
        _assert_clean(resp)
