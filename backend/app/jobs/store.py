"""The job store: rows that own a cadence, and an append-only run history.

Two tables, two different truths:

``cron_jobs``
    Mutable configuration plus the *one* scheduling fact that matters (`next_run_at`).
    A job's whole reason to exist is that a restart must neither double-fire it nor
    silently skip it, so it cannot live in a file a running process holds in memory.

``cron_runs``
    What actually happened. Written once when a run starts and updated exactly once when
    it ends (status/error/ended_at). Same discipline as the audit ledger: **a run history
    you can edit is not a history**.

The claim is a compare-and-swap on `next_run_at` (the same lesson as `PlanStore.update`'s
`WHERE seq = :seen_seq`). A read-then-write leaves a window in which two ticks both see the
job as due, and a double-fired morning brief is a duplicate model spend.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

from ..core import db
from . import cron, schemas
from .schemas import JobError, JobSpec

log = logging.getLogger("axiom.jobs.store")

_JOB_COLUMNS = (
    "id, seq, name, enabled, owner_user, schedule_kind, schedule_expr, timezone, job_kind, "
    "payload, skills, tool_allowlist, model, catch_up, max_runtime_s, next_run_at, "
    "last_run_at, last_status, last_session_id, error_streak, created_at, updated_at, "
    "deleted_at, doc"
)
_RUN_COLUMNS = (
    "id, job_id, seq, session_id, started_at, ended_at, status, error, doc"
)


def _json(value: Any, fallback: Any) -> Any:
    if value in (None, ""):
        return fallback
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return fallback


def _job_row(row: Any) -> dict[str, Any]:
    out = {
        "id": row["id"],
        "name": row["name"],
        "enabled": bool(row["enabled"]),
        "owner_user": row["owner_user"],
        "schedule_kind": row["schedule_kind"],
        "schedule_expr": row["schedule_expr"],
        "timezone": row["timezone"],
        "job_kind": row["job_kind"],
        "payload": _json(row["payload"], {}),
        "skills": _json(row["skills"], []),
        "tool_allowlist": _json(row["tool_allowlist"], []),
        "model": row["model"],
        "catch_up": bool(row["catch_up"]),
        "max_runtime_s": int(row["max_runtime_s"]),
        "next_run_at": row["next_run_at"],
        "next_run_iso": cron.iso(row["next_run_at"]),
        "last_run_at": row["last_run_at"],
        "last_run_iso": cron.iso(row["last_run_at"]),
        "last_status": row["last_status"],
        "last_session_id": row["last_session_id"],
        "error_streak": int(row["error_streak"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "deleted_at": row["deleted_at"],
        "schedule_label": cron.describe(
            row["schedule_kind"], row["schedule_expr"], row["timezone"]
        ),
    }
    # Extra document fields ride along, but may never overwrite a real column.
    extra = _json(row["doc"], {})
    if isinstance(extra, dict):
        for key, value in extra.items():
            out.setdefault(key, value)
    return out


def _run_row(row: Any) -> dict[str, Any]:
    out = {
        "id": row["id"],
        "job_id": row["job_id"],
        "session_id": row["session_id"],
        "started_at": row["started_at"],
        "ended_at": row["ended_at"],
        "duration_s": round(max(0.0, (row["ended_at"] or row["started_at"]) - row["started_at"]), 2),
        "status": row["status"],
        "error": row["error"],
    }
    extra = _json(row["doc"], {})
    if isinstance(extra, dict):
        for key, value in extra.items():
            out.setdefault(key, value)
    return out


class JobStore:
    """CRUD + claim + run history for scheduled jobs."""

    def __init__(self, *, db_path: str | None = None) -> None:
        self._db_path = db_path

    def _conn(self):
        return db.connect_ready(self._db_path)

    # ------------------------------------------------------------------ reads --

    def get(self, job_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT {_JOB_COLUMNS} FROM cron_jobs WHERE id = :id", {"id": job_id}
            ).fetchone()
        return _job_row(row) if row is not None else None

    def list(
        self,
        *,
        owner: str | None = None,
        include_disabled: bool = True,
        include_deleted: bool = False,
    ) -> list[dict]:
        """Jobs, soonest-due first. Scoped by ``owner_user`` when an owner is given.

        ``owner=None`` is everything (the admin/CLI view). A name is that user's own jobs
        plus shared ones — the same rule as every other partitioned table
        (``accounts.owner_where``), so a member cannot see another member's schedule.
        """
        from ..core.accounts import owner_where

        clauses: list[str] = []
        params: dict[str, Any] = {}
        if not include_deleted:
            clauses.append("deleted_at = 0")
        if not include_disabled:
            clauses.append("enabled = 1")
        if owner is not None:
            where, owner_params = owner_where(owner, "owner_user")
            if where:
                clauses.append(where)
                params.update(owner_params)
        sql = f"SELECT {_JOB_COLUMNS} FROM cron_jobs"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY (CASE WHEN next_run_at = 0 THEN 1 ELSE 0 END), next_run_at, seq"
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_job_row(row) for row in rows]

    def due(self, now: float | None = None) -> list[dict]:
        """Enabled, live jobs whose time has come (oldest first)."""
        moment = float(now if now is not None else time.time())
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT {_JOB_COLUMNS} FROM cron_jobs "
                "WHERE enabled = 1 AND deleted_at = 0 AND next_run_at > 0 "
                "AND next_run_at <= :now ORDER BY next_run_at, seq",
                {"now": moment},
            ).fetchall()
        return [_job_row(row) for row in rows]

    # ------------------------------------------------------------------ writes --

    def create(self, spec: JobSpec | dict[str, Any]) -> dict:
        """Insert a job and compute its first ``next_run_at``."""
        if not isinstance(spec, JobSpec):
            spec = schemas.build(spec)
        now = time.time()
        nxt = (
            cron.next_after(spec.schedule_kind, spec.schedule_expr, spec.timezone, now=now)
            if spec.enabled
            else 0.0
        )
        job_id = f"job_{uuid.uuid4().hex[:12]}"
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO cron_jobs ("
                "id, seq, name, enabled, owner_user, schedule_kind, schedule_expr, timezone, "
                "job_kind, payload, skills, tool_allowlist, model, catch_up, max_runtime_s, "
                "next_run_at, last_run_at, last_status, last_session_id, error_streak, "
                "created_at, updated_at, deleted_at, doc) VALUES ("
                ":id, (SELECT COALESCE(MAX(seq), 0) + 1 FROM cron_jobs), :name, :enabled, "
                ":owner, :schedule_kind, :schedule_expr, :timezone, :job_kind, :payload, "
                ":skills, :allowlist, :model, :catch_up, :runtime, :next_run_at, 0, '', '', 0, "
                ":now, :now, 0, '{}')",
                {
                    "id": job_id,
                    "name": spec.name,
                    "enabled": 1 if spec.enabled else 0,
                    "owner": spec.owner,
                    "schedule_kind": spec.schedule_kind,
                    "schedule_expr": spec.schedule_expr,
                    "timezone": spec.timezone,
                    "job_kind": spec.job_kind,
                    "payload": json.dumps(spec.payload),
                    "skills": json.dumps(spec.skills),
                    "allowlist": json.dumps(spec.tool_allowlist),
                    "model": spec.model,
                    "catch_up": 1 if spec.catch_up else 0,
                    "runtime": spec.max_runtime_s,
                    "next_run_at": nxt,
                    "now": now,
                },
            )
        return self.get(job_id) or {}

    def update(self, job_id: str, patch: dict[str, Any]) -> dict:
        """Merge ``patch`` over the stored job, re-validate, and recompute the next run.

        A schedule change resets the cadence from *now*: "every 6h" edited at noon should
        not immediately fire because the old anchor was midnight.
        """
        current = self.get(job_id)
        if current is None:
            raise JobError(f"no such job: {job_id}")
        merged = {
            **current,
            **{k: v for k, v in patch.items() if v is not None},
        }
        spec = schemas.build(merged)
        now = time.time()
        reschedule = any(
            key in patch and patch[key] is not None
            for key in ("schedule_kind", "schedule_expr", "timezone", "enabled")
        )
        nxt = current["next_run_at"]
        if reschedule:
            nxt = (
                cron.next_after(
                    spec.schedule_kind, spec.schedule_expr, spec.timezone, now=now
                )
                if spec.enabled
                else 0.0
            )
        with self._conn() as conn:
            conn.execute(
                "UPDATE cron_jobs SET name = :name, enabled = :enabled, owner_user = :owner, "
                "schedule_kind = :schedule_kind, schedule_expr = :schedule_expr, "
                "timezone = :timezone, job_kind = :job_kind, payload = :payload, "
                "skills = :skills, tool_allowlist = :allowlist, model = :model, "
                "catch_up = :catch_up, max_runtime_s = :runtime, next_run_at = :next_run_at, "
                "updated_at = :now WHERE id = :id",
                {
                    "id": job_id,
                    "name": spec.name,
                    "enabled": 1 if spec.enabled else 0,
                    "owner": spec.owner,
                    "schedule_kind": spec.schedule_kind,
                    "schedule_expr": spec.schedule_expr,
                    "timezone": spec.timezone,
                    "job_kind": spec.job_kind,
                    "payload": json.dumps(spec.payload),
                    "skills": json.dumps(spec.skills),
                    "allowlist": json.dumps(spec.tool_allowlist),
                    "model": spec.model,
                    "catch_up": 1 if spec.catch_up else 0,
                    "runtime": spec.max_runtime_s,
                    "next_run_at": nxt,
                    "now": now,
                },
            )
        return self.get(job_id) or {}

    def set_enabled(self, job_id: str, enabled: bool) -> dict:
        return self.update(job_id, {"enabled": bool(enabled)})

    def delete(self, job_id: str) -> dict:
        """Soft delete: disable, stamp ``deleted_at``, keep the row and its runs."""
        now = time.time()
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE cron_jobs SET enabled = 0, deleted_at = :now, next_run_at = 0, "
                "updated_at = :now WHERE id = :id AND deleted_at = 0",
                {"id": job_id, "now": now},
            )
            changed = cur.rowcount
        if changed <= 0:
            raise JobError(f"no such job: {job_id}")
        return {"deleted": job_id, "at": now}

    def claim(self, job_id: str, seen_next_run: float, next_run: float, now: float) -> bool:
        """CAS the slot. False means another tick already took it."""
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE cron_jobs SET next_run_at = :next, last_run_at = :now, "
                "updated_at = :now WHERE id = :id AND next_run_at = :seen",
                {"id": job_id, "seen": float(seen_next_run), "next": float(next_run), "now": now},
            )
        return cur.rowcount > 0

    # ------------------------------------------------------------- run history --

    def start_run(self, job_id: str, *, session_id: str = "") -> str:
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        now = time.time()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO cron_runs (id, job_id, seq, session_id, started_at, ended_at, "
                "status, error, doc) VALUES ("
                ":id, :job_id, (SELECT COALESCE(MAX(seq), 0) + 1 FROM cron_runs WHERE job_id = :job_id), "
                ":session_id, :now, 0, 'running', '', '{}')",
                {"id": run_id, "job_id": job_id, "session_id": session_id, "now": now},
            )
        return run_id

    def finish_run(
        self,
        run_id: str,
        status: str,
        *,
        error: str = "",
        session_id: str = "",
        note: str = "",
    ) -> dict:
        """Close a run and update the job's streak/last-status **in one transaction**.

        Two writes that must agree: a run marked `ok` and a job still showing a 3-error
        streak would make the scheduler back off for no reason.
        """
        now = time.time()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT job_id FROM cron_runs WHERE id = :id", {"id": run_id}
            ).fetchone()
            if row is None:
                raise JobError(f"no such run: {run_id}")
            job_id = row["job_id"]
            doc = json.dumps({"note": note}) if note else "{}"
            conn.execute(
                "UPDATE cron_runs SET ended_at = :now, status = :status, error = :error, "
                "session_id = COALESCE(NULLIF(:session_id, ''), session_id), doc = :doc "
                "WHERE id = :id",
                {
                    "id": run_id,
                    "now": now,
                    "status": status,
                    "error": str(error or "")[:4000],
                    "session_id": session_id,
                    "doc": doc,
                },
            )
            if status in ("ok", "skipped"):
                conn.execute(
                    "UPDATE cron_jobs SET last_status = :status, last_run_at = :now, "
                    "error_streak = 0, last_session_id = COALESCE(NULLIF(:session_id, ''), "
                    "last_session_id), updated_at = :now WHERE id = :job_id",
                    {"status": status, "now": now, "session_id": session_id, "job_id": job_id},
                )
            else:
                conn.execute(
                    "UPDATE cron_jobs SET last_status = :status, last_run_at = :now, "
                    "error_streak = error_streak + 1, last_session_id = "
                    "COALESCE(NULLIF(:session_id, ''), last_session_id), updated_at = :now "
                    "WHERE id = :job_id",
                    {"status": status, "now": now, "session_id": session_id, "job_id": job_id},
                )
        return self.get_run(run_id) or {}

    def get_run(self, run_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT {_RUN_COLUMNS} FROM cron_runs WHERE id = :id", {"id": run_id}
            ).fetchone()
        return _run_row(row) if row is not None else None

    def runs(self, job_id: str, limit: int = 50) -> list[dict]:
        """Run history, newest first (the append-only table, read-only here)."""
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT {_RUN_COLUMNS} FROM cron_runs WHERE job_id = :job_id "
                "ORDER BY started_at DESC, seq DESC LIMIT :limit",
                {"job_id": job_id, "limit": max(1, min(int(limit), 500))},
            ).fetchall()
        return [_run_row(row) for row in rows]

    def recent_runs(self, limit: int = 50, *, status: str = "") -> list[dict]:
        """Across jobs, newest first — the Jobs page's activity feed."""
        clauses = []
        params: dict[str, Any] = {"limit": max(1, min(int(limit), 500))}
        if status:
            values = [v.strip() for v in status.split(",") if v.strip()]
            names = []
            for i, value in enumerate(values):
                key = f"_s{i}"
                params[key] = value
                names.append(f":{key}")
            clauses.append(f"status IN ({', '.join(names)})")
        sql = f"SELECT {_RUN_COLUMNS} FROM cron_runs"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY started_at DESC, seq DESC LIMIT :limit"
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_run_row(row) for row in rows]

    # ------------------------------------------------------------------ misc --

    def fingerprint(self) -> tuple[int, float]:
        """(jobs, max updated_at) — a change detector for caches."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(MAX(updated_at), 0) AS ts FROM cron_jobs"
            ).fetchone()
        return int(row["n"]), float(row["ts"])

    def stats(self) -> dict[str, Any]:
        """Counts for the Jobs page header and `/api/system/health`."""
        with self._conn() as conn:
            jobs = conn.execute(
                "SELECT COUNT(*) AS n, SUM(enabled) AS on_ "
                "FROM cron_jobs WHERE deleted_at = 0"
            ).fetchone()
            runs = conn.execute(
                "SELECT COUNT(*) AS n, "
                "SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS failed "
                "FROM cron_runs"
            ).fetchone()
        return {
            "jobs": int(jobs["n"] or 0),
            "enabled": int(jobs["on_"] or 0),
            "runs": int(runs["n"] or 0),
            "failed_runs": int(runs["failed"] or 0),
        }

    def reap_orphaned_runs(self) -> int:
        """Mark any ``running`` job runs as ``error`` on startup after an unclean exit."""
        now = time.time()
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE cron_runs SET status = 'error', ended_at = :now, "
                "error = 'interrupted by server restart' WHERE status = 'running'",
                {"now": now},
            )
            return int(cur.rowcount or 0)


_STORE: JobStore | None = None


def job_store() -> JobStore:
    """Process-wide store. Tests patch this factory (as with every other store)."""
    global _STORE
    if _STORE is None:
        _STORE = JobStore()
    return _STORE


def reset_store() -> None:
    global _STORE
    _STORE = None


__all__ = ["JobStore", "job_store", "reset_store"]
