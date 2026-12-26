"""The seven P1 tools, called the way the model calls them.

The skill tools are thin; the diagnostics tools are the interesting ones, because they are
what turns "the brief failed" into a named cause and an action. They are tested against a
seeded failed session and a real (isolated) ledger.
"""

from __future__ import annotations

import json

import pytest

from app.agent import store as store_mod
from app.agent.tools import invoke_tool
from app.skills.store import skill_store


@pytest.fixture(autouse=True)
def _indexed():
    skill_store().refresh()


def test_list_skills_reports_the_library():
    out = invoke_tool("list_skills", {})
    assert out["count"] == 3
    slugs = {row["slug"] for row in out["skills"]}
    assert "triage-morning-brief" in slugs
    row = next(r for r in out["skills"] if r["slug"] == "triage-morning-brief")
    assert row["source"] == "builtin"
    assert row["discoverable"] is True
    assert "list_runs" in row["allowed_tools"]


def test_list_skills_filters_by_tag_and_source():
    assert invoke_tool("list_skills", {"tag": "ops"})["count"] == 1
    assert invoke_tool("list_skills", {"source": "local"})["count"] == 0


def test_read_skill_returns_the_procedure():
    out = invoke_tool("read_skill", {"slug": "triage-morning-brief"})
    assert out["ok"] is True
    assert "diagnose_run" in out["body"]
    assert out["preflight"] == {"ok": True, "missing": {}}


def test_read_skill_requires_a_slug():
    assert invoke_tool("read_skill", {})["ok"] is False


def test_read_skill_file_reports_a_missing_file():
    out = invoke_tool("read_skill_file", {"slug": "triage-morning-brief", "path": "nope.md"})
    assert out["ok"] is False
    assert "no such file" in out["error"]


def test_use_skill_returns_the_activation_payload():
    out = invoke_tool("use_skill", {"slug": "triage-morning-brief"})
    assert out["ok"] is True
    assert out["activate"] == "triage-morning-brief"
    assert out["body"]
    assert "list_runs" in out["allowed_tools"]


def test_use_skill_refuses_a_disabled_skill():
    skill_store().set_enabled("triage-morning-brief", False)
    out = invoke_tool("use_skill", {"slug": "triage-morning-brief"})
    assert out["ok"] is False
    assert "disabled" in out["error"]


def test_use_skill_refuses_a_missing_skill():
    out = invoke_tool("use_skill", {"slug": "ghost"})
    assert out["ok"] is False
    assert "no such skill" in out["error"]


# ---------------------------------------------------------------- diagnostics --


def _seeded_run(*, status="error", kind="morning", report="", error=""):
    store = store_mod.session_store()
    sid = store.create(
        {"title": "Morning brief", "objective": "write the brief", "kind": kind}
    )
    store.update(sid, kind=kind, report=report)
    if error:
        store.append_event(sid, "error", error)
        store.set_status(sid, status, error=error)
    else:
        store.set_status(sid, status)
    return sid


def test_list_runs_finds_the_failed_morning_brief():
    good = _seeded_run(status="done", report="all good")
    bad = _seeded_run(error="LLM error: 429 quota exceeded")
    out = invoke_tool("list_runs", {"status": "error", "kind": "morning"})
    assert out["count"] == 1
    assert out["runs"][0]["session_id"] == bad
    assert "429" in out["runs"][0]["last_error"]
    assert good not in {row["session_id"] for row in out["runs"]}


def test_diagnose_run_explains_the_failure_and_names_an_action():
    sid = _seeded_run(error="LLM error: 429 quota exceeded")
    out = invoke_tool("diagnose_run", {"session_id": sid})
    assert out["ok"] is True
    assert "429" in out["verdict"]
    assert out["causes"][0]["source"] == "session event"
    assert out["session"]["status"] == "error"
    tools = {action["tool"] for action in out["next_actions"]}
    assert tools & {"config_get", "rerun_session"}


def test_diagnose_run_can_pick_the_newest_matching_run():
    _seeded_run(status="done", report="fine")
    sid = _seeded_run(error="model returned empty content 3 times")
    out = invoke_tool("diagnose_run", {"kind": "morning", "status": "error"})
    assert out["ok"] is True
    assert out["session"]["session_id"] == sid
    assert "empty content" in out["verdict"]


def test_diagnose_run_on_a_healthy_run_says_so():
    sid = _seeded_run(status="done", report="the brief")
    out = invoke_tool("diagnose_run", {"session_id": sid})
    assert out["ok"] is True
    assert out["verdict"] == "no failure recorded"
    assert out["causes"] == []


def test_diagnose_run_reports_a_missing_session():
    out = invoke_tool("diagnose_run", {"session_id": "nope"})
    assert out["ok"] is False


def test_diagnose_run_names_the_prompt_in_force():
    sid = _seeded_run(status="error", error="boom")
    store_mod.session_store().update(sid, prompt_id="agent.system", prompt_version=7,
                           active_skills=["triage-morning-brief"], skill_set_hash="abc")
    out = invoke_tool("diagnose_run", {"session_id": sid})
    prompt = out["evidence"]["prompt"]
    assert prompt["prompt_id"] == "agent.system"
    assert prompt["prompt_version"] == 7
    assert prompt["skill_set_hash"] == "abc"
    assert prompt["active_skills"] == ["triage-morning-brief"]


def test_session_report_reads_what_a_run_produced():
    sid = _seeded_run(status="done", report="# The brief\n\nSPY looks strong.")
    out = invoke_tool("session_report", {"session_id": sid})
    assert out["ok"] is True
    assert "SPY looks strong" in out["report"]
    assert out["report_truncated"] is False
    assert out["next_offset"] is None


def test_a_long_report_is_paged_not_silently_cut():
    """18070 chars of brief, read in chunks: the caller can always reach the end."""
    body = "".join(f"line {i:05d} of the brief\n" for i in range(900))
    assert len(body) > 20_000
    sid = _seeded_run(status="done", report=body)

    first = invoke_tool("session_report", {"session_id": sid})
    assert first["report_truncated"] is True
    assert first["report_offset"] == 0
    assert first["report_chars"] == len(body)
    assert first["next_offset"] == len(first["report"])

    second = invoke_tool(
        "session_report", {"session_id": sid, "offset": first["next_offset"]}
    )
    assert second["report_offset"] == first["next_offset"]
    assert second["report_truncated"] is False
    assert second["next_offset"] is None
    # The two chunks reconstruct the whole report, byte for byte.
    assert first["report"] + second["report"] == body


def test_session_report_requires_an_id():
    assert invoke_tool("session_report", {})["ok"] is False


def test_every_diagnostic_result_is_json_serialisable():
    sid = _seeded_run(error="boom")
    for name, args in (
        ("list_runs", {}),
        ("diagnose_run", {"session_id": sid}),
        ("session_report", {"session_id": sid}),
    ):
        json.dumps(invoke_tool(name, args))  # no pandas/numpy/datetime leakage
