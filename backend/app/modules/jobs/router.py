"""Jobs module: cron/interval/one-shot work with a run history.

Contract (shared with the frontend — do not drift):

    GET    /api/jobs                    -> {jobs, stats, recent_runs}
    POST   /api/jobs                    -> {ok, job}
    GET    /api/jobs/runs               -> {runs}     (literal, before /{job_id})
    GET    /api/jobs/runs/{run_id}      -> {run}
    GET    /api/jobs/{job_id}           -> {job, runs}
    PUT    /api/jobs/{job_id}           -> {ok, job}
    DELETE /api/jobs/{job_id}           -> {ok, deleted}   (soft: moved to disabled)
    POST   /api/jobs/{job_id}/pause     -> {ok, job}
    POST   /api/jobs/{job_id}/resume    -> {ok, job}
    POST   /api/jobs/{job_id}/run       -> {ok, run_id}    (fire now, cadence unchanged)
    GET    /api/jobs/{job_id}/runs      -> {runs}

Two rules that are policy, not plumbing:

* ``job_kind="command"`` runs **plugin code on a timer**, so creating or editing one is an
  admin action. Everything else is per-owner.
* Deleting is soft. The row and its run history survive, because "what did this job do
  last week?" is the question the history exists to answer.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ...core.accounts import current_owner
from ...jobs import schemas
from ...jobs.schemas import JobError
from ...jobs.store import job_store

log = logging.getLogger("axiom.jobs")

router = APIRouter(prefix="/api")


class JobWriteBody(BaseModel):
    """Create/update payload. Every field is optional on update."""

    name: str = ""
    schedule_kind: str = Field(default="interval", description="One of interval, cron, once, or market_close.")
    schedule_expr: str = Field(default="24h", description="NYSE close example: week_end+30m.")
    timezone: str = ""
    job_kind: str = "report"
    payload: dict[str, Any] = Field(default_factory=dict)
    skills: list[str] = Field(default_factory=list)
    tool_allowlist: list[str] = Field(default_factory=list)
    model: str = ""
    catch_up: bool = False
    max_runtime_s: int = 1800
    enabled: bool = True


def _err(status: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"ok": False, "error": message})


def _require_admin(request: Request) -> JSONResponse | None:
    from ...main import _admin_gate

    return _admin_gate(request)


def _owned(job: dict, scope: str) -> bool:
    """A member may act on their own jobs and shared ones, never another member's."""
    from ...core.accounts import owner_visible

    return owner_visible(job.get("owner_user"), scope)


@router.get("/jobs")
def api_list_jobs(request: Request, include_disabled: bool = True):
    """List scheduled jobs (soonest first) with counts and the latest runs.

    Scoped to the caller's partition: their own jobs plus shared ones. The admin sees
    everything. `recent_runs` is the page's activity feed and is capped at 20.
    """
    store = job_store()
    scope = current_owner(request)
    jobs = [job for job in store.list(owner=scope or None, include_disabled=include_disabled)]
    try:
        runs = store.recent_runs(20)
    except Exception:  # noqa: BLE001
        runs = []
    return {
        "jobs": jobs,
        "count": len(jobs),
        "stats": store.stats(),
        "recent_runs": runs,
        "now": __import__("time").time(),
    }


@router.get("/jobs/runs")
def api_recent_job_runs(request: Request, limit: int = 50, status: str = ""):
    """Recent runs across every visible job, newest first. `status` accepts a set."""
    return {"runs": job_store().recent_runs(limit, status=status)}


@router.post("/jobs/seed")
def api_seed_default_jobs(payload: dict | None = None):
    """Install the default desk schedule (Desk Run, guard check, funnel, weekly review).

    Body `{enabled?}` — created **disabled** unless enabled is true, because a fresh install
    should not start spending model runs before the broker and policy are set up. Idempotent:
    a job whose name already exists is left alone. (plan P2-7)"""
    from ...jobs.defaults import ensure_default_jobs

    body = payload or {}
    return ensure_default_jobs(job_store(), enabled=bool(body.get("enabled", False)))


@router.get("/jobs/runs/{run_id}")
def api_job_run(run_id: str):
    """One run: status, duration, error, and the session it produced."""
    run = job_store().get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="No such run.")
    return run


@router.post("/jobs")
def api_create_job(body: JobWriteBody, request: Request):
    """Create a job. Validated by `jobs.schemas.build`, so the agent's tool and the UI
    cannot disagree about what is legal.

    A `command` job executes plugin code on a timer and is therefore admin-only.
    """
    raw = body.model_dump()
    raw["owner_user"] = current_owner(request) or ""
    if raw.get("job_kind") == "command":
        gate = _require_admin(request)
        if gate is not None:
            return _err(403, "only an admin may schedule a plugin command")
    try:
        job = job_store().create(schemas.build(raw))
    except JobError as exc:
        return _err(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        log.exception("could not create a job")
        return _err(500, f"could not create the job: {exc}")
    return {"ok": True, "job": job}


@router.get("/jobs/{job_id}")
def api_get_job(job_id: str, request: Request):
    """One job plus its run history (newest first)."""
    store = job_store()
    job = store.get(job_id)
    if job is None or job.get("deleted_at"):
        raise HTTPException(status_code=404, detail="No such job.")
    if not _owned(job, current_owner(request)):
        raise HTTPException(status_code=404, detail="No such job.")
    return {"job": job, "runs": store.runs(job_id, 50)}


@router.put("/jobs/{job_id}")
def api_update_job(job_id: str, body: JobWriteBody, request: Request):
    """Edit a job. Changing the schedule re-anchors the cadence from now."""
    store = job_store()
    job = store.get(job_id)
    if job is None or job.get("deleted_at"):
        raise HTTPException(status_code=404, detail="No such job.")
    if not _owned(job, current_owner(request)):
        raise HTTPException(status_code=404, detail="No such job.")
    patch = body.model_dump(exclude_unset=True)
    if patch.get("job_kind") == "command" or job.get("job_kind") == "command":
        gate = _require_admin(request)
        if gate is not None:
            return _err(403, "only an admin may schedule a plugin command")
    try:
        updated = store.update(job_id, patch)
    except JobError as exc:
        return _err(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        log.exception("could not update job %s", job_id)
        return _err(500, f"could not update the job: {exc}")
    return {"ok": True, "job": updated}


@router.delete("/jobs/{job_id}")
def api_delete_job(job_id: str, request: Request):
    """Soft-delete a job: it stops firing, the row and its runs survive."""
    store = job_store()
    job = store.get(job_id)
    if job is None or job.get("deleted_at"):
        raise HTTPException(status_code=404, detail="No such job.")
    if not _owned(job, current_owner(request)):
        raise HTTPException(status_code=404, detail="No such job.")
    try:
        return {"ok": True, **store.delete(job_id)}
    except JobError as exc:
        return _err(400, str(exc))


def _toggle(job_id: str, request: Request, enabled: bool):
    store = job_store()
    job = store.get(job_id)
    if job is None or job.get("deleted_at"):
        raise HTTPException(status_code=404, detail="No such job.")
    if not _owned(job, current_owner(request)):
        raise HTTPException(status_code=404, detail="No such job.")
    try:
        return {"ok": True, "job": store.set_enabled(job_id, enabled)}
    except JobError as exc:
        return _err(400, str(exc))


@router.post("/jobs/{job_id}/pause")
def api_pause_job(job_id: str, request: Request):
    """Pause a job. Its run history is untouched and `resume` recomputes the next fire."""
    return _toggle(job_id, request, False)


@router.post("/jobs/{job_id}/resume")
def api_resume_job(job_id: str, request: Request):
    """Resume a paused job, scheduling the next fire from now rather than from the past."""
    return _toggle(job_id, request, True)


@router.post("/jobs/{job_id}/run")
def api_run_job_now(job_id: str, request: Request):
    """Fire a job immediately without moving its cadence. Returns the run id to poll."""
    from ...main import agent_scheduler

    store = job_store()
    job = store.get(job_id)
    if job is None or job.get("deleted_at"):
        raise HTTPException(status_code=404, detail="No such job.")
    if not _owned(job, current_owner(request)):
        raise HTTPException(status_code=404, detail="No such job.")
    if job.get("job_kind") == "command":
        gate = _require_admin(request)
        if gate is not None:
            return _err(403, "only an admin may run a plugin command")
    try:
        run_id = agent_scheduler.fire_now(job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="No such job.") from None
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        log.exception("could not start job %s", job_id)
        return _err(500, f"could not start the job: {exc}")
    return {"ok": True, "run_id": run_id, "job_id": job_id}


@router.get("/jobs/{job_id}/runs")
def api_job_runs(job_id: str, request: Request, limit: int = 50):
    """One job's run history, newest first (the append-only table)."""
    store = job_store()
    job = store.get(job_id)
    if job is None or job.get("deleted_at"):
        raise HTTPException(status_code=404, detail="No such job.")
    if not _owned(job, current_owner(request)):
        raise HTTPException(status_code=404, detail="No such job.")
    return {"job_id": job_id, "runs": store.runs(job_id, limit)}
