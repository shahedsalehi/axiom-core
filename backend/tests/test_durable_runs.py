"""Durable runs: a lease, an honest interruption, a resume, and a trajectory.

The failure this prevents is quiet: a backend that dies mid-run leaves `running` in the
row forever, so the UI shows a run that will never finish and the next boot has to guess
which rows were real. The lease makes "alive" a fact (a pid and an expiry) instead of an
assumption, and `/trajectory` makes the cost of a run attributable to the round that spent
it.
"""

from __future__ import annotations

import json
import os

import pytest

from app.agent.store import SessionStore, _lease_alive


@pytest.fixture
def store(tmp_path) -> SessionStore:
    return SessionStore(root=tmp_path / "sessions")


@pytest.fixture
def sid(store):
    return store.create({"title": "durable", "objective": "run", "kind": "research"})


def test_begin_run_takes_a_lease_with_the_process_identity(store, sid):
    token = store.begin_run(sid)
    lease = store.get_lease(sid)
    assert token and lease["token"] == token
    assert lease["pid"] == os.getpid()
    assert lease["expires_at"] > 0
    assert lease["host"]


def test_refresh_extends_the_lease_only_for_the_owner(store, sid):
    token = store.begin_run(sid)
    before = store.get_lease(sid)["expires_at"]
    assert store.refresh_lease(sid, token) is True
    assert store.get_lease(sid)["expires_at"] >= before
    # A superseded process must not be able to extend the run that replaced it.
    assert store.refresh_lease(sid, "someone-else") is False


def test_a_terminal_status_releases_the_lease(store, sid):
    store.begin_run(sid)
    store.set_status(sid, "done")
    assert store.get_lease(sid) == {}
    assert store.get(sid)["run_lease"] == ""


def test_recover_stale_interrupts_a_dead_run_and_clears_its_lease(store, sid):
    store.begin_run(sid)
    store.update(sid, run_lease=json.dumps({"pid": 999_999, "expires_at": 1, "token": "x"}))
    recovered = store.recover_stale()
    assert recovered == [sid]
    assert store.get(sid)["status"] == "interrupted"
    assert store.get(sid)["run_lease"] == ""


def test_recover_stale_leaves_a_live_lease_alone(store, sid):
    """A run in another worker is not stale just because this process booted."""
    import time

    store.begin_run(sid)
    store.update(
        sid,
        run_lease=json.dumps(
            {"pid": os.getpid(), "expires_at": time.time() + 600, "token": "live"}
        ),
    )
    assert store.recover_stale() == []
    assert store.get(sid)["status"] == "queued"


def test_lease_liveness_needs_both_time_and_a_process():
    import time

    future = time.time() + 60
    assert _lease_alive({"pid": os.getpid(), "expires_at": future}) is True
    assert _lease_alive({"pid": os.getpid(), "expires_at": 1}) is False
    assert _lease_alive({"pid": 999_999, "expires_at": future}) is False
    assert _lease_alive({}) is False
    assert _lease_alive({"pid": "not-a-number", "expires_at": future}) is False


# ------------------------------------------------------------------------- API --


@pytest.fixture
def client(store, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    monkeypatch.setattr("app.main.agent_store", store)
    return TestClient(app)


def test_resuming_a_live_run_is_a_409(store, client, sid):
    store.set_status(sid, "running")
    response = client.post(f"/api/agent/sessions/{sid}/resume")
    assert response.status_code == 409


def test_resuming_an_interrupted_run_starts_it(store, client, sid, monkeypatch):
    started: list[str] = []
    monkeypatch.setattr("app.main._start_session", lambda s: (started.append(s), True)[1])
    store.set_status(sid, "interrupted")
    response = client.post(f"/api/agent/sessions/{sid}/resume")
    assert response.status_code == 200
    assert response.json()["resumed"] is True
    assert started == [sid]


def test_a_completed_run_cannot_be_resumed(store, client, sid):
    store.set_status(sid, "done")
    assert client.post(f"/api/agent/sessions/{sid}/resume").status_code == 400


def test_resuming_an_unknown_session_is_a_404(client):
    assert client.post("/api/agent/sessions/nope/resume").status_code == 404


def test_the_trajectory_joins_steps_to_their_round_cost(store, client, sid):
    from app.audit.store import current_store

    store.append_step(sid, {"tool": "backtest", "ok": True, "duration_s": 2.5, "round": 1})
    store.append_step(sid, {"tool": "walk_forward", "ok": False, "duration_s": 1.0, "round": 2})
    ledger = current_store()
    ledger.record_llm_call(
        session_id=sid, round=1, provider="mock", model="m1",
        tokens_total=100, cost_usd=0.01, request={}, response={},
    )
    ledger.record_llm_call(
        session_id=sid, round=2, provider="mock", model="m1",
        tokens_total=50, cost_usd=0.005, request={}, response={},
    )

    body = client.get(f"/api/agent/sessions/{sid}/trajectory").json()
    assert [s["tool"] for s in body["steps"]] == ["backtest", "walk_forward"]
    assert body["steps"][0]["tokens"] == 100
    assert body["steps"][0]["cost_usd"] == pytest.approx(0.01)
    assert body["steps"][1]["tokens"] == 50
    assert body["totals"]["tokens"] == 150
    assert body["totals"]["cost_usd"] == pytest.approx(0.015)
    assert body["totals"]["tool_seconds"] == pytest.approx(3.5)
    assert [r["round"] for r in body["rounds"]] == [1, 2]


def test_the_trajectory_is_empty_but_valid_for_a_new_session(store, client, sid):
    body = client.get(f"/api/agent/sessions/{sid}/trajectory").json()
    assert body["steps"] == []
    assert body["totals"]["tokens"] == 0
