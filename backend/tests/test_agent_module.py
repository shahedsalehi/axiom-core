"""Tests for the W4-J research-agent module (app/modules/agent).

Verifies manifest registration, that all 40 /api/agent routes live ONLY in the
module router (none left as direct @app decorators in main.py), and exercises
the HTTP contract for representative endpoints through FastAPI's TestClient.
Every store (sessions, plans, knowledge, panels, journal) is redirected into a
tmp directory so tests never touch backend/data_cache.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.core.modules import load_manifest
from app.modules.agent.module import MANIFEST_PATH
from app.modules.agent.router import ROUTE_INVENTORY

EXPECTED_AGENT_ROUTES = {
    ("GET", "/api/agent/config"),
    ("PUT", "/api/agent/config"),
    ("GET", "/api/agent/providers"),
    ("POST", "/api/agent/sessions"),
    ("POST", "/api/agent/parse-brief"),
    ("POST", "/api/agent/chat"),
    ("POST", "/api/agent/chat/stream"),
    ("GET", "/api/agent/chat/{sid}/history"),
    ("POST", "/api/agent/eval"),
    ("GET", "/api/agent/eval/runs"),
    ("GET", "/api/agent/eval/runs/{run_id}"),
    ("POST", "/api/agent/eval/runs/{run_id}/settle"),
    ("GET", "/api/agent/eval/compare"),
    ("GET", "/api/agent/sessions/{sid}/diagnose"),
    ("POST", "/api/agent/panel"),
    ("GET", "/api/agent/models"),
    ("POST", "/api/agent/models"),
    ("GET", "/api/agent/panels"),
    ("POST", "/api/agent/panels"),
    ("DELETE", "/api/agent/panels/{name}"),
    ("GET", "/api/agent/learnings"),
    ("GET", "/api/agent/rag"),
    ("GET", "/api/agent/rag/search"),
    ("POST", "/api/agent/rag/vault"),
    ("POST", "/api/agent/learnings"),
    ("POST", "/api/agent/learnings/teach"),
    ("POST", "/api/agent/learnings/{lid}/promote"),
    ("DELETE", "/api/agent/learnings/{lid}"),
    ("POST", "/api/agent/sessions/{sid}/share"),
    ("GET", "/api/agent/market-context"),
    ("POST", "/api/agent/morning-brief"),
    ("POST", "/api/agent/evening-brief"),
    ("POST", "/api/agent/portfolio-review"),
    # 2026-10-22: the daily desk run (plan P2-4).
    ("POST", "/api/agent/desk-run"),
    ("POST", "/api/agent/stock-research"),
    ("POST", "/api/agent/weekly-brief"),
    ("POST", "/api/agent/crypto-brief"),
    ("GET", "/api/agent/sessions"),
    ("POST", "/api/agent/sessions/{sid}/run"),
    ("POST", "/api/agent/sessions/{sid}/lint"),
    ("GET", "/api/agent/sessions/{sid}"),
    ("GET", "/api/agent/sessions/{sid}/evidence"),
    ("POST", "/api/agent/sessions/{sid}/approve"),
    ("POST", "/api/agent/sessions/{sid}/resume"),
    ("GET", "/api/agent/sessions/{sid}/trajectory"),
    ("DELETE", "/api/agent/sessions/{sid}"),
    ("POST", "/api/agent/dag/plan"),
    ("GET", "/api/agent/dag/{plan_id}"),
    ("PUT", "/api/agent/dag/{plan_id}"),
    ("POST", "/api/agent/dag/{plan_id}/approve"),
    ("POST", "/api/agent/dag/{plan_id}/run"),
    ("GET", "/api/agent/dag/runs/{run_id}"),
    ("GET", "/api/agent/dag/runs/{run_id}/artifacts/{task_id}"),
    ("GET", "/api/agent/dag/runs/{run_id}/evidence"),
}


@pytest.fixture
def isolated_stores(tmp_path, monkeypatch):
    """Redirect every store the agent routes touch into tmp_path."""
    from app.agent.journal import TradeJournal
    from app.agent.knowledge import KnowledgeStore
    from app.agent.panel import PanelStore
    from app.agent.plan import PlanStore
    from app.agent.store import SessionStore

    import app.agent.journal as journal_mod
    import app.agent.knowledge as knowledge_mod
    import app.agent.panel as panel_mod
    import app.agent.plan as plan_mod

    sessions = SessionStore(root=tmp_path / "sessions")
    monkeypatch.setattr("app.main.agent_store", sessions)
    monkeypatch.setattr(knowledge_mod, "knowledge_store",
                        lambda: KnowledgeStore(path=tmp_path / "learnings.json"))
    monkeypatch.setattr(panel_mod, "panel_store",
                        lambda: PanelStore(path=tmp_path / "panels.json"))
    monkeypatch.setattr(journal_mod, "trade_journal",
                        lambda: TradeJournal(path=tmp_path / "journal.json"))
    plans = PlanStore(root=tmp_path / "plans")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans)
    return {"sessions": sessions, "plans": plans}


@pytest.fixture
def client(isolated_stores):
    from app.main import app

    return TestClient(app)


# --- module wiring ----------------------------------------------------------------


def test_manifest_parses_with_agent_prefix():
    m = load_manifest(MANIFEST_PATH)
    assert m.name == "agent"
    assert m.router_prefix == "/api"
    assert m.version and m.description


def test_router_inventory_is_complete():
    """The declared inventory matches the full set of agent routes.

    (29 session/panel/learning + 8 P1-1 DAG + 2 P1-3 hybrid RAG + 1 P1-4 promote
    + the stock/event research route.)
    """
    assert EXPECTED_AGENT_ROUTES == set(ROUTE_INVENTORY)
    assert len(ROUTE_INVENTORY) == 54


def test_registry_holds_agent_module():
    from app.main import _module_registry

    m = _module_registry.get("agent")
    assert m.router_prefix == "/api"
    router = _module_registry.router("agent")
    methods_paths = set()
    for r in router.routes:
        for meth in (r.methods or set()) - {"HEAD", "OPTIONS"}:
            methods_paths.add((meth, r.path))
    assert methods_paths == EXPECTED_AGENT_ROUTES


def test_no_agent_routes_remain_on_main_app():
    """Migration completeness: no direct @app-decorated /api/agent routes may
    survive in main.py (included routers appear as nested wrapper objects,
    direct decorators as flat APIRoutes)."""
    from fastapi.routing import APIRoute

    from app.main import app

    leftovers = [
        (getattr(r, "methods", set()) - {"HEAD", "OPTIONS"}, getattr(r, "path", ""))
        for r in app.router.routes
        if type(r) is APIRoute and getattr(r, "path", "").startswith("/api/agent")
    ]
    assert leftovers == []


# --- HTTP contract ----------------------------------------------------------------


def test_providers_endpoint_shape(client):
    r = client.get("/api/agent/providers")
    assert r.status_code == 200
    providers = r.json()["providers"]
    assert "mock" in providers and "openai" in providers
    assert {"label", "api", "base_url", "model"} <= set(providers["mock"])


def test_models_unknown_provider_short_circuits(client):
    r = client.get("/api/agent/models", params={"provider": "bogus"})
    assert r.status_code == 200
    assert r.json() == {"models": []}


def test_parse_brief_requires_text(client):
    r = client.post("/api/agent/parse-brief", json={})
    assert r.status_code == 400
    assert "brief text" in r.json()["detail"]


def test_panel_needs_two_members(client):
    r = client.post("/api/agent/panel", json={"run": False})
    assert r.status_code == 400
    assert "at least 2 members" in r.json()["detail"]


def test_config_get_returns_public_shape(client):
    r = client.get("/api/agent/config")
    assert r.status_code == 200
    body = r.json()
    assert "provider" in body and "model" in body


def test_config_put_rejects_unknown_provider(client):
    r = client.put("/api/agent/config", json={"provider": "__nope__"})
    assert r.status_code == 400
    assert "Unknown provider" in r.json()["detail"]


def test_learnings_crud_over_http(client):
    added = client.post("/api/agent/learnings",
                        json={"text": "trailing stops fit trending ETFs",
                              "symbols": ["SPY"]})
    assert added.status_code == 200
    lid = added.json()["id"]

    listed = client.get("/api/agent/learnings")
    assert listed.status_code == 200
    assert any(item["id"] == lid for item in listed.json()["learnings"])

    assert client.delete(f"/api/agent/learnings/{lid}").json() == {"ok": True}
    assert client.delete(f"/api/agent/learnings/{lid}").status_code == 404
    assert client.get("/api/agent/rag", params={"q": "trailing"}).status_code == 200


def test_panels_delete_missing_is_404(client):
    assert client.delete("/api/agent/panels/__nope__").status_code == 404


def test_session_create_list_get_delete_roundtrip(client):
    created = client.post("/api/agent/sessions",
                          json={"title": "parity", "run": False})
    assert created.status_code == 200
    sid = created.json()["id"]
    assert created.json()["status"] in ("pending", "queued", "created", "waiting")

    listed = client.get("/api/agent/sessions")
    assert listed.status_code == 200
    assert [s["id"] for s in listed.json()["sessions"]] == [sid]

    got = client.get(f"/api/agent/sessions/{sid}")
    assert got.status_code == 200
    assert got.json()["brief"]["title"] == "parity"

    assert client.delete(f"/api/agent/sessions/{sid}").json() == {"ok": True}
    assert client.get(f"/api/agent/sessions/{sid}").status_code == 404


def test_session_subresources_404_on_missing(client):
    checks = [
        client.post("/api/agent/sessions/nope/run", json=None),
        client.post("/api/agent/sessions/nope/lint", json=None),
        client.post("/api/agent/sessions/nope/share", json=None),
        client.get("/api/agent/sessions/nope/evidence"),
        client.post("/api/agent/sessions/nope/approve", json={"action": "approve"}),
        client.delete("/api/agent/sessions/nope"),
    ]
    assert all(r.status_code == 404 for r in checks)


def test_approve_validates_action(client):
    created = client.post("/api/agent/sessions", json={"run": False}).json()
    r = client.post(f"/api/agent/sessions/{created['id']}/approve",
                    json={"action": "approve"})
    # session exists but has no pending gate -> 400 (not 404)
    assert r.status_code == 400
    assert "No pending tool call" in r.json()["detail"]


def test_morning_brief_creates_session_without_run(client, monkeypatch):
    import app.agent.morning as morning_mod
    import app.main as main_mod

    monkeypatch.setattr(morning_mod, "market_context",
                        lambda universe=None: {"indices": [], "news": []})
    private_context_reads = []

    def private_context(snapshot, **kwargs):
        private_context_reads.append("history")
        return snapshot + "\nPrivate past calls"

    def private_book():
        private_context_reads.append("book")
        return "Private paper book"

    monkeypatch.setattr(morning_mod, "enrich_snapshot", private_context)
    monkeypatch.setattr(morning_mod, "portfolio_block", private_book)

    class _StubCache:
        def cached_symbols(self):
            return []

    monkeypatch.setattr(main_mod, "cache", _StubCache())
    r = client.post("/api/agent/morning-brief", json={"run": False})
    assert r.status_code == 200
    body = r.json()
    assert body["kind"] == "morning"
    private_brief = main_mod.agent_store.get(body["id"])["brief"]
    assert "TRADE PLAN" in private_brief["context"]
    assert private_context_reads == ["history", "book"]
    assert "Private past calls" in private_brief["context"]


def test_weekly_brief_kind(client, monkeypatch):
    import app.agent.morning as morning_mod

    monkeypatch.setattr(morning_mod, "market_context", lambda universe=None: {})
    r = client.post("/api/agent/weekly-brief", json={"run": False})
    assert r.status_code == 200
    assert r.json()["kind"] == "weekly"


def test_portfolio_review_without_alpaca(client, monkeypatch):
    import app.main as main_mod

    class _FakeAlpaca:
        configured = False

    monkeypatch.setattr(main_mod, "_alpaca_client", lambda paper=None: _FakeAlpaca())
    r = client.post("/api/agent/portfolio-review", json={"run": False})
    assert r.status_code == 200
    assert r.json()["kind"] == "portfolio_review"
