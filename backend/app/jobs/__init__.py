"""Jobs: scheduled work, with a cadence you can read and a history you can trust.

``schemas.py``    what a job is, and what makes one invalid
``cron.py``       schedule arithmetic (interval / 5-field cron / one-shot)
``store.py``      `cron_jobs` + append-only `cron_runs`, with a CAS claim
``runner.py``     dispatch: report, skill, plan, or a zero-token plugin command
``scheduler.py``  the loop that fires what is due
``legacy.py``     one-time import of the old per-session `every_hours` schedules
"""

from .cron import ScheduleError
from .schemas import JOB_KINDS, JobError, JobSpec
from .scheduler import JobScheduler
from .store import JobStore, job_store, reset_store

__all__ = [
    "JOB_KINDS",
    "JobError",
    "JobScheduler",
    "JobSpec",
    "JobStore",
    "ScheduleError",
    "job_store",
    "reset_store",
]
