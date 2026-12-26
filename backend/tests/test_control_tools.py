"""The control-plane tools, called the way the model calls them.

Every mutating tool is checked twice: **at the wrong level** it must refuse with a reason
that names the level it needs, and **at the right level** it must do the thing the operator
approved in the design (skills and jobs apply; settings and deletes propose).
"""

from __future__ import annotations

import pytest

from app.agent import store as store_mod
from app.agent.config import AgentConfig
from app.agent.tools import invoke_tool
from app.jobs.store import job_store
from app.skills.store import skill_store


@pytest.fixture(autouse=True)
def _indexed_skills():
    skill_store().refresh()


def _set_level(level: str, approval: str = "code") -> None:
    AgentConfig().update({"self_config": level, "self_config_approval": approval})


def _as_session(sid: str):
    """Run a tool inside the audit context, the way the chat and research loops do.

    The control tools read the session id from that context; calling one without it is a
    legitimate unit call (and must not crash), but a proposal needs a session to attach to.
    """
    from contextlib import contextmanager

    from app.audit.context import audit_context

    @contextmanager
    def scope():
        with audit_context(session_id=sid):
            yield

    return scope()


@pytest.fixture
def sid():
    return store_mod.session_store().create(
        {"title": "chat", "objective": "configure the desk", "kind": "chat"}
    )


# ------------------------------------------------------------------- describe --


def test_self_describe_reports_the_ladder_and_the_catalogue():
    _set_level("jobs")
    out = invoke_tool("self_describe", {})
    assert out["self_config"] == "jobs"
    assert out["may"] == {"skills": True, "jobs": True, "code": False}
    assert out["tool_count"] == 99
    assert "control" in out["tool_categories"]
    assert "alpaca_place_order" in out["mutating_tools"]
    assert out["skills"]["count"] == 3
    assert "self_config" in out["config_keys"]


def test_self_describe_at_off_says_nothing_may_change():
    _set_level("off")
    out = invoke_tool("self_describe", {})
    assert out["may"] == {"skills": False, "jobs": False, "code": False}


# --------------------------------------------------------------------- config --


def test_config_get_returns_the_allowlist_and_never_a_secret():
    out = invoke_tool("config_get", {})
    values = out["values"]
    assert "self_config" in values
    assert "max_rounds" in values
    for forbidden in ("api_key", "base_url", "provider", "alpaca_secret_key"):
        assert forbidden not in values


def test_config_set_proposes_rather_than_applying(sid):
    _set_level("jobs")
    before = AgentConfig().max_rounds()
    with _as_session(sid):
        out = invoke_tool("config_set", {"key": "max_rounds", "value": before + 4})
    assert out["ok"] is False and out["pending"] is True
    assert AgentConfig().max_rounds() == before, "a proposal must not apply itself"

    from app.agent import proposals

    assert proposals.pending_of(store_mod.session_store(), sid)["tool"] == "config_set"


def test_config_set_refuses_a_secret_outright():
    _set_level("jobs")
    out = invoke_tool("config_set", {"key": "alpaca_api_key", "value": "nope"})
    assert out["ok"] is False
    assert "not a setting the agent may change" in out["error"]
    assert not out.get("pending")


def test_config_set_refuses_an_unknown_key():
    out = invoke_tool("config_set", {"key": "provider", "value": "openai"})
    assert out["ok"] is False
    assert "not a setting" in out["error"]


# --------------------------------------------------------------------- skills --


def test_skill_create_refuses_below_the_skills_level():
    _set_level("off")
    out = invoke_tool("skill_create", {"name": "x", "description": "d", "body": "b"})
    assert out["ok"] is False
    assert "does not allow skills" in out["error"]


def test_skill_create_writes_a_usable_skill():
    _set_level("skills")
    out = invoke_tool(
        "skill_create",
        {
            "slug": "market-open-check",
            "name": "Market open check",
            "description": "Check the open before acting.",
            "body": "1. Read the quotes.\n2. Compare with the prior close.",
            "tags": ["ops"],
            "allowed_tools": ["live_quotes"],
        },
    )
    assert out["ok"] is True
    assert out["skill"]["slug"] == "market-open-check"
    assert out["skill"]["source"] == "local"
    doc = skill_store().get("market-open-check")
    assert doc["frontmatter"]["allowed_tools"] == ["live_quotes"]


def test_skill_update_changes_the_body_and_bumps_the_version():
    _set_level("skills")
    invoke_tool(
        "skill_create",
        {"slug": "tmp-skill", "name": "T", "description": "d", "body": "one"},
    )
    out = invoke_tool("skill_update", {"slug": "tmp-skill", "body": "two"})
    assert out["ok"] is True
    doc = skill_store().get("tmp-skill")
    assert "two" in doc["body"]
    assert [v["version"] for v in skill_store().versions("tmp-skill")] == [2, 1]


def test_skill_update_refuses_a_builtin_without_fork():
    _set_level("skills")
    out = invoke_tool("skill_update", {"slug": "new-strategy", "body": "mine"})
    assert out["ok"] is False
    assert "read-only" in out["error"]
    forked = invoke_tool("skill_update", {"slug": "new-strategy", "body": "mine", "fork": True})
    assert forked["ok"] is True
    assert forked["skill"]["source"] == "local"


def test_skill_delete_proposes_and_a_builtin_cannot_be_deleted(sid):
    _set_level("skills")
    invoke_tool("skill_create", {"slug": "doomed", "name": "D", "description": "d", "body": "b"})
    with _as_session(sid):
        out = invoke_tool("skill_delete", {"slug": "doomed"})
    assert out["ok"] is False and out["pending"] is True
    assert skill_store().get("doomed") is not None

    from app.agent import proposals

    assert proposals.resolve(store_mod.session_store(), sid, "approve")["ok"] is True
    assert skill_store().get("doomed") is None

    with _as_session(sid):
        builtin = invoke_tool("skill_delete", {"slug": "triage-morning-brief"})
    assert builtin["ok"] is False
    assert "disable it" in builtin["error"]


def test_distill_turns_a_run_into_a_hidden_skill():
    _set_level("skills")
    sessions = store_mod.session_store()
    run = sessions.create({"title": "AAPL momentum", "objective": "test momentum", "kind": "research"})
    sessions.update(run, report="# Findings\nMomentum works on AAPL.")
    sessions.append_step(run, {"tool": "backtest", "args": {"symbol": "AAPL"}, "ok": True})
    sessions.append_step(run, {"tool": "walk_forward", "args": {}, "ok": True})

    out = invoke_tool("skill_distill", {"session_id": run})
    assert out["ok"] is True
    assert out["discoverable"] is False
    doc = skill_store().get(out["skill"]["slug"])
    assert doc["frontmatter"]["discoverable"] is False
    assert "backtest" in doc["body"]
    assert "Momentum works" in doc["body"]
    assert "distilled" in doc["frontmatter"]["tags"]


# ----------------------------------------------------------------------- jobs --


def test_job_create_refuses_below_the_jobs_level():
    _set_level("skills")
    out = invoke_tool(
        "job_create",
        {"job_kind": "report", "report_kind": "morning", "schedule_kind": "interval",
         "schedule_expr": "24h"},
    )
    assert out["ok"] is False
    assert "does not allow jobs" in out["error"]


def test_job_create_applies_a_report_job():
    _set_level("jobs")
    out = invoke_tool(
        "job_create",
        {
            "name": "Morning brief",
            "job_kind": "report",
            "report_kind": "morning",
            "schedule_kind": "cron",
            "schedule_expr": "0 13 * * 1-5",
            "timezone": "America/New_York",
        },
    )
    assert out["ok"] is True
    assert out["job"]["schedule"] == "cron 0 13 * * 1-5 (America/New_York)"
    assert out["job"]["next_run_iso"]


def test_a_command_job_is_proposed_not_applied(sid):
    _set_level("code")
    with _as_session(sid):
        out = invoke_tool(
            "job_create",
            {"name": "watchdog", "job_kind": "command", "command": "risk_guard.check",
             "schedule_kind": "interval", "schedule_expr": "5m"},
        )
    assert out["ok"] is False and out["pending"] is True
    from app.agent import proposals

    assert proposals.pending_of(store_mod.session_store(), sid)["tool"] == "job_create"
    applied = proposals.resolve(store_mod.session_store(), sid, "approve")
    assert applied["ok"] is True
    assert applied["result"]["job"]["job_kind"] == "command"


def test_job_list_update_pause_and_delete():
    _set_level("jobs")
    created = invoke_tool(
        "job_create",
        {"name": "W", "job_kind": "report", "report_kind": "weekly",
         "schedule_kind": "interval", "schedule_expr": "7d"},
    )
    job_id = created["job"]["id"]
    listed = invoke_tool("job_list", {})
    assert listed["count"] == 1

    updated = invoke_tool("job_update", {"job_id": job_id, "schedule_expr": "3d"})
    assert updated["job"]["schedule"] == "every 3d"

    paused = invoke_tool("job_pause", {"job_id": job_id, "enabled": False})
    assert paused["job"]["enabled"] is False

    deleted = invoke_tool("job_delete", {"job_id": job_id})
    assert deleted["ok"] is True
    assert job_store().get(job_id)["deleted_at"] > 0


def test_job_run_now_starts_a_run(monkeypatch):
    from app.main import agent_scheduler

    _set_level("jobs")
    created = invoke_tool(
        "job_create",
        {"name": "R", "job_kind": "report", "report_kind": "morning",
         "schedule_kind": "interval", "schedule_expr": "24h"},
    )
    monkeypatch.setattr(agent_scheduler, "fire_now", lambda job_id: "run_x")
    out = invoke_tool("job_run_now", {"job_id": created["job"]["id"]})
    assert out["ok"] is True
    assert out["run_id"] == "run_x"


# ---------------------------------------------------------------- diagnostics --


def test_system_health_is_read_only_and_json_safe():
    out = invoke_tool("system_health", {})
    assert "jobs" in out
    assert "skills" in out
    assert "uptime_seconds" in out or "error" in out


def test_rerun_session_starts_a_run(monkeypatch):
    _set_level("jobs")
    sessions = store_mod.session_store()
    sid = sessions.create({"title": "t", "objective": "o"})
    started: list[str] = []
    monkeypatch.setattr("app.main._start_session", lambda s: (started.append(s), True)[1])
    out = invoke_tool("rerun_session", {"session_id": sid})
    assert out["ok"] is True
    assert started == [sid]


def test_rerun_session_refuses_a_busy_session(monkeypatch):
    _set_level("jobs")
    sessions = store_mod.session_store()
    sid = sessions.create({"title": "t", "objective": "o"})
    monkeypatch.setattr("app.main._start_session", lambda s: False)
    out = invoke_tool("rerun_session", {"session_id": sid})
    assert out["ok"] is False
    assert "already running" in out["error"]


def test_rerun_session_refuses_an_economy_report():
    """The bug this guards: rerunning an economy session runs the RESEARCH agent over it.

    That overwrote a finished economy report with a universe-research report — producing a
    `kind=economy` session whose body was about AAPL. An economy report has its own loop;
    the launcher starts a new one.
    """
    _set_level("jobs")
    sessions = store_mod.session_store()
    sid = sessions.create({"title": "Economy: t", "objective": "o", "kind": "economy"})
    out = invoke_tool("rerun_session", {"session_id": sid})
    assert out["ok"] is False
    assert "run_economy_report" in out["error"]


def test_rerun_session_refuses_a_chat_and_a_brief():
    _set_level("jobs")
    sessions = store_mod.session_store()
    chat = sessions.create({"title": "c", "objective": "o", "kind": "chat"})
    morning = sessions.create({"title": "m", "objective": "o", "kind": "morning"})
    for sid in (chat, morning):
        out = invoke_tool("rerun_session", {"session_id": sid})
        assert out["ok"] is False
        assert "not re-run in place" in out["error"]
