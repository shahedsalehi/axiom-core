"""Run one job, whatever kind it is.

The scheduler's job is *timing*; this module's job is *dispatch*. Keeping them apart is what
lets a single scheduler drive four very different things:

``report``   delegates to ``agent.reports.start_report`` — the same handler the button calls
``skill``    creates a ``kind="job"`` session, pre-activates the job's skills, and runs the agent
``plan``     executes the DAG plan synchronously
``command``  invokes an extension-plugin command — **zero tokens, no model**

Every branch returns ``{status, error, session_id}`` and never raises: the scheduler turns
that into a run row. A job that fails is a recorded fact, not a lost thread.
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any

from .schemas import JobError

log = logging.getLogger("axiom.jobs.runner")

#: How often to check whether a background session has finished.
POLL_SECONDS = 3.0


def _terminal(status: str) -> bool:
    from ..agent.store import TERMINAL_STATUSES

    return str(status or "") in TERMINAL_STATUSES


def _await_session(session_id: str, timeout: float, *, store: Any | None = None) -> dict:
    """Block until a session is terminal (or the timeout expires)."""
    if not session_id:
        return {"status": "error", "error": "the run produced no session"}
    from ..agent.store import session_store

    store = store or session_store()
    deadline = time.time() + max(1.0, float(timeout))
    last: dict = {}
    while time.time() < deadline:
        try:
            last = store.get_summary(session_id)
        except Exception:  # noqa: BLE001 — a read failure is not a run failure yet
            log.debug("could not read session %s", session_id, exc_info=True)
        else:
            if _terminal(last.get("status", "")):
                return last
        time.sleep(POLL_SECONDS)
    return {
        **last,
        "status": "timeout",
        "last_error": f"did not finish within {int(timeout)}s",
    }


def run_job(job: dict[str, Any], run_id: str, *, cfg: Any = None) -> dict[str, Any]:
    """Execute one job and return ``{status, error, session_id, note}``."""
    kind = str(job.get("job_kind") or "").strip().lower()
    payload = dict(job.get("payload") or {})
    default_timeout = 5400 if kind in ("report", "skill") else 1800
    timeout = float(job.get("max_runtime_s") or default_timeout)
    started = time.time()
    try:
        if kind == "report":
            return _run_report(job, payload, timeout, cfg=cfg)
        if kind == "skill":
            return _run_skill(job, payload, timeout, cfg=cfg)
        if kind == "plan":
            return _run_plan(payload, timeout)
        if kind == "command":
            return _run_command(payload)
        if kind == "outcomes":
            return _run_outcomes(payload)
        if kind == "maintenance":
            from . import maintenance

            result = maintenance.run(str(payload.get("task") or ""), payload=payload)
            # Maintenance tasks predate the job-status contract: they return `{ok, note/error}`
            # and often no `status`, so the scheduler's `status or "error"` default reported a
            # successful backup/funnel/guard as a failure. Map the three outcomes explicitly:
            # an exception is an error; a note-only `ok: False` is a skip (market closed, no
            # broker); everything else completed.
            if isinstance(result, dict) and not result.get("status"):
                if result.get("error"):
                    result["status"] = "error"
                elif result.get("ok") is False:
                    result["status"] = "skipped" if str(result.get("note") or "").strip() else "error"
                else:
                    result["status"] = "ok"
            return result
        raise JobError(f"unknown job_kind {kind!r}")
    except Exception as exc:  # noqa: BLE001 — every failure becomes a run row
        log.exception("job %s failed", job.get("id"))
        return {
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "session_id": "",
            "duration_s": round(time.time() - started, 2),
        }




def _run_report(job: dict[str, Any], payload: dict[str, Any], timeout: float, *, cfg: Any = None) -> dict:
    from ..agent.reports import start_report

    # The route handlers are called directly here, without an HTTP request. Carry the job's
    # owner so the report reads the same policy/book as the person who scheduled it.
    payload = dict(payload)
    payload["owner_user"] = str(job.get("owner_user") or "")
    kind = str(payload.get("kind") or "")
    started = start_report(kind, payload)
    if not started.get("ok"):
        return {"status": "error", "error": str(started.get("error") or "report did not start")}
    sid = str(started.get("session_id") or "")
    final = _await_session(sid, timeout)
    status = str(final.get("status") or "")
    if status in ("done", "complete"):
        return {"status": "ok", "session_id": sid, "note": "report finished"}
    return {
        "status": "error" if status != "timeout" else "timeout",
        "error": str(final.get("last_error") or f"report ended as {status or 'unknown'}"),
        "session_id": sid,
    }


def _run_skill(job: dict[str, Any], payload: dict[str, Any], timeout: float, *, cfg: Any = None) -> dict:
    """Create a job session, seed its skills/tools, and run the research agent on it."""
    from ..agent.runner import run_agent
    from ..agent.store import session_store

    if cfg is None:
        from ..agent.config import AgentConfig

        cfg = AgentConfig()

    store = session_store()
    skills = [str(s) for s in (job.get("skills") or [])]
    brief = {
        "title": str(job.get("name") or payload.get("prompt") or "Scheduled job")[:200],
        "objective": str(payload.get("prompt") or ""),
        "context": str(payload.get("context") or ""),
        "kind": "job",
        "symbols": list(payload.get("symbols") or []),
        "strategies": list(payload.get("strategies") or []),
        # The job's allowlist is enforced by the runner; the schedule is the job's, so the
        # session deliberately carries no `schedule` field (the legacy path must not fire it).
        "tool_allowlist": [str(t) for t in (job.get("tool_allowlist") or [])],
    }
    # A job belongs to a memory partition; its session must land in the same bucket.
    owner = str(job.get("owner_user") or "") or None
    try:
        sid = store.create(brief, owner=owner)
    except TypeError:  # a minimal store/test double that predates the owner argument
        sid = store.create(brief)
    store.append_event(sid, "sched", f"Scheduled job started: {job.get('name') or job.get('id')}")
    if skills:
        # Written before the run so a crash still records what was supposed to be in force;
        # the runner restores them at start.
        store.update(sid, active_skills=skills)
    started = time.time()
    result = run_agent(cfg, store, sid)
    elapsed = time.time() - started
    status = str((result or {}).get("status") or "")
    error = str((result or {}).get("error") or "")
    if elapsed > timeout:
        # The loop has its own wall-clock guard; this records that the job's budget was
        # exceeded even when the run did finish, instead of reporting a plain success.
        store.append_event(sid, "sched", f"job exceeded max_runtime_s={int(timeout)} (ran {int(elapsed)}s)")
    if status == "done":
        return {"status": "ok", "session_id": sid, "note": "job session finished"}
    return {
        "status": "error" if status != "timeout" else "timeout",
        "error": error or f"job session ended as {status or 'unknown'}",
        "session_id": sid,
    }


def _run_plan(payload: dict[str, Any], timeout: float) -> dict:
    from ..agent.plan_executor import dag_store, execute_plan
    from ..agent.plan_schema import PlanSpec

    plan_id = str(payload.get("plan_id") or "")
    doc = dag_store().get_plan(plan_id)
    if doc is None:
        return {"status": "error", "error": f"no such DAG plan: {plan_id}"}
    spec_dict = doc.get("plan") or {}
    try:
        spec = PlanSpec.from_dict(spec_dict)
    except Exception as exc:  # noqa: BLE001 — a stored plan can predate a schema change
        return {"status": "error", "error": f"the stored plan is unreadable: {exc}"}
    dag_run_id = uuid.uuid4().hex[:12]
    result = execute_plan(
        spec,
        run_id=dag_run_id,
        dagstore=dag_store(),
        plan_id=plan_id,
        max_workers=4,
    )
    status = str((result or {}).get("status") or "")
    return {
        "status": "ok" if status == "done" else "error",
        "error": "" if status == "done" else f"DAG finished as {status or 'unknown'}",
        "note": f"dag_run_id={dag_run_id}",
    }


def _run_command(payload: dict[str, Any]) -> dict:
    from ..ext.loader import invoke_command

    name = str(payload.get("command") or "")
    result = invoke_command(name, payload.get("args") or {})
    denied = bool((result or {}).get("denied"))
    return {
        "status": "error" if denied else "ok",
        "error": "permission denied" if denied else "",
        "note": f"command {name}",
    }


__all__ = ["POLL_SECONDS", "run_job"]


def _run_outcomes(payload: dict[str, Any]) -> dict:
    """Settle recent plans' outcomes and write one reflection per idea.

    The endpoints exist and are manual, so in practice the loop never closed: a plan was
    evaluated only when someone opened it. This job is the automatic half - schedule it
    daily and the next brief inherits the lessons.
    """
    from ..agent.outcomes import settle_plan
    from ..agent.plan import plan_store

    min_age = int(payload.get("min_age_days") or 3)
    limit = max(1, min(int(payload.get("limit") or 25), 100))
    plans = plan_store().list(limit=limit)
    settled, ideas, failures = 0, 0, 0
    for plan in plans:
        pid = str(plan.get("id") or "")
        if not pid:
            continue
        try:
            result = settle_plan(pid, min_age_days=min_age)
        except Exception as exc:  # noqa: BLE001 - one plan must not stop the batch
            failures += 1
            log.warning("outcome settlement failed for %s: %s", pid, exc)
            continue
        count = int(result.get("evaluated") or 0)
        if count:
            settled += 1
            ideas += count
    note = f"settled {settled} plan(s), {ideas} idea(s)"
    if failures:
        note += f", {failures} failed"
    return {"status": "ok", "note": note}
