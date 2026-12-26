"""One-time import of the legacy per-session schedules.

Before jobs existed, a session could carry ``brief.schedule = {enabled, every_hours}`` and
the scheduler polled it. That field is still readable (the UI shows it for one release), but
the new scheduler **never** reads it: two owners of a schedule is exactly how a brief runs
twice.

The import is recorded in the ``legacy_imports`` ledger, so it happens once per database and
is safe to call on every boot. A session that already has a job is skipped, so a partial
import can be retried.

Mapping:

* a session whose kind is a report kind -> a ``report`` job of that kind
* anything else with an objective -> a ``skill`` job with that objective as the prompt
* ``every_hours`` -> an ``interval`` schedule
"""

from __future__ import annotations

import logging
from typing import Any

from ..core import db
from . import schemas

log = logging.getLogger("axiom.jobs.legacy")

LEDGER_KEY = "session_schedules_v1"
#: Report kinds that have a `report` job; everything else becomes a skill job.
_REPORT_KINDS = {"morning", "weekly", "portfolio_review", "crypto", "desk"}


def import_session_schedules(job_store: Any, session_store: Any) -> int:
    """Create jobs for legacy session schedules. Returns how many were created."""
    try:
        with db.connect_ready() as conn:
            if db.legacy_import_done(conn, LEDGER_KEY):
                return 0
    except Exception:  # noqa: BLE001 — the ledger is an optimisation, not a gate
        log.debug("could not read the legacy-import ledger", exc_info=True)

    created = 0
    try:
        rows = session_store.list()
    except Exception:  # noqa: BLE001
        log.exception("could not list sessions for the legacy schedule import")
        return 0

    existing = set()
    try:
        existing = {
            (
                (job.get("payload") or {}).get("kind")
                if job.get("job_kind") == "report"
                else (job.get("payload") or {}).get("prompt")
            )
            for job in job_store.list(include_deleted=True)
        }
    except Exception:  # noqa: BLE001
        log.debug("could not list existing jobs", exc_info=True)

    for row in rows:
        sched = row.get("schedule") or {}
        if not isinstance(sched, dict) or not sched.get("enabled"):
            continue
        try:
            hours = float(sched.get("every_hours") or 24)
        except (TypeError, ValueError):
            hours = 24.0
        hours = max(0.25, min(hours, 24 * 30))
        kind = str(row.get("kind") or "research")
        title = str(row.get("title") or "Scheduled research")[:120]
        try:
            if kind in _REPORT_KINDS:
                if kind in existing:
                    continue
                spec = schemas.build(
                    {
                        "name": f"{title} (imported)",
                        "schedule_kind": "interval",
                        "schedule_expr": f"{hours:g}h",
                        "job_kind": "report",
                        "payload": {"kind": kind, "run": True},
                        "owner_user": str(row.get("owner_user") or ""),
                    }
                )
            else:
                objective = str(row.get("objective") or "").strip()
                if not objective or objective in existing:
                    continue
                spec = schemas.build(
                    {
                        "name": f"{title} (imported)",
                        "schedule_kind": "interval",
                        "schedule_expr": f"{hours:g}h",
                        "job_kind": "skill",
                        "payload": {"prompt": objective},
                        "skills": list(row.get("active_skills") or []),
                        "owner_user": str(row.get("owner_user") or ""),
                    }
                )
            job_store.create(spec)
            created += 1
        except Exception:  # noqa: BLE001 — one bad legacy row must not stop the rest
            log.exception("could not import the schedule for session %s", row.get("id"))

    try:
        with db.connect_ready() as conn:
            db.record_legacy_import(conn, LEDGER_KEY)
    except Exception:  # noqa: BLE001
        log.debug("could not record the legacy schedule import", exc_info=True)

    if created:
        log.info("imported %s legacy session schedule(s) into jobs", created)
    return created


__all__ = ["LEDGER_KEY", "import_session_schedules"]
