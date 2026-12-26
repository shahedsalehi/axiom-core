"""Tests for the W7-B trade-plans module (app/modules/plans).

Verifies manifest registration, that all 11 /api/plans routes live in the
module router, and exercises the HTTP contract for representative endpoints
through a standalone FastAPI mini-app with an isolated PlanStore.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.modules import ModuleRegistry, load_manifest
from app.modules.plans.module import MANIFEST_PATH
from app.modules.plans.router import ROUTE_INVENTORY, router

EXPECTED_PLANS_ROUTES = {
    ("POST", "/api/plans"),
    ("GET", "/api/plans"),
    ("POST", "/api/plans/diff"),
    ("POST", "/api/plans/evaluate-history"),
    ("GET", "/api/plans/calibration"),
    ("GET", "/api/plans/{pid}"),
    ("GET", "/api/plans/{plan_id}/outcomes"),
    ("POST", "/api/plans/{plan_id}/evaluate"),
    ("GET", "/api/plans/{pid}/evidence"),
    ("POST", "/api/plans/{pid}/validate"),
    ("POST", "/api/plans/{pid}/simulate"),
    ("DELETE", "/api/plans/{pid}"),
}


@pytest.fixture
def isolated_stores(tmp_path, monkeypatch):
    """Redirect plan store into tmp_path so tests never touch data_cache."""
    from app.agent.plan import PlanStore
    import app.agent.plan as plan_mod

    plans = PlanStore(root=tmp_path / "plans")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans)

    # Keep get_quotes from hitting network; validate/simulate handle empty quotes as NO QUOTE/NO DATA.
    import app.data.fetcher as fetcher_mod
    monkeypatch.setattr(fetcher_mod, "get_quotes", lambda symbols: [])

    # Ensure outcomes evaluate doesn't hit yfinance either
    try:
        import app.agent.outcomes as oc_mod
        monkeypatch.setattr(oc_mod, "_load_history", lambda sym: None)
    except Exception:
        pass
    return {"plans": plans}


@pytest.fixture
def client(isolated_stores):
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


# --- module wiring ----------------------------------------------------------------


def test_manifest_parses_with_plans_prefix():
    m = load_manifest(MANIFEST_PATH)
    assert m.name == "plans"
    assert m.router_prefix == "/api"
    assert m.version and m.description
    assert "Trade-plan" in m.description or "trade-plan" in m.description.lower()


def test_router_inventory_is_complete():
    """The declared inventory matches the full legacy set of 11 routes."""
    assert EXPECTED_PLANS_ROUTES == set(ROUTE_INVENTORY)
    assert len(ROUTE_INVENTORY) == 12


def test_register_wires_router():
    registry = ModuleRegistry()
    from app.modules.plans.module import register

    register(registry)
    m = registry.get("plans")
    assert m.router_prefix == "/api"
    r = registry.router("plans")
    methods_paths = set()
    for route in r.routes:
        for meth in (route.methods or set()) - {"HEAD", "OPTIONS"}:
            methods_paths.add((meth, route.path))
    assert methods_paths == EXPECTED_PLANS_ROUTES


# --- HTTP contract ----------------------------------------------------------------


def test_plans_crud_and_subresources(client, isolated_stores):
    # Minimal valid plan body
    payload = {
        "title": "Test plan W7-B",
        "report": "# Review\nMarket review body",
        "trade_plan": [
            {"symbol": "AAPL", "side": "long", "entry": 100, "stop": 90, "target": 110, "confidence": "high"}
        ],
    }
    r = client.post("/api/plans", json=payload)
    assert r.status_code in (200, 201), r.text
    assert r.headers.get("content-type", "").startswith("application/json")
    body = r.json()
    pid = body.get("id")
    assert pid, body

    # appears in list
    r2 = client.get("/api/plans")
    assert r2.status_code == 200
    assert r2.headers.get("content-type", "").startswith("application/json")
    plans = r2.json().get("plans") or []
    assert any(p["id"] == pid for p in plans)

    # get single
    r3 = client.get(f"/api/plans/{pid}")
    assert r3.status_code == 200
    assert r3.headers.get("content-type", "").startswith("application/json")
    assert r3.json().get("id") == pid
    assert r3.json()["trade_plan"] == body["trade_plan"]

    exported = client.get(f"/api/plans/{pid}", params={"research_export": True})
    assert exported.status_code == 200
    content = exported.json()
    assert content["source_id"] == pid
    assert content["schema_version"] == 1
    assert "Market review body" in content["body_md"]
    assert "trade_plan" not in content
    assert len(content["sha256"]) == 64

    # outcomes before evaluate -> 200 list shape
    r4 = client.get(f"/api/plans/{pid}/outcomes")
    assert r4.status_code == 200
    assert r4.headers.get("content-type", "").startswith("application/json")
    j4 = r4.json()
    assert "outcomes" in j4
    assert isinstance(j4["outcomes"], list)

    # validate -> <500 JSON
    r5 = client.post(f"/api/plans/{pid}/validate")
    assert r5.status_code < 500, r5.text
    assert r5.headers.get("content-type", "").startswith("application/json")
    # ensure JSON parseable
    _ = r5.json()

    # simulate -> <500 JSON (may be no_data); use an old date to avoid live quote path
    r6 = client.post(f"/api/plans/{pid}/simulate", json={"date": "2020-01-02"})
    assert r6.status_code < 500, r6.text
    assert r6.headers.get("content-type", "").startswith("application/json")
    j6 = r6.json()
    # simulate writes an evaluation; may have ideas with NO DATA
    assert "ideas" in j6 or "outcomes" in j6 or "date" in j6

    # GET outcomes again after simulate should still be 200
    r7 = client.get(f"/api/plans/{pid}/outcomes")
    assert r7.status_code == 200
    assert isinstance(r7.json().get("outcomes"), list)

    # evidence -> 200 JSON (plan has no session, so empty steps but still 200)
    r8 = client.get(f"/api/plans/{pid}/evidence")
    assert r8.status_code == 200
    assert r8.headers.get("content-type", "").startswith("application/json")
    j8 = r8.json()
    assert j8.get("plan_id") == pid

    # diff: create second plan then diff
    payload2 = {"title": "Second plan", "report": "other", "trade_plan": [{"symbol": "MSFT", "side": "short", "entry": 200}]}
    r9 = client.post("/api/plans", json=payload2)
    assert r9.status_code in (200, 201)
    pid2 = r9.json().get("id")
    r_diff = client.post("/api/plans/diff", json={"a": pid, "b": pid2})
    assert r_diff.status_code == 200
    assert r_diff.headers.get("content-type", "").startswith("application/json")
    _ = r_diff.json()

    # calibration -> 200 JSON
    r_cal = client.get("/api/plans/calibration")
    assert r_cal.status_code == 200
    assert r_cal.headers.get("content-type", "").startswith("application/json")
    jcal = r_cal.json()
    assert "n_evaluated" in jcal

    # delete -> 200 then GET -> 404 JSON
    r_del = client.delete(f"/api/plans/{pid}")
    assert r_del.status_code == 200
    assert r_del.headers.get("content-type", "").startswith("application/json")
    assert r_del.json() == {"ok": True}
    r_gone = client.get(f"/api/plans/{pid}")
    assert r_gone.status_code == 404
    assert r_gone.headers.get("content-type", "").startswith("application/json")
    assert "detail" in r_gone.json()

    # ensure every response was JSON, never HTML traceback
    for resp in [r, r2, r3, r4, r5, r6, r7, r8, r9, r_diff, r_cal, r_del, r_gone]:
        assert "text/html" not in resp.headers.get("content-type", "")


def test_plans_outcomes_and_evaluate_contract(client, isolated_stores):
    # Create a plan for outcomes/evaluate probes
    payload = {
        "title": "Outcome plan",
        "report": "r",
        "trade_plan": [{"symbol": "FAKE", "side": "long", "entry": 100, "date": "2020-01-02"}],
    }
    r = client.post("/api/plans", json=payload)
    pid = r.json()["id"]

    # GET outcomes -> 200 list shape
    r1 = client.get(f"/api/plans/{pid}/outcomes")
    assert r1.status_code == 200
    assert isinstance(r1.json().get("outcomes"), list)

    # POST evaluate -> <500 JSON (with mocked _load_history returning None => no_data)
    r2 = client.post(f"/api/plans/{pid}/evaluate", json={"min_age_days": 0})
    assert r2.status_code < 500, r2.text
    assert r2.headers.get("content-type", "").startswith("application/json")
    j2 = r2.json()
    assert "outcomes" in j2 or "evaluated" in j2
    assert "text/html" not in r2.headers.get("content-type", "")

    # 404 on missing plan for outcomes/evaluate
    r404a = client.get("/api/plans/doesnotexist/outcomes")
    assert r404a.status_code == 404
    assert r404a.headers.get("content-type", "").startswith("application/json")
    r404b = client.post("/api/plans/doesnotexist/evaluate", json={})
    assert r404b.status_code == 404
    assert r404b.headers.get("content-type", "").startswith("application/json")

    # DELETE then 404 for subresources also exercises JSON error
    client.delete(f"/api/plans/{pid}")
