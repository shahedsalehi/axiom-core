"""The job store: a cadence that survives a restart, and a history that cannot be edited.

The two properties that matter most are tested as races, not as happy paths:

* the CAS claim must let exactly one of two concurrent ticks fire a job;
* `finish_run` must update the run AND the job's streak together, or the scheduler backs
  off for no reason.
"""

from __future__ import annotations

import pytest

from app.jobs.schemas import JobError
from app.jobs.store import JobStore


@pytest.fixture
def store(tmp_path) -> JobStore:
    return JobStore(db_path=tmp_path / "axiom.db")


def _job(store: JobStore, **kw) -> dict:
    raw = {
        "name": "Morning brief",
        "schedule_kind": "interval",
        "schedule_expr": "6h",
        "job_kind": "report",
        "payload": {"kind": "morning"},
    }
    raw.update(kw)
    return store.create(raw)


def test_create_computes_a_future_next_run(store):
    job = _job(store)
    assert job["id"].startswith("job_")
    assert job["next_run_at"] > 0
    assert job["next_run_iso"]
    assert job["schedule_label"] == "every 6h"
    assert job["payload"] == {"kind": "morning", "run": True}
    assert job["enabled"] is True


def test_create_validates_through_the_schema_layer(store):
    with pytest.raises(JobError, match="payload.kind"):
        _job(store, payload={})
    with pytest.raises(JobError, match="schedule"):
        _job(store, schedule_kind="soon")
    with pytest.raises(JobError, match="report kind"):
        _job(store, payload={"kind": "hourly"})


def test_get_and_list_ordering_is_soonest_first(store):
    a = _job(store, name="A", schedule_expr="1h")
    b = _job(store, name="B", schedule_expr="12h")
    listed = [j["id"] for j in store.list()]
    assert listed.index(a["id"]) < listed.index(b["id"])


def test_list_can_hide_disabled_jobs(store):
    on = _job(store, name="on")
    off = _job(store, name="off", enabled=False)
    assert {j["id"] for j in store.list(include_disabled=False)} == {on["id"]}
    assert on["id"] in {j["id"] for j in store.list()}
    assert off["next_run_at"] == 0  # a disabled job is not due


def test_update_reschedules_from_now_when_the_cadence_changes(store):
    job = _job(store, schedule_expr="1h")
    before = job["next_run_at"]
    updated = store.update(job["id"], {"schedule_expr": "12h"})
    assert updated["schedule_expr"] == "12h"
    assert updated["next_run_at"] > before


def test_update_without_a_schedule_change_keeps_the_next_run(store):
    job = _job(store)
    updated = store.update(job["id"], {"name": "Renamed"})
    assert updated["name"] == "Renamed"
    assert updated["next_run_at"] == job["next_run_at"]


def test_pause_clears_the_next_run_and_resume_sets_it(store):
    job = _job(store)
    paused = store.set_enabled(job["id"], False)
    assert paused["enabled"] is False
    assert paused["next_run_at"] == 0
    resumed = store.set_enabled(job["id"], True)
    assert resumed["enabled"] is True
    assert resumed["next_run_at"] > 0


def test_delete_is_soft_and_keeps_the_history(store):
    job = _job(store)
    run_id = store.start_run(job["id"])
    store.finish_run(run_id, "ok")
    result = store.delete(job["id"])
    assert result["deleted"] == job["id"]
    gone = store.get(job["id"])
    assert gone["enabled"] is False
    assert gone["deleted_at"] > 0
    assert gone["next_run_at"] == 0
    # The history survives, which is the point of a soft delete.
    assert [r["id"] for r in store.runs(job["id"])] == [run_id]
    assert job["id"] not in {j["id"] for j in store.list()}
    with pytest.raises(JobError):
        store.delete(job["id"])


def test_due_only_returns_enabled_jobs_whose_time_has_come(store):
    job = _job(store)
    assert store.due(now=job["next_run_at"] - 1) == []
    assert [j["id"] for j in store.due(now=job["next_run_at"] + 1)] == [job["id"]]


def test_the_claim_is_a_cas_so_only_one_tick_wins(store):
    job = _job(store)
    seen = job["next_run_at"]
    first = store.claim(job["id"], seen, seen + 21_600, seen)
    second = store.claim(job["id"], seen, seen + 21_600, seen)
    assert first is True
    assert second is False, "two ticks both claimed the same slot"
    assert store.get(job["id"])["next_run_at"] == seen + 21_600


def test_claim_updates_last_run(store):
    job = _job(store)
    store.claim(job["id"], job["next_run_at"], job["next_run_at"] + 21_600, 1_000.0)
    assert store.get(job["id"])["last_run_at"] == 1_000.0


def test_a_run_records_its_lifecycle(store):
    job = _job(store)
    run_id = store.start_run(job["id"], session_id="ses_1")
    running = store.get_run(run_id)
    assert running["status"] == "running"
    assert running["ended_at"] == 0
    assert running["job_id"] == job["id"]
    done = store.finish_run(run_id, "ok", session_id="ses_1", note="finished")
    assert done["status"] == "ok"
    assert done["ended_at"] > 0
    assert done["note"] == "finished"


def test_finish_updates_the_streak_in_the_same_transaction(store):
    job = _job(store)
    for _ in range(2):
        run_id = store.start_run(job["id"])
        store.finish_run(run_id, "error", error="provider down")
    assert store.get(job["id"])["error_streak"] == 2
    assert store.get(job["id"])["last_status"] == "error"

    run_id = store.start_run(job["id"])
    store.finish_run(run_id, "ok")
    assert store.get(job["id"])["error_streak"] == 0
    assert store.get(job["id"])["last_status"] == "ok"


def test_a_skipped_run_does_not_count_as_a_failure(store):
    job = _job(store)
    run_id = store.start_run(job["id"])
    store.finish_run(run_id, "skipped", error="missed by 300s")
    assert store.get(job["id"])["error_streak"] == 0


def test_runs_are_newest_first_and_capped(store):
    job = _job(store)
    ids = []
    for _ in range(5):
        rid = store.start_run(job["id"])
        store.finish_run(rid, "ok")
        ids.append(rid)
    assert [r["id"] for r in store.runs(job["id"], 3)] == list(reversed(ids))[:3]


def test_recent_runs_can_filter_by_status(store):
    ok_job = _job(store, name="ok")
    bad_job = _job(store, name="bad")
    ok_run = store.start_run(ok_job["id"])
    store.finish_run(ok_run, "ok")
    bad_run = store.start_run(bad_job["id"])
    store.finish_run(bad_run, "error", error="boom")
    assert [r["id"] for r in store.recent_runs(10, status="error")] == [bad_run]
    assert [r["id"] for r in store.recent_runs(10, status="ok")] == [ok_run]


def test_finishing_an_unknown_run_is_an_error(store):
    with pytest.raises(JobError):
        store.finish_run("run_nope", "ok")


def test_stats_and_fingerprint(store):
    job = _job(store)
    assert store.stats()["jobs"] == 1
    assert store.stats()["enabled"] == 1
    first = store.fingerprint()
    store.update(job["id"], {"name": "Changed"})
    assert store.fingerprint() != first


def test_a_once_job_has_no_next_after_firing(store):
    """Handled by the scheduler, but the store must not invent a next time."""
    job = _job(store, schedule_kind="once", schedule_expr="2026-10-21T07:00:00+00:00")
    assert job["next_run_at"] == 1_792_566_000.0  # 2026-10-21T07:00:00Z
    disabled = store.update(job["id"], {"enabled": False})
    assert disabled["next_run_at"] == 0
