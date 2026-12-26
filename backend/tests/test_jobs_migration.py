"""The one-time import of legacy per-session schedules.

Two owners of a schedule is how a brief runs twice, so the old ``brief.schedule`` field is
imported into a job **once per database** and then never read for firing again.
"""

from __future__ import annotations

import pytest

from app.agent.store import SessionStore
from app.jobs import legacy
from app.jobs.store import JobStore


@pytest.fixture
def stores(tmp_path):
    return SessionStore(root=tmp_path / "sessions"), JobStore(db_path=tmp_path / "axiom.db")


def _scheduled_session(sessions: SessionStore, *, kind: str, hours: float, title="Brief") -> str:
    sid = sessions.create(
        {
            "title": title,
            "objective": "do the thing",
            "kind": kind,
            "schedule": {"enabled": True, "every_hours": hours},
        }
    )
    sessions.update(sid, kind=kind)
    return sid


def test_a_report_session_becomes_a_report_job(stores):
    sessions, jobs = stores
    _scheduled_session(sessions, kind="morning", hours=24)
    assert legacy.import_session_schedules(jobs, sessions) == 1
    [job] = jobs.list()
    assert job["job_kind"] == "report"
    assert job["payload"]["kind"] == "morning"
    assert job["schedule_kind"] == "interval"
    assert job["schedule_expr"] == "24h"
    assert job["name"].endswith("(imported)")


def test_a_research_session_becomes_a_skill_job(stores):
    sessions, jobs = stores
    _scheduled_session(sessions, kind="research", hours=6)
    assert legacy.import_session_schedules(jobs, sessions) == 1
    [job] = jobs.list()
    assert job["job_kind"] == "skill"
    assert job["payload"]["prompt"] == "do the thing"


def test_an_unscheduled_session_is_ignored(stores):
    sessions, jobs = stores
    sessions.create({"title": "ad hoc", "objective": "x"})
    assert legacy.import_session_schedules(jobs, sessions) == 0
    assert jobs.list() == []


def test_the_import_happens_exactly_once(stores):
    sessions, jobs = stores
    _scheduled_session(sessions, kind="morning", hours=24)
    assert legacy.import_session_schedules(jobs, sessions) == 1
    assert legacy.import_session_schedules(jobs, sessions) == 0
    assert len(jobs.list()) == 1


def test_a_duplicate_of_an_existing_job_is_not_created(stores):
    """The ledger can be lost (a restored database); the payload check is the backstop."""
    sessions, jobs = stores
    jobs.create(
        {
            "name": "already there",
            "schedule_kind": "interval",
            "schedule_expr": "24h",
            "job_kind": "report",
            "payload": {"kind": "morning"},
        }
    )
    _scheduled_session(sessions, kind="morning", hours=24)
    assert legacy.import_session_schedules(jobs, sessions) == 0
    assert len(jobs.list()) == 1


def test_a_bad_legacy_row_does_not_stop_the_rest(stores, monkeypatch):
    sessions, jobs = stores
    _scheduled_session(sessions, kind="morning", hours=24)
    _scheduled_session(sessions, kind="research", hours=6, title="Second")
    original = jobs.create
    calls = {"n": 0}

    def flaky(spec):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("disk full")
        return original(spec)

    monkeypatch.setattr(jobs, "create", flaky)
    assert legacy.import_session_schedules(jobs, sessions) == 1
