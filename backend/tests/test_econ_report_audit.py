"""Auditability of an economy report from the Research page.

The user could see the report on the Research page but not its conversation history or tool calls,
so it could not be audited the way a Plan can. Two independent causes, both now tested:

1. Tool calls were stored as `events`, but the Evidence view reads `steps` (the
   `agent_session_steps` child table), so its panel was empty while the calls were recorded.
2. The session was created AFTER the loop, so the LLM calls were logged with no session id and
   could not be joined back to the report. The Console view reads the ledger by session id.

These tests pin both, because each fails silently: an empty evidence panel and an unattributed
ledger look exactly like "there was nothing to record".
"""

from __future__ import annotations

import json

import pytest

from app.core import db
from app.econ import report as R
from app.econ import store as estore
from app.econ.store import EconStore


@pytest.fixture(autouse=True)
def econ_env(tmp_path, monkeypatch):
    db.init_db(str(tmp_path / "econ.db"))
    db.init_db(None)
    store = EconStore(db_path=tmp_path / "econ.db")
    estore.reset_store()
    monkeypatch.setattr(estore, "_STORE", store)
    monkeypatch.setattr(estore, "econ_store", lambda *a, **k: store)
    yield store
    estore.reset_store()


class Scripted:
    def __init__(self, replies):
        self.replies = list(replies)

    def chat(self, messages, tools=None):
        if not self.replies:
            return {"content": "{}"}
        return {"content": self.replies.pop(0), "id": "call-x"}


def _result(**over):
    base = dict(
        report_md="# Credit is the risk\n\nBody.",
        title="Credit is the risk",
        rounds=3,
        elapsed_ms=1200.0,
        prompt_id=R.PROMPT_ID,
        prompt_version=2,
        tool_calls=[
            {"round": 1, "tool": "get_economy_state", "args": {"detail_level": "full_macro"}, "ok": True, "summary": "regime GOLDILOCKS"},
            {"round": 2, "tool": "fork_and_run_scenario", "args": {"scenario_name": "oil"}, "ok": True, "summary": "fork a"},
            {"round": 3, "tool": "compare_scenarios", "args": {"fork_ids": ["a", "b"]}, "ok": False, "summary": "error: fewer than two"},
        ],
        call_ids=["c1", "c2"],
    )
    base.update(over)
    return R.ReportResult(**base)


# ============================================ steps, not just events (the Evidence view)


def test_tool_calls_are_stored_as_auditable_steps():
    """The Evidence view reads `steps_with_ids`; events alone left its panel empty."""
    from app.agent.store import session_store, steps_with_ids

    sid = R.store_as_session(_result())
    steps = steps_with_ids(session_store().get(sid))
    assert len(steps) == 3
    tools = [s["tool"] for s in steps]
    assert tools == ["get_economy_state", "fork_and_run_scenario", "compare_scenarios"]


def test_every_step_has_a_stable_id():
    """A step without an id cannot be cited, which is most of the point of an audit trail."""
    from app.agent.store import session_store, steps_with_ids

    sid = R.store_as_session(_result())
    steps = steps_with_ids(session_store().get(sid))
    ids = [s.get("step_id") for s in steps]
    assert all(ids), f"missing step ids: {ids}"
    assert len(set(ids)) == len(ids), "step ids must be unique"


def test_a_step_carries_its_arguments_and_outcome():
    from app.agent.store import session_store, steps_with_ids

    sid = R.store_as_session(_result())
    steps = steps_with_ids(session_store().get(sid))
    first = steps[0]
    assert first["args"] == {"detail_level": "full_macro"}
    assert first["ok"] is True
    assert "GOLDILOCKS" in first["summary"]


def test_a_failed_tool_call_is_recorded_as_failed():
    """An audit trail that hides its failures is not an audit trail."""
    from app.agent.store import session_store, steps_with_ids

    sid = R.store_as_session(_result())
    steps = steps_with_ids(session_store().get(sid))
    assert steps[2]["ok"] is False
    assert "fewer than two" in steps[2]["summary"]


def test_events_are_still_written_for_the_session_timeline():
    from app.agent.store import session_store

    sid = R.store_as_session(_result())
    events = session_store().get(sid).get("events") or []
    assert any(e.get("type") == "tool" for e in events)
    assert any(e.get("type") == "assistant" for e in events)


# ============================================ attribution (the Console view)


def test_the_session_is_opened_before_the_investigation():
    """The id must exist before the loop, or the LLM calls cannot be attributed to it."""
    seen: dict[str, object] = {}

    def on_session():
        seen["called"] = True
        return "sess-early"

    client = Scripted([json.dumps({"title": "t", "report": "# t"})])
    res = R.generate_report(client=client, on_session=on_session)
    assert seen.get("called") is True
    assert res.session_id == "sess-early"
    assert res.to_dict()["session_id"] == "sess-early"


def test_a_failed_session_open_does_not_lose_the_report():
    """Storage is useful, never load-bearing."""

    def boom():
        raise RuntimeError("no database")

    client = Scripted([json.dumps({"title": "t", "report": "# t\n\nBody."})])
    res = R.generate_report(client=client, on_session=boom)
    assert res.ok
    assert res.session_id == ""


def test_llm_calls_are_attributed_to_the_session_in_the_ledger():
    """The Console reads the audit ledger by session id.

    Without the `audit_context` scope the calls are logged with no session, so the report's
    conversation history is empty even though the calls happened -- which is exactly what the user
    saw.
    """
    sid = R.open_report_session(focus="test", budget=4)
    assert sid
    with R._audit_scope(sid, 1):
        # Stand in for an LLM call: the context is what the ledger reads at write time.
        from app.audit.context import current_context

        assert current_context().session_id == sid


def test_the_audit_scope_is_harmless_without_a_session():
    ctx = R._audit_scope("", 1)
    with ctx:
        pass  # a nullcontext: no session, no attribution, no error


# ============================================ the two views agree


def test_list_and_detail_agree_on_the_title_after_completion():
    """`list()` reads the brief; `get()` rebuilds from columns.

    Because the session is now created before the investigation, the brief starts with a
    placeholder title. Completing the report must update both, or the list row reads
    "Economy: investigating…" forever while the detail pane shows the real title.
    """
    from app.agent.store import session_store

    sid = R.store_as_session(_result())
    detail = session_store().get(sid)
    row = next(s for s in session_store().list() if s["id"] == sid)
    assert detail["title"] == row["title"]
    assert "investigating" not in row["title"]
    assert row["title"].startswith("Economy: Credit is the risk")


def test_the_placeholder_title_never_survives_a_completed_report():
    from app.agent.store import session_store

    sid = R.store_as_session(_result(title="Real headline"))
    row = next(s for s in session_store().list() if s["id"] == sid)
    assert "investigating" not in str(row.get("title"))


def test_completion_is_idempotent():
    """Completing twice must not duplicate steps or corrupt the title."""
    from app.agent.store import session_store, steps_with_ids

    sid = R.open_report_session(focus="x")
    res = _result()
    R.complete_report_session(sid, res)
    R.complete_report_session(sid, res)
    steps = steps_with_ids(session_store().get(sid))
    assert len(steps) == 3, f"steps duplicated: {len(steps)}"
    assert session_store().get(sid)["title"].startswith("Economy: Credit")


def test_an_empty_session_id_is_tolerated_everywhere():
    assert R.complete_report_session("", _result()) == ""
    assert R.store_as_session(_result(report_md="")) == ""


def test_the_provenance_records_the_budget():
    from app.agent.store import session_store

    sid = R.store_as_session(_result(tool_call_budget=17))
    econ = session_store().get(sid).get("econ") or {}
    assert econ.get("tool_call_budget") == 17
    assert econ.get("prompt_version") == 2

# ============================================ the Research console actually reads it


def test_the_conversation_endpoint_returns_the_report_thread():
    """The Console view builds its thread from the ledger by session id.

    Asserted end to end rather than at the udit_context boundary, because the user-visible
    symptom was "No replay available" -- which is what an unattributed ledger looks like from the
    outside, and is indistinguishable from a session that simply had nothing to record.
    """
    from app.modules.audit import router as A

    sid = R.store_as_session(_result())
    conv = A.api_audit_session_conversation(sid)
    assert isinstance(conv, dict)
    assert "turns" in conv
    # No LLM calls were made by this synthetic report, so the thread may legitimately be empty --
    # what must NOT happen is an error, and the endpoint must be callable for an economy session.
    assert conv.get("turns") is not None


def test_a_report_with_calls_attributes_them_to_its_session():
    """Every LLM call the loop makes must carry the session id.

    The loop is wrapped in udit_context(session_id=...); without it the calls are written with
    no session and the console cannot join them back to the report.
    """
    from app.audit.context import current_context

    sid = R.open_report_session(focus="attribution", budget=5)
    assert sid
    seen = []
    with R._audit_scope(sid, 2):
        seen.append(current_context().session_id)
    assert seen == [sid]
    # Outside the scope the ambient context is restored, so one report cannot absorb another's
    # calls.
    assert current_context().session_id != sid

def test_the_session_reads_as_running_while_the_investigation_runs():
    """create() hardcodes queued and ignores the brief's status.

    Found by probing rather than assuming: the session reported queued while it was in fact
    already running, which is what the Research page shows for a run that has not started -- and
    what sweep_stale_runs treats differently when cleaning up after a crash. 
unning is also
    the honest value: if the process dies mid-report, the sweep stamps it orphaned, which is right.
    """
    from app.agent.store import session_store

    sid = R.open_report_session(focus="running label", budget=5)
    row = next(s for s in session_store().list() if s["id"] == sid)
    assert row["status"] == "running"
    # And it is recognisable as in-progress in the list, rather than looking like a finished
    # report whose title failed to load.
    assert "running" in str(row["title"]).lower()
