"""Starting an economy report from anywhere: the background launcher the chat needed.

Before this existed the chat had no way to start the product's economy report, so a model
asked to "run the economy simulator report" reached for the nearest tool — `rerun_session` —
which ran the *research* agent over a finished economy session and overwrote its report with
a universe-research one. The launcher fixes the cause: it files a `kind="economy"` session
before the investigation and runs the report's own loop in the background, exactly as the
Economy page's button does.
"""

from __future__ import annotations

import pytest

from app.agent import store as store_mod
from app.econ import report as econ_report


class _InlineThread:
    """Run the background body synchronously; the test asserts the outcome, not the timing."""

    def __init__(self, target=None, args=(), kwargs=None, **kw):
        self._target = target
        self._args = tuple(args or ())
        self._kwargs = dict(kwargs or {})

    def start(self):
        if self._target is not None:
            self._target(*self._args, **self._kwargs)

    def join(self, timeout=None):
        return None


@pytest.fixture(autouse=True)
def _inline(monkeypatch):
    # Patch the module's own alias, not `threading.Thread`: the global module object is shared
    # with the capability dispatcher, whose timeout wrapper needs the real Thread API.
    monkeypatch.setattr(econ_report, "_Thread", _InlineThread)


def test_start_report_files_an_economy_session_before_it_runs(monkeypatch):
    seen: dict = {}

    def fake_generate(**kwargs):
        # The session must already exist when the investigation starts: that is what makes
        # every LLM call attributable to it in the audit ledger.
        seen["session_id_at_start"] = kwargs.get("on_session")() if kwargs.get("on_session") else ""
        return econ_report.ReportResult(
            report_md="# The report\n\nBody.",
            title="Smoke",
            rounds=2,
            tool_calls=[{"tool": "get_economy_state", "args": {}, "ok": True, "summary": "ok"}],
            elapsed_ms=12.0,
        )

    monkeypatch.setattr(econ_report, "generate_report", fake_generate)
    out = econ_report.start_report({"focus": "the Canadian consumer"})

    assert out["ok"] is True
    assert out["runs_in_background"] is True
    sid = out["session_id"]
    assert seen["session_id_at_start"] == sid

    doc = store_mod.session_store().get(sid)
    assert doc["kind"] == "economy"
    assert doc["status"] == "complete"
    assert doc["report"].startswith("# The report")
    assert doc["brief"]["title"].startswith("Economy: Smoke")
    # The tool call is a step, which is what the Evidence view reads.
    assert [s["tool"] for s in doc["steps"]] == ["get_economy_state"]


def test_a_report_with_no_text_becomes_an_error_not_a_stuck_run(monkeypatch):
    """The failure mode this guards: a running session with no report and no reason."""
    monkeypatch.setattr(
        econ_report,
        "generate_report",
        lambda **kw: econ_report.ReportResult(error="no provider configured"),
    )
    out = econ_report.start_report({})
    doc = store_mod.session_store().get(out["session_id"])
    assert doc["status"] == "error"
    assert "no provider configured" in doc["last_error"]
    assert any(e["type"] == "error" for e in doc["events"])


def test_the_budget_falls_back_to_the_configured_setting(monkeypatch):
    seen: dict = {}

    def fake_generate(**kwargs):
        seen["budget"] = kwargs.get("max_tool_calls")
        return econ_report.ReportResult(report_md="# ok\n", title="t")

    monkeypatch.setattr(econ_report, "generate_report", fake_generate)
    from app.agent.config import AgentConfig

    AgentConfig().update({"econ_report_max_tool_calls": 17})
    econ_report.start_report({})
    assert seen["budget"] == 17


def test_the_agent_tool_delegates_to_the_launcher(monkeypatch):
    from app.agent import reports
    from app.agent.tools import invoke_tool

    seen: dict = {}

    def fake_start(kind, payload=None):
        seen["kind"] = kind
        seen["payload"] = dict(payload or {})
        return {
            "ok": True,
            "report_kind": kind,
            "session_kind": "economy",
            "session_id": "ses_econ",
            "status": "running",
            "runs_in_background": True,
            "where_to_watch": "Economy reports; Research",
        }

    monkeypatch.setattr(reports, "start_report", fake_start)
    out = invoke_tool("run_economy_report", {"focus": "Canada", "max_tool_calls": 12})
    assert seen["kind"] == "economy"
    assert seen["payload"] == {"focus": "Canada", "max_tool_calls": 12}
    assert out["session_id"] == "ses_econ"
