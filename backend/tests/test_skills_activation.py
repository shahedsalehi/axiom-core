"""Activation: what the model may call while a procedure is in force.

Activation is the one place where a skill can change the agent's capability surface, so it
is tested as policy rather than as plumbing: the always-available set survives, an
allowlist narrows, a skill without one narrows nothing, and activation is idempotent.
"""

from __future__ import annotations

import pytest

from app.skills import activation
from app.skills.store import SkillStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    s = SkillStore(user_dir=tmp_path / "user", db_path=tmp_path / "axiom.db")
    monkeypatch.setattr("app.skills.store._STORE", s)
    s.refresh()
    return s


def test_resolve_returns_the_procedure_for_a_builtin(store):
    payload = activation.resolve("triage-morning-brief")
    assert payload["ok"] is True
    assert payload["body"]
    assert "list_runs" in payload["allowed_tools"]


def test_resolve_names_the_missing_skill(store):
    payload = activation.resolve("not-a-skill")
    assert payload["ok"] is False
    assert "no such skill" in payload["error"]


def test_resolve_refuses_a_disabled_skill(store):
    store.set_enabled("triage-morning-brief", False)
    payload = activation.resolve("triage-morning-brief")
    assert payload["ok"] is False
    assert "disabled" in payload["error"]


def test_resolve_refuses_unmet_requirements(store, monkeypatch):
    monkeypatch.delenv("AXIOM_TEST_REQ_KEY", raising=False)
    store.create(
        "needs-key",
        "---\nname: N\ndescription: d\nrequires:\n  env: [AXIOM_TEST_REQ_KEY]\n---\nx\n",
    )
    payload = activation.resolve("needs-key")
    assert payload["ok"] is False
    assert payload["missing"] == {"env": ["AXIOM_TEST_REQ_KEY"]}
    assert "AXIOM_TEST_REQ_KEY" in payload["error"]


def test_add_narrows_only_when_the_skill_declares_tools(store):
    plain = activation.resolve("morning-brief-review")
    plain["allowed_tools"] = []
    active: list[str] = []
    allow: set[str] = set()
    assert activation.add(active, allow, plain) is False
    assert active == ["morning-brief-review"]
    assert allow == set()


def test_add_folds_the_allowlist_in_and_is_idempotent(store):
    payload = activation.resolve("triage-morning-brief")
    active: list[str] = []
    allow: set[str] = set()
    assert activation.add(active, allow, payload) is True
    first = set(allow)
    assert first == set(payload["allowed_tools"])
    assert activation.add(active, allow, payload) is False
    assert allow == first
    assert active == ["triage-morning-brief"]


def test_tools_narrows_but_always_keeps_the_skill_tools(store):
    payload = activation.resolve("triage-morning-brief")
    active: list[str] = []
    allow: set[str] = set()
    activation.add(active, allow, payload)
    names = {s["name"] for s in activation.tools(allow, narrowed=True)}
    assert names == set(payload["allowed_tools"]) | activation.ALWAYS
    # Progressive disclosure survives: reading a reference file is still possible.
    assert {"read_skill", "read_skill_file"} <= names
    # and the market tools the skill did not list are gone
    assert "backtest" not in names


def test_tools_returns_the_full_registry_when_nothing_narrowed(store):
    full = {s["name"] for s in activation.tools(set(), narrowed=False)}
    assert "backtest" in full
    assert "use_skill" in full


def test_notice_names_the_skill_and_the_tools(store):
    payload = activation.resolve("triage-morning-brief")
    text = activation.notice("triage-morning-brief", set(payload["allowed_tools"]))
    assert "triage-morning-brief" in text
    assert "list_runs" in text
    assert "do not report a number" in text


def test_persist_stamps_the_session(store):
    from app.agent.store import SessionStore

    sessions = SessionStore(root=store.user_dir.parent / "sessions")
    sid = sessions.create({"title": "t"})
    activation.persist(sessions, sid, ["triage-morning-brief"])
    doc = sessions.get(sid)
    assert doc["active_skills"] == ["triage-morning-brief"]
    assert doc["skill_set_hash"]
    assert any(e.get("type") == "skill" for e in doc["events"])


def test_persist_is_best_effort(store):
    """Storage trouble must never fail an activation that already worked."""
    class Broken:
        def update(self, *a, **k):
            raise RuntimeError("db down")

        def append_event(self, *a, **k):
            raise RuntimeError("db down")

    activation.persist(Broken(), "sid", ["x"])  # no exception
