"""Job dispatch, one kind at a time, with the outside world replaced.

Each branch is a different way a job can fail, and all of them must become a *run row*
rather than an exception escaping into the scheduler thread.
"""

from __future__ import annotations

import pytest

from app.jobs import runner as job_runner


@pytest.fixture
def job():
    return {
        "id": "job_1",
        "name": "Morning brief",
        "job_kind": "report",
        "payload": {"kind": "morning"},
        "max_runtime_s": 60,
        "skills": [],
        "tool_allowlist": [],
    }


# ------------------------------------------------------------------- report --


def test_a_report_job_waits_for_the_session_and_reports_ok(job, monkeypatch):
    monkeypatch.setattr(
        "app.agent.reports.start_report",
        lambda kind, payload: {"ok": True, "session_id": "ses_r", "report_kind": kind},
    )
    monkeypatch.setattr(
        job_runner, "_await_session", lambda sid, timeout: {"status": "done"}
    )
    out = job_runner.run_job(job, "run_1")
    assert out["status"] == "ok"
    assert out["session_id"] == "ses_r"






def test_a_report_job_passes_the_job_owner_to_the_handler(job, monkeypatch):
    seen = {}

    def fake(kind, payload):
        seen.update(payload)
        return {"ok": False, "error": "stop after capturing"}

    monkeypatch.setattr("app.agent.reports.start_report", fake)
    job["owner_user"] = "alice"
    job_runner.run_job(job, "run_1")
    assert seen["owner_user"] == "alice"


def test_a_report_job_that_cannot_start_is_an_error(job, monkeypatch):
    monkeypatch.setattr(
        "app.agent.reports.start_report",
        lambda kind, payload: {"ok": False, "error": "unknown report"},
    )
    out = job_runner.run_job(job, "run_1")
    assert out["status"] == "error"
    assert "unknown report" in out["error"]


def test_a_report_that_ends_in_error_reports_its_reason(job, monkeypatch):
    monkeypatch.setattr(
        "app.agent.reports.start_report", lambda kind, payload: {"ok": True, "session_id": "s"}
    )
    monkeypatch.setattr(
        job_runner,
        "_await_session",
        lambda sid, timeout: {"status": "error", "last_error": "429 quota"},
    )
    out = job_runner.run_job(job, "run_1")
    assert out["status"] == "error"
    assert "429" in out["error"]


def test_a_report_that_never_finishes_is_a_timeout(job, monkeypatch):
    monkeypatch.setattr(
        "app.agent.reports.start_report", lambda kind, payload: {"ok": True, "session_id": "s"}
    )
    monkeypatch.setattr(job_runner, "_await_session", lambda sid, timeout: {"status": "timeout"})
    out = job_runner.run_job(job, "run_1")
    assert out["status"] == "timeout"


def test_a_report_job_without_a_stored_limit_gets_the_90_minute_budget(monkeypatch):
    seen = {}

    def await_(sid, timeout):
        seen["timeout"] = timeout
        return {"status": "done"}

    monkeypatch.setattr(
        "app.agent.reports.start_report",
        lambda kind, payload: {"ok": True, "session_id": "s"},
    )
    monkeypatch.setattr(job_runner, "_await_session", await_)
    out = job_runner.run_job(
        {"id": "j", "job_kind": "report", "payload": {"kind": "desk"}}, "run_1"
    )
    assert out["status"] == "ok"
    assert seen["timeout"] == 5400


def test_the_job_spec_gives_reports_90_minutes_and_maintenance_30():
    from app.jobs import schemas

    report = schemas.build(
        {"name": "desk", "job_kind": "report", "payload": {"kind": "desk"}}
    )
    maintenance = schemas.build(
        {"name": "funnel", "job_kind": "maintenance", "payload": {"task": "funnel"}}
    )
    assert report.max_runtime_s == 5400
    assert maintenance.max_runtime_s == 1800


def test_a_stock_report_job_needs_a_symbol():
    from app.jobs import schemas

    with pytest.raises(schemas.JobError, match="symbol"):
        schemas.build(
            {"name": "stock", "job_kind": "report", "payload": {"kind": "stock"}}
        )


# --------------------------------------------------------------- maintenance --


def test_a_successful_maintenance_task_is_ok(monkeypatch):
    monkeypatch.setattr(
        "app.jobs.maintenance.run", lambda task, payload=None: {"ok": True, "task": task}
    )
    out = job_runner.run_job(
        {"id": "j", "job_kind": "maintenance", "payload": {"task": "funnel"}}, "r"
    )
    assert out["status"] == "ok"


def test_a_market_closed_maintenance_task_is_skipped(monkeypatch):
    monkeypatch.setattr(
        "app.jobs.maintenance.run",
        lambda task, payload=None: {"ok": False, "note": "market closed"},
    )
    out = job_runner.run_job(
        {"id": "j", "job_kind": "maintenance", "payload": {"task": "guard"}}, "r"
    )
    assert out["status"] == "skipped"


def test_a_failed_maintenance_task_keeps_its_error(monkeypatch):
    monkeypatch.setattr(
        "app.jobs.maintenance.run",
        lambda task, payload=None: {"ok": False, "error": "KeyError: household_nav"},
    )
    out = job_runner.run_job(
        {"id": "j", "job_kind": "maintenance", "payload": {"task": "eod_snapshot"}}, "r"
    )
    assert out["status"] == "error"
    assert "household_nav" in out["error"]


def test_refresh_bars_partial_is_ok_and_all_failed_is_error(monkeypatch):
    from app.jobs import maintenance

    class FakeFetcher:
        def __init__(self, rows):
            self.rows = rows

        def update_all(self, symbols, force=False):
            return self.rows

    monkeypatch.setattr(
        "app.main.fetcher", FakeFetcher({"SPY": {"ok": True}, "BAD": {"ok": False}})
    )
    monkeypatch.setattr("app.swing_universe.symbols", lambda: ["SPY", "BAD"])
    partial = maintenance.refresh_bars(limit=2)
    assert partial["ok"] is True
    assert "BAD" in partial["note"]

    monkeypatch.setattr("app.main.fetcher", FakeFetcher({"SPY": {"ok": False}}))
    failed = maintenance.refresh_bars(limit=1)
    assert failed["ok"] is False
    assert "all 1" in failed["error"]


def test_scheduled_bar_refresh_uses_the_desk_universe_and_honors_watchlists(monkeypatch):
    from app.jobs import maintenance
    from app.swing_universe import desk_symbols

    requests = []

    def update_all(symbols, force=False):
        requests.append(symbols)
        return {symbol: {"ok": True} for symbol in symbols}

    monkeypatch.setattr("app.main.fetcher.update_all", update_all)
    assert maintenance.run("refresh_bars")["ok"]
    assert requests[-1] == list(dict.fromkeys([*desk_symbols(), "SPY", "^VIX", "CADUSD=X"]))
    assert maintenance.run("refresh_bars", payload={"watchlist": ["msft"], "limit": 1})["ok"]
    assert requests[-1] == ["MSFT", "SPY", "^VIX", "CADUSD=X"]


def test_eod_snapshot_reads_the_household_nav_from_the_snapshot(monkeypatch):
    from app.jobs import maintenance

    monkeypatch.setattr(
        "app.portfolio.context.broker_context",
        lambda mode: {"equity": 100_000.0, "configured": True, "client": object()},
    )
    monkeypatch.setattr("app.portfolio.context.resolve_mode", lambda policy: "paper")
    monkeypatch.setattr(
        "app.portfolio.ledger.ledger_store", lambda: type("L", (), {"list": lambda self, **k: []})()
    )
    monkeypatch.setattr(
        "app.portfolio.nav.nav_for_sizing",
        lambda rows, **kwargs: {
            "risk_nav": 100_000.0,
            "tradable_equity": 100_000.0,
            "snapshot": {"household_nav": 100_000.0, "by_bucket": {}},
        },
    )
    monkeypatch.setattr("app.portfolio.navhistory.drawdown_pct", lambda owner, nav: 3.0)
    recorded = []
    monkeypatch.setattr(
        "app.portfolio.navhistory.record",
        lambda *args, **kwargs: recorded.append((args, kwargs)),
    )
    monkeypatch.setattr("app.portfolio.policy.load", lambda owner: {})

    out = maintenance.eod_snapshot()
    assert out["ok"] is True
    assert out["nav"] == 100_000.0
    assert out["drawdown_pct"] == 3.0
    assert recorded


def test_the_job_health_migration_raises_report_limits_and_fixes_false_errors():
    import sqlite3

    from app.core import db

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE cron_jobs (id TEXT PRIMARY KEY, job_kind TEXT, payload TEXT, "
        "max_runtime_s INTEGER, last_status TEXT, error_streak INTEGER)"
    )
    conn.execute(
        "CREATE TABLE cron_runs (job_id TEXT, seq INTEGER, status TEXT, error TEXT, doc TEXT)"
    )
    conn.executemany(
        "INSERT INTO cron_jobs VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("r1", "report", '{"kind":"desk"}', 1800, "ok", 0),
            ("g1", "maintenance", '{"task":"guard"}', 1800, "error", 63),
            ("b1", "maintenance", '{"task":"refresh_bars"}', 1800, "error", 3),
        ],
    )
    conn.executemany(
        "INSERT INTO cron_runs VALUES (?, ?, ?, ?, ?)",
        [
            ("g1", 1, "error", "", '{"note":"market closed"}'),
            ("g1", 2, "error", "", "{}"),
            ("b1", 1, "error", "", "{}"),
        ],
    )
    db._migration_v31_job_health(conn)
    jobs = {
        row[0]: row
        for row in conn.execute(
            "SELECT id, max_runtime_s, last_status, error_streak FROM cron_jobs"
        )
    }
    assert jobs["r1"][1] == 5400
    assert jobs["g1"][2:] == ("ok", 0)
    assert jobs["b1"][2] == "error"  # a refresh-bars failure is real
    g_statuses = [
        r[0]
        for r in conn.execute(
            "SELECT status FROM cron_runs WHERE job_id = 'g1' ORDER BY seq"
        )
    ]
    assert g_statuses == ["skipped", "ok"]
    b_statuses = [
        r[0]
        for r in conn.execute(
            "SELECT status FROM cron_runs WHERE job_id = 'b1' ORDER BY seq"
        )
    ]
    assert b_statuses == ["error"]


# -------------------------------------------------------------------- skill --


def test_a_skill_job_creates_a_job_session_with_its_skills(monkeypatch):
    created: dict = {}

    class FakeSessionStore:
        def create(self, brief):
            created.update(brief)
            return "ses_job"

        def append_event(self, *a, **k):
            pass

        def update(self, sid, **fields):
            created.update(fields)

    monkeypatch.setattr("app.agent.store.session_store", lambda: FakeSessionStore())
    monkeypatch.setattr("app.agent.runner.run_agent", lambda cfg, store, sid: {"status": "done"})

    job = {
        "id": "job_2",
        "name": "Triage",
        "job_kind": "skill",
        "payload": {"prompt": "triage the brief"},
        "skills": ["triage-morning-brief"],
        "tool_allowlist": ["list_runs"],
        "max_runtime_s": 60,
    }
    out = job_runner.run_job(job, "run_2")
    assert out["status"] == "ok"
    assert out["session_id"] == "ses_job"
    assert created["kind"] == "job"
    assert created["objective"] == "triage the brief"
    assert created["active_skills"] == ["triage-morning-brief"]
    assert created["tool_allowlist"] == ["list_runs"]
    # A job's schedule belongs to the job; the session must not carry one, or the legacy
    # code path would have a second owner of the cadence.
    assert "schedule" not in created


def test_a_failing_skill_run_reports_the_agent_error(monkeypatch):
    class FakeSessionStore:
        def create(self, brief):
            return "ses_job"

        def append_event(self, *a, **k):
            pass

        def update(self, sid, **fields):
            pass

    monkeypatch.setattr("app.agent.store.session_store", lambda: FakeSessionStore())
    monkeypatch.setattr(
        "app.agent.runner.run_agent",
        lambda cfg, store, sid: {"status": "error", "error": "budget exceeded"},
    )
    job = {"id": "j", "job_kind": "skill", "payload": {"prompt": "x"}, "max_runtime_s": 60}
    out = job_runner.run_job(job, "r")
    assert out["status"] == "error"
    assert "budget" in out["error"]


# --------------------------------------------------------------------- plan --


def test_a_plan_job_executes_the_dag(monkeypatch):
    class FakeDagStore:
        def get_plan(self, pid):
            return {"plan_id": pid, "plan": {"tasks": []}}

    monkeypatch.setattr("app.agent.plan_executor.dag_store", lambda: FakeDagStore())
    monkeypatch.setattr("app.agent.plan_executor.execute_plan", lambda *a, **k: {"status": "done"})
    monkeypatch.setattr(
        "app.agent.plan_schema.PlanSpec.from_dict", classmethod(lambda cls, d: object())
    )
    job = {"id": "j", "job_kind": "plan", "payload": {"plan_id": "dag_1"}, "max_runtime_s": 60}
    out = job_runner.run_job(job, "r")
    assert out["status"] == "ok"
    assert "dag_run_id" in out["note"]


def test_a_missing_plan_is_an_error(monkeypatch):
    class FakeDagStore:
        def get_plan(self, pid):
            return None

    monkeypatch.setattr("app.agent.plan_executor.dag_store", lambda: FakeDagStore())
    job = {"id": "j", "job_kind": "plan", "payload": {"plan_id": "nope"}, "max_runtime_s": 60}
    assert job_runner.run_job(job, "r")["status"] == "error"


# ------------------------------------------------------------------ command --


def test_a_command_job_runs_plugin_code_without_a_model(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "app.ext.loader.invoke_command",
        lambda name, payload: calls.append((name, payload)) or {"ok": True},
    )
    job = {"id": "j", "job_kind": "command", "payload": {"command": "risk_guard.check"}}
    out = job_runner.run_job(job, "r")
    assert out["status"] == "ok"
    assert calls == [("risk_guard.check", {})]


def test_a_denied_command_is_an_error(monkeypatch):
    monkeypatch.setattr(
        "app.ext.loader.invoke_command", lambda name, payload: {"denied": True}
    )
    job = {"id": "j", "job_kind": "command", "payload": {"command": "x.y"}}
    out = job_runner.run_job(job, "r")
    assert out["status"] == "error"
    assert "permission denied" in out["error"]


# --------------------------------------------------------------- robustness --


def test_an_unknown_job_kind_is_a_recorded_error():
    job = {"id": "j", "job_kind": "teleport", "payload": {}}
    out = job_runner.run_job(job, "r")
    assert out["status"] == "error"
    assert "teleport" in out["error"]


def test_any_exception_becomes_a_result(job, monkeypatch):
    def boom(kind, payload):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr("app.agent.reports.start_report", boom)
    out = job_runner.run_job(job, "r")
    assert out["status"] == "error"
    assert "provider exploded" in out["error"]
