"""The approve endpoint, for proposals and for the old HITL gate.

One endpoint, two mechanisms. A HITL gate gets a verdict stamped on the pending call (the
runner is polling). A proposal is **applied** here — because the change was never attempted.
Getting these two confused would either apply a trade nobody approved or leave a settings
change silently unapplied.
"""

from __future__ import annotations

import pytest

from app.agent import proposals
from app.agent.config import AgentConfig
from app.agent.store import SessionStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    s = SessionStore(root=tmp_path / "sessions")
    monkeypatch.setattr("app.main.agent_store", s)
    return s


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


def test_approving_a_config_proposal_applies_it(store, client):
    sid = store.create({"title": "chat", "objective": "change a setting", "kind": "chat"})
    before = AgentConfig().max_rounds()
    proposals.propose(
        store,
        sid,
        tool="config_set",
        args={"key": "max_rounds", "value": before + 3},
        summary="raise the round cap",
    )

    response = client.post(f"/api/agent/sessions/{sid}/approve", json={"action": "approve"})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["decision"] == "approved"
    assert body["result"]["after"] == before + 3
    assert AgentConfig().max_rounds() == before + 3
    assert proposals.pending_of(store, sid) is None


def test_rejecting_a_proposal_changes_nothing(store, client):
    sid = store.create({"title": "chat", "objective": "x", "kind": "chat"})
    before = AgentConfig().max_rounds()
    proposals.propose(
        store,
        sid,
        tool="config_set",
        args={"key": "max_rounds", "value": before + 9},
        summary="raise the round cap",
    )
    response = client.post(f"/api/agent/sessions/{sid}/approve", json={"action": "reject"})
    assert response.status_code == 200
    assert response.json()["decision"] == "rejected"
    assert AgentConfig().max_rounds() == before


def test_a_hitl_gate_still_gets_a_verdict_not_an_application(store, client):
    sid = store.create({"title": "run", "objective": "research", "kind": "research"})
    store.update(sid, pending={"name": "monte_carlo", "args": {"n_sims": 500}, "reason": "big"})
    response = client.post(f"/api/agent/sessions/{sid}/approve", json={"action": "approve"})
    assert response.status_code == 200
    assert response.json()["verdict"] == "approved"
    assert store.get(sid)["pending"]["_verdict"] == "approved"


def test_approving_with_nothing_pending_is_a_400(store, client):
    sid = store.create({"title": "run", "objective": "x"})
    response = client.post(f"/api/agent/sessions/{sid}/approve", json={"action": "approve"})
    assert response.status_code == 400


def test_an_unknown_session_is_a_404(client):
    response = client.post("/api/agent/sessions/nope/approve", json={"action": "approve"})
    assert response.status_code == 404


def test_an_invalid_action_is_a_400(store, client):
    sid = store.create({"title": "run", "objective": "x"})
    store.update(sid, pending={"name": "x", "args": {}})
    response = client.post(f"/api/agent/sessions/{sid}/approve", json={"action": "maybe"})
    assert response.status_code == 400
