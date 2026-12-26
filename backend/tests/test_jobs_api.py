"""The /api/jobs surface, including the literal-route ordering and validation as 400s.

`GET /api/jobs/runs` must be matched before `/api/jobs/{job_id}`, or the run feed answers
404 with the job id "runs" — silently, because it is a valid-looking request.
"""

from __future__ import annotations

import pytest


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


def _create(client, **kw):
    body = {
        "name": "Morning brief",
        "schedule_kind": "interval",
        "schedule_expr": "6h",
        "job_kind": "report",
        "payload": {"kind": "morning"},
    }
    body.update(kw)
    return client.post("/api/jobs", json=body)


def test_create_list_and_get(client):
    created = _create(client)
    assert created.status_code == 200
    job = created.json()["job"]
    assert job["name"] == "Morning brief"
    assert job["next_run_at"] > 0
    assert job["schedule_label"] == "every 6h"

    listed = client.get("/api/jobs").json()
    assert listed["count"] == 1
    assert listed["stats"]["jobs"] == 1
    assert listed["recent_runs"] == []

    detail = client.get(f"/api/jobs/{job['id']}").json()
    assert detail["job"]["id"] == job["id"]
    assert detail["runs"] == []


def test_the_runs_feed_is_not_swallowed_by_the_job_id_route(client):
    response = client.get("/api/jobs/runs")
    assert response.status_code == 200
    assert response.json() == {"runs": []}


def test_an_invalid_job_is_a_400_with_a_useful_message(client):
    bad = _create(client, payload={})
    assert bad.status_code == 400
    assert "payload.kind" in bad.json()["error"]
    bad_schedule = _create(client, schedule_kind="whenever")
    assert bad_schedule.status_code == 400
    assert "schedule_kind" in bad_schedule.json()["error"]


def test_update_pause_resume_and_delete(client):
    job = _create(client).json()["job"]
    updated = client.put(f"/api/jobs/{job['id']}", json={"name": "Renamed", "schedule_expr": "12h"})
    assert updated.status_code == 200
    assert updated.json()["job"]["name"] == "Renamed"

    paused = client.post(f"/api/jobs/{job['id']}/pause")
    assert paused.json()["job"]["enabled"] is False
    assert paused.json()["job"]["next_run_at"] == 0

    resumed = client.post(f"/api/jobs/{job['id']}/resume")
    assert resumed.json()["job"]["enabled"] is True
    assert resumed.json()["job"]["next_run_at"] > 0

    deleted = client.delete(f"/api/jobs/{job['id']}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] == job["id"]
    assert client.get(f"/api/jobs/{job['id']}").status_code == 404
    assert client.get("/api/jobs").json()["count"] == 0


def test_a_missing_job_is_a_404_everywhere(client):
    assert client.get("/api/jobs/job_nope").status_code == 404
    assert client.post("/api/jobs/job_nope/pause").status_code == 404
    assert client.post("/api/jobs/job_nope/run").status_code == 404
    assert client.delete("/api/jobs/job_nope").status_code == 404
    assert client.get("/api/jobs/runs/run_nope").status_code == 404


def test_run_now_returns_a_run_id_without_moving_the_cadence(client, monkeypatch):
    from app.main import agent_scheduler

    job = _create(client).json()["job"]
    monkeypatch.setattr(agent_scheduler, "fire_now", lambda job_id: "run_fake")
    response = client.post(f"/api/jobs/{job['id']}/run")
    assert response.status_code == 200
    assert response.json()["run_id"] == "run_fake"
    assert client.get(f"/api/jobs/{job['id']}").json()["job"]["next_run_at"] == job["next_run_at"]


def test_a_command_job_requires_a_plugin_command(client):
    bad = _create(client, job_kind="command", payload={})
    assert bad.status_code == 400
    assert "payload.command" in bad.json()["error"]


def test_job_runs_are_readable_after_a_run(client):
    from app.jobs.store import job_store

    job = _create(client).json()["job"]
    store = job_store()
    run_id = store.start_run(job["id"], session_id="ses_1")
    store.finish_run(run_id, "ok", note="done")

    body = client.get(f"/api/jobs/{job['id']}/runs").json()
    assert [r["id"] for r in body["runs"]] == [run_id]
    assert body["runs"][0]["status"] == "ok"
    one = client.get(f"/api/jobs/runs/{run_id}").json()
    assert one["session_id"] == "ses_1"
    assert client.get("/api/jobs/runs").json()["runs"][0]["id"] == run_id
