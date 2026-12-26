"""Proposals: a change the agent describes, a human applies.

The property that matters is **fidelity**: what the operator approved is exactly what was
applied. A proposal that is re-derived at approval time can drift from the diff that was
shown, which is how an approval becomes theatre.
"""

from __future__ import annotations

import pytest

from app.agent import proposals
from app.agent.store import SessionStore


@pytest.fixture
def store(tmp_path) -> SessionStore:
    return SessionStore(root=tmp_path / "sessions")


@pytest.fixture
def sid(store) -> str:
    return store.create({"title": "chat", "objective": "configure something", "kind": "chat"})


@pytest.fixture
def applied(monkeypatch):
    """Register a test applier that records what it was asked to apply."""
    calls: list[dict] = []

    def applier(args):
        calls.append(dict(args))
        return {"applied": dict(args)}

    proposals.register_applier("test_tool", applier)
    return calls


def test_propose_records_pending_and_applies_nothing(store, sid, applied):
    out = proposals.propose(
        store, sid, tool="test_tool", args={"x": 1}, summary="set x to 1"
    )
    assert out["ok"] is False
    assert out["pending"] is True
    assert "approve" in out["proposal"]["how_to_approve"]
    assert applied == []  # nothing happened yet
    pending = proposals.pending_of(store, sid)
    assert pending["tool"] == "test_tool"
    assert pending["args"] == {"x": 1}
    assert pending["status"] == "pending"


def test_approval_applies_the_exact_arguments(store, sid, applied):
    proposals.propose(store, sid, tool="test_tool", args={"x": 1, "y": ["a"]}, summary="s")
    result = proposals.resolve(store, sid, "approve", actor="admin")
    assert result["ok"] is True
    assert applied == [{"x": 1, "y": ["a"]}]
    assert result["result"] == {"applied": {"x": 1, "y": ["a"]}}
    assert proposals.pending_of(store, sid) is None
    doc = store.get(sid)
    assert doc["last_proposal"]["status"] == "applied"
    assert doc["last_proposal"]["applied_by"] == "admin"


def test_rejection_applies_nothing(store, sid, applied):
    proposals.propose(store, sid, tool="test_tool", args={"x": 1}, summary="s")
    result = proposals.resolve(store, sid, "reject")
    assert result["ok"] is True
    assert result["decision"] == "rejected"
    assert applied == []
    assert proposals.pending_of(store, sid) is None


def test_an_unknown_applier_is_refused(store, sid):
    proposals.propose(store, sid, tool="no_such_tool", args={}, summary="s")
    result = proposals.resolve(store, sid, "approve")
    assert result["ok"] is False
    assert "no applier" in result["error"]
    # The proposal stays pending, so it can be retried after the applier ships.
    assert proposals.pending_of(store, sid) is not None


def test_resolving_with_no_proposal_is_refused(store, sid):
    assert proposals.resolve(store, sid, "approve")["ok"] is False


def test_an_unknown_verdict_is_refused(store, sid, applied):
    proposals.propose(store, sid, tool="test_tool", args={}, summary="s")
    assert proposals.resolve(store, sid, "maybe")["ok"] is False


def test_an_applier_failure_is_reported_and_marked(store, sid, monkeypatch):
    def boom(args):
        raise RuntimeError("disk full")

    proposals.register_applier("test_boom", boom)
    proposals.propose(store, sid, tool="test_boom", args={}, summary="s")
    result = proposals.resolve(store, sid, "approve")
    assert result["ok"] is False
    assert "disk full" in result["error"]
    assert store.get(sid)["last_proposal"]["status"] == "failed"


def test_a_hitl_pending_is_not_mistaken_for_a_proposal(store, sid):
    """The runner's gate writes `{name, args, reason}`; that must still be resumable."""
    store.update(sid, pending={"name": "monte_carlo", "args": {}, "reason": "big"})
    assert proposals.pending_of(store, sid) is None
    assert proposals.resolve(store, sid, "approve")["ok"] is False
