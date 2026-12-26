"""A failed run must be findable and explicable without opening its document.

Before P0 the reason lived only in a session `error` *event* — which is pruned with the
event log — so `GET /api/agent/sessions?status=error` did not exist at all, and the only
durable answer to "why did the 07:00 brief fail?" was a stderr traceback. These tests pin
the column, the filters, and the one status-vocabulary change (chat wrote `complete`).
"""

from __future__ import annotations

import pytest

from app.agent.store import TERMINAL_STATUSES, SessionStore


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    store = SessionStore(root=tmp_path / "sessions")
    monkeypatch.setattr("app.main.agent_store", store)
    return store


@pytest.fixture
def client(sessions):
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


def _mk(store: SessionStore, kind: str = "morning", title: str = "Brief") -> str:
    sid = store.create({"title": title, "objective": "do the thing", "kind": kind})
    store.update(sid, kind=kind)
    return sid


def test_set_status_records_the_error_and_a_timestamp(sessions):
    sid = _mk(sessions)
    sessions.set_status(sid, "error", error="LLM error: provider refused")
    summary = sessions.get_summary(sid)
    assert summary["status"] == "error"
    assert summary["last_error"] == "LLM error: provider refused"
    assert summary["last_error_at"] > 0


def test_a_successful_run_does_not_clear_the_history(sessions):
    """`set_status('done')` without an error must not erase why the last attempt failed.

    The reason is history, not state: an operator looking at yesterday's failure still
    wants it after tonight's success.
    """
    sid = _mk(sessions)
    sessions.set_status(sid, "error", error="boom")
    sessions.set_status(sid, "done")
    summary = sessions.get_summary(sid)
    assert summary["status"] == "done"
    assert summary["last_error"] == "boom"


def test_error_is_visible_without_reading_the_document(sessions):
    """`list()` reads summary columns only; the reason must be among them."""
    sid = _mk(sessions)
    sessions.set_status(sid, "error", error="provider 429")
    row = next(s for s in sessions.list() if s["id"] == sid)
    assert row["last_error"] == "provider 429"
    assert "_source" not in row  # it is a summary, not a document


def test_list_filters_by_status(sessions):
    ok = _mk(sessions, title="ok")
    bad = _mk(sessions, title="bad")
    sessions.set_status(ok, "done")
    sessions.set_status(bad, "error", error="x")
    assert [s["id"] for s in sessions.list(status="error")] == [bad]
    assert [s["id"] for s in sessions.list(status="done")] == [ok]


def test_list_filters_by_kind_and_accepts_a_set(sessions):
    morning = _mk(sessions, kind="morning", title="m")
    weekly = _mk(sessions, kind="weekly", title="w")
    chat = _mk(sessions, kind="chat", title="c")
    got = {s["id"] for s in sessions.list(kind="morning,weekly")}
    assert got == {morning, weekly}
    assert [s["id"] for s in sessions.list(kind="chat")] == [chat]


def test_combined_filters_are_an_and(sessions):
    morning_bad = _mk(sessions, kind="morning", title="mb")
    weekly_bad = _mk(sessions, kind="weekly", title="wb")
    sessions.set_status(morning_bad, "error", error="x")
    sessions.set_status(weekly_bad, "error", error="y")
    rows = sessions.list(status="error", kind="morning")
    assert [s["id"] for s in rows] == [morning_bad]


def test_a_blank_filter_is_no_filter(sessions):
    a = _mk(sessions, title="a")
    b = _mk(sessions, title="b")
    assert {s["id"] for s in sessions.list(status="", kind="")} == {a, b}
    # and a filter that matches nothing is an empty list, not everything
    assert sessions.list(status="nonexistent") == []


def test_terminal_statuses_cover_every_finished_spelling():
    assert {"done", "complete", "error", "failed", "cancelled", "interrupted"} <= TERMINAL_STATUSES


def test_the_api_exposes_the_filters_and_the_reason(client, sessions):
    sid = _mk(sessions)
    sessions.set_status(sid, "error", error="provider refused the request")
    body = client.get("/api/agent/sessions", params={"status": "error", "kind": "morning"}).json()
    assert [s["id"] for s in body["sessions"]] == [sid]
    row = body["sessions"][0]
    assert row["last_error"] == "provider refused the request"
    assert row["last_error_at"] > 0
    assert row["active_skills"] == []


def test_chat_writes_done_not_complete(sessions):
    """Two spellings of "finished" meant `TERMINAL_STATUSES` had to know both."""
    from app.agent.chat import ChatTurn, _persist_turn

    sid = _mk(sessions, kind="chat", title="Conversation")
    turn = ChatTurn(session_id=sid, reply="the answer", rounds=2, tool_calls=[])
    _persist_turn(sid, "what is up", turn, store=sessions)
    assert sessions.get_summary(sid)["status"] == "done"


def test_a_failed_chat_turn_records_last_error(sessions):
    from app.agent.chat import ChatTurn, _persist_turn

    sid = _mk(sessions, kind="chat", title="Conversation")
    turn = ChatTurn(session_id=sid, reply="", error="model unreachable", rounds=1, tool_calls=[])
    _persist_turn(sid, "hello", turn, store=sessions)
    summary = sessions.get_summary(sid)
    assert summary["status"] == "error"
    assert summary["last_error"] == "model unreachable"


def test_active_skills_round_trip(sessions):
    """P1 stores the activated skill set on the session; the column exists from v15."""
    sid = _mk(sessions)
    sessions.update(sid, active_skills=["triage-morning-brief"], skill_set_hash="abc123")
    doc = sessions.get(sid)
    assert doc["active_skills"] == ["triage-morning-brief"]
    assert doc["skill_set_hash"] == "abc123"
    assert sessions.get_summary(sid)["active_skills"] == ["triage-morning-brief"]
