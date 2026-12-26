"""The scheduler: fire what is due, once, and record what happened.

Everything here is a property of the *timing* layer, tested synchronously (the scheduler
can run jobs inline) so a failure is deterministic rather than a flaky sleep:

* exactly one fire per slot (the CAS claim)
* a restart does not re-fire a job that is not due
* a missed window is skipped or caught up **explicitly**
* a repeated failure backs off, and a success clears the streak
* a one-shot job disables itself after firing
"""

from __future__ import annotations

import time

import pytest

from app.jobs.scheduler import (
    BACKOFF_STREAK,
    BACKOFF_MULTIPLIER,
    MISSED_GRACE_SECONDS,
    JobScheduler,
)
from app.jobs.store import JobStore
from app.jobs.cron import parse_once


@pytest.fixture
def store(tmp_path) -> JobStore:
    return JobStore(db_path=tmp_path / "axiom.db")


class Recorder:
    """A job runner that records calls and returns a scripted result."""

    def __init__(self, result: dict | None = None) -> None:
        self.calls: list[tuple[dict, str]] = []
        self.result = result or {"status": "ok", "session_id": "ses_test"}

    def __call__(self, job: dict, run_id: str) -> dict:
        self.calls.append((job, run_id))
        return dict(self.result)


def _job(store: JobStore, **kw) -> dict:
    raw = {
        "name": "Morning brief",
        "schedule_kind": "interval",
        "schedule_expr": "1h",
        "job_kind": "report",
        "payload": {"kind": "morning"},
    }
    raw.update(kw)
    return store.create(raw)


def _scheduler(store: JobStore, run: Recorder) -> JobScheduler:
    return JobScheduler(None, store=store, poll=5, run=run, synchronous=True)


def test_nothing_fires_before_the_due_time(store):
    job = _job(store)
    run = Recorder()
    sched = _scheduler(store, run)
    report = sched.tick(now=job["next_run_at"] - 1)
    assert report["started"] == []
    assert run.calls == []


def test_a_due_job_fires_once_and_gets_a_run_row(store):
    job = _job(store)
    run = Recorder()
    sched = _scheduler(store, run)
    report = sched.tick(now=job["next_run_at"] + 1)

    assert report["started"] == [job["id"]]
    assert len(run.calls) == 1
    runs = store.runs(job["id"])
    assert len(runs) == 1
    assert runs[0]["status"] == "ok"
    assert runs[0]["session_id"] == "ses_test"
    finished = store.get(job["id"])
    assert finished["last_status"] == "ok"
    assert finished["error_streak"] == 0
    assert finished["next_run_at"] > job["next_run_at"]


def test_a_second_tick_at_the_same_instant_does_not_double_fire(store):
    job = _job(store)
    run = Recorder()
    sched = _scheduler(store, run)
    now = job["next_run_at"] + 1
    sched.tick(now=now)
    sched.tick(now=now)
    assert len(run.calls) == 1


def test_a_restart_does_not_re_fire_a_job_that_already_ran(store):
    """The old scheduler's bug: 'last run' lived in memory, so every boot re-fired."""
    job = _job(store)
    run = Recorder()
    _scheduler(store, run).tick(now=job["next_run_at"] + 1)
    assert len(run.calls) == 1

    # A brand-new scheduler is what a restart produces.
    restarted = _scheduler(store, Recorder())
    assert restarted.tick(now=job["next_run_at"] + 2)["started"] == []


def test_a_missed_window_is_skipped_explicitly_when_catch_up_is_off(store):
    job = _job(store)
    run = Recorder()
    sched = _scheduler(store, run)
    now = job["next_run_at"] + MISSED_GRACE_SECONDS + 60

    report = sched.tick(now=now)
    assert report["started"] == []
    assert report["skipped"] == [job["id"]]
    assert run.calls == [], "a missed window must not run the job"
    runs = store.runs(job["id"])
    assert [r["status"] for r in runs] == ["skipped"]
    assert "catch_up is off" in runs[0]["error"]
    # ...and the cadence moved on rather than replaying every missed hour.
    assert store.get(job["id"])["next_run_at"] > now


def test_a_missed_window_runs_once_when_catch_up_is_on(store):
    job = _job(store, catch_up=True)
    run = Recorder()
    sched = _scheduler(store, run)
    now = job["next_run_at"] + MISSED_GRACE_SECONDS + 60
    report = sched.tick(now=now)
    assert report["started"] == [job["id"]]
    assert len(run.calls) == 1


def test_week_end_job_is_persisted_on_the_early_close_and_only_runs_once(store, monkeypatch):
    now = parse_once("2026-12-23T21:00:00Z")
    monkeypatch.setattr("app.jobs.store.time.time", lambda: now)
    job = _job(store, schedule_kind="market_close", schedule_expr="week_end+30m", catch_up=True,
               payload={"kind": "weekly", "editorial_draft": True})
    due = parse_once("2026-12-24T18:30:00Z")
    assert job["next_run_at"] == due
    assert job["timezone"] == "America/New_York"
    run = Recorder()
    assert _scheduler(store, run).tick(now=due + 3600)["started"] == [job["id"]]
    assert not _scheduler(store, run).tick(now=due + 3601)["started"]
    assert len(run.calls) == 1


def test_overdue_close_draft_expires_at_midnight_eastern(store, monkeypatch):
    now = parse_once("2026-11-25T21:31:00Z")
    monkeypatch.setattr("app.jobs.store.time.time", lambda: now)
    job = _job(store, schedule_kind="market_close", schedule_expr="week_end+30m", catch_up=True)
    run = Recorder()
    assert _scheduler(store, run).tick(now=parse_once("2026-11-28T05:00:00Z"))["skipped"] == [job["id"]]
    assert not run.calls
    assert "expired" in store.runs(job["id"])[0]["error"]
    assert store.get(job["id"])["next_run_at"] == parse_once("2026-12-04T21:30:00Z")


def test_repeated_failures_back_off_and_a_success_clears_the_streak(store):
    job = _job(store)
    failing = Recorder({"status": "error", "error": "provider down"})
    sched = _scheduler(store, failing)

    for _ in range(BACKOFF_STREAK):
        current = store.get(job["id"])
        sched.tick(now=current["next_run_at"] + 1)

    assert store.get(job["id"])["error_streak"] == BACKOFF_STREAK
    current = store.get(job["id"])
    now = current["next_run_at"] + 1
    nxt = sched._next_after(current, now)
    # The interval was stretched, not merely repeated: ~4h away instead of ~1h.
    assert nxt - now >= 3600 * BACKOFF_MULTIPLIER - 5
    plain = dict(current, error_streak=0)
    assert sched._next_after(plain, now) - now <= 3600 + 5

    succeeding = Recorder({"status": "ok"})
    sched_ok = _scheduler(store, succeeding)
    sched_ok.tick(now=current["next_run_at"] + 1)
    assert store.get(job["id"])["error_streak"] == 0


def test_a_failed_run_records_the_error_on_the_run(store):
    job = _job(store)
    sched = _scheduler(store, Recorder({"status": "error", "error": "429 quota"}))
    sched.tick(now=job["next_run_at"] + 1)
    runs = store.runs(job["id"])
    assert runs[0]["status"] == "error"
    assert "429" in runs[0]["error"]


def test_a_crashing_runner_is_recorded_not_lost(store):
    job = _job(store)

    def boom(_job, _run):
        raise RuntimeError("exploded")

    sched = JobScheduler(None, store=store, poll=5, run=boom, synchronous=True)
    sched.tick(now=job["next_run_at"] + 1)
    runs = store.runs(job["id"])
    assert runs[0]["status"] == "error"
    assert "exploded" in runs[0]["error"]


def test_a_one_shot_job_disables_itself(store):
    soon = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 60))
    job = _job(store, schedule_kind="once", schedule_expr=soon)
    run = Recorder()
    sched = _scheduler(store, run)
    sched.tick(now=job["next_run_at"] + 1)
    assert len(run.calls) == 1
    after = store.get(job["id"])
    assert after["enabled"] is False
    assert after["next_run_at"] == 0


def test_fire_now_runs_without_moving_the_cadence(store):
    job = _job(store)
    run = Recorder()
    sched = _scheduler(store, run)
    run_id = sched.fire_now(job["id"])
    assert len(run.calls) == 1
    assert store.get_run(run_id)["status"] == "ok"
    assert store.get(job["id"])["next_run_at"] == job["next_run_at"]


def test_a_job_already_in_flight_is_not_fired_again(store):
    job = _job(store)
    run = Recorder()
    sched = _scheduler(store, run)
    sched._inflight.add(job["id"])
    sched.tick(now=job["next_run_at"] + 1)
    assert run.calls == []


def test_disabled_jobs_are_never_due(store):
    job = _job(store)
    store.set_enabled(job["id"], False)
    run = Recorder()
    sched = _scheduler(store, run)
    assert sched.tick(now=job["next_run_at"] + 10_000)["started"] == []


def test_publishing_a_failure_event_never_breaks_the_run(store, monkeypatch):
    """The bus is best-effort; a subscriber blowing up must not lose the run row."""
    job = _job(store)

    def explode(*_a, **_k):
        raise RuntimeError("bus down")

    monkeypatch.setattr("app.core.events.bus.publish", explode)
    sched = _scheduler(store, Recorder({"status": "error", "error": "x"}))
    sched.tick(now=job["next_run_at"] + 1)
    assert store.runs(job["id"])[0]["status"] == "error"
