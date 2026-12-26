"""Default job set (plan P2-7).

Install with `POST /api/jobs/seed` (or `python -c` from the ops notes). Jobs are created
**disabled**: a scheduler that starts spending model runs on a fresh install before the broker
is configured is a bad first impression, and the Today page has a one-click enable.

Trading-day filters and editorial close schedules use the NYSE calendar.
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("axiom.jobs.defaults")

_LEGACY_NAMES = {
    "Evening Brief": "Evening Brief (16:30 Mon-Thu)",
    "Weekly review": "Weekly review (Fri 16:30)",
}

#: (name, job_kind, schedule_kind, expr, timezone, payload)
DEFAULT_JOBS: list[dict[str, Any]] = [
    {
        "name": "Morning Brief (07:00)",
        "job_kind": "report",
        "schedule_kind": "cron",
        "schedule_expr": "0 7 * * 1-5",
        "timezone": "America/New_York",
        "payload": {"kind": "morning", "trading_days_only": True},
    },
    {
        "name": "Desk Run (07:30)",
        "job_kind": "report",
        "schedule_kind": "cron",
        "schedule_expr": "30 7 * * 1-5",
        "timezone": "America/New_York",
        "payload": {"kind": "desk", "trading_days_only": True},
    },
    {
        "name": "Evening Brief",
        "job_kind": "report",
        "schedule_kind": "market_close",
        "schedule_expr": "earlier_sessions+30m",
        "timezone": "America/New_York",
        "payload": {"kind": "evening"},
    },
    {
        "name": "Guard (every 30 min)",
        "job_kind": "maintenance",
        "schedule_kind": "cron",
        "schedule_expr": "*/30 9-16 * * 1-5",
        "timezone": "America/New_York",
        "payload": {"task": "guard", "trading_days_only": True},
    },
    {
        "name": "Guard check (15:45)",
        "job_kind": "maintenance",
        "schedule_kind": "cron",
        "schedule_expr": "45 15 * * 1-5",
        "timezone": "America/New_York",
        "payload": {"task": "guard_check", "trading_days_only": True},
    },
    {
        "name": "Candidate funnel (20:00)",
        "job_kind": "maintenance",
        "schedule_kind": "cron",
        "schedule_expr": "0 20 * * 1-5",
        "timezone": "America/New_York",
        "payload": {"task": "funnel", "trading_days_only": True},
    },
    {
        "name": "Weekly review",
        "job_kind": "report",
        "schedule_kind": "market_close",
        "schedule_expr": "week_end+30m",
        "timezone": "America/New_York",
        "payload": {"kind": "weekly"},
    },
    {
        "name": "Order window (09:35)",
        "job_kind": "maintenance",
        "schedule_kind": "cron",
        "schedule_expr": "35 9 * * 1-5",
        "timezone": "America/New_York",
        "payload": {"task": "order_window", "trading_days_only": True},
    },
    {
        "name": "Expire unfilled entries (16:05)",
        "job_kind": "maintenance",
        "schedule_kind": "cron",
        "schedule_expr": "5 16 * * 1-5",
        "timezone": "America/New_York",
        "payload": {"task": "expire_entries", "trading_days_only": True},
    },
    {
        "name": "EOD NAV snapshot (16:15)",
        "job_kind": "maintenance",
        "schedule_kind": "cron",
        "schedule_expr": "15 16 * * 1-5",
        "timezone": "America/New_York",
        "payload": {"task": "eod_snapshot", "trading_days_only": True},
    },
    {
        "name": "Refresh bars (18:30)",
        "job_kind": "maintenance",
        "schedule_kind": "cron",
        "schedule_expr": "30 18 * * 1-5",
        "timezone": "America/New_York",
        "payload": {"task": "refresh_bars", "trading_days_only": True},
    },
    {
        "name": "Sync tradable assets (Sat 08:30)",
        "job_kind": "maintenance",
        "schedule_kind": "cron",
        "schedule_expr": "30 8 * * 6",
        "timezone": "America/New_York",
        "payload": {"task": "sync_assets"},
    },
    {
        "name": "Setup stats (Sat 09:00)",
        "job_kind": "maintenance",
        "schedule_kind": "cron",
        "schedule_expr": "0 9 * * 6",
        "timezone": "America/New_York",
        "payload": {"task": "setup_stats"},
    },
    {
        "name": "Nightly backup (02:00)",
        "job_kind": "maintenance",
        "schedule_kind": "cron",
        "schedule_expr": "0 2 * * *",
        "timezone": "America/New_York",
        "payload": {"task": "backup", "keep": 7},
    },
]


def ensure_default_jobs(store, *, enabled: bool = False) -> dict:
    """Create the default jobs that do not exist yet (by name). Idempotent."""
    existing = {str(j.get("name") or "") for j in (store.list() or [])}
    created: list[str] = []
    skipped: list[str] = []
    for spec in DEFAULT_JOBS:
        if spec["name"] in existing or _LEGACY_NAMES.get(spec["name"]) in existing:
            skipped.append(spec["name"])
            continue
        try:
            store.create({**spec, "enabled": bool(enabled)})
            created.append(spec["name"])
        except Exception as exc:  # noqa: BLE001 — one bad spec must not stop the rest
            log.warning("could not create default job %s: %s", spec["name"], exc)
            skipped.append(spec["name"])
    return {"created": created, "skipped": skipped, "enabled": bool(enabled)}
