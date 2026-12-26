"""The scheduler: one loop, one claim, one thread per due job.

Replaces the session-polling scheduler, which could only re-run a session on an
``every_hours`` cadence. This one runs *jobs*: cron or interval or one-shot, four kinds of
work, with a run row for every attempt.

Three decisions worth naming:

**CAS claim.** ``UPDATE … WHERE id=:id AND next_run_at=:seen`` decides the winner. A
read-then-write lets two ticks both see the job as due, and a double-fired brief is a
duplicate model spend. Same lesson as ``PlanStore``'s optimistic update.

**Missed windows are explicit.** A job more than :data:`MISSED_GRACE_SECONDS` late (the
process was down, or the tick was starved) either runs once immediately (``catch_up``) or
records a ``skipped`` run. What never happens is replaying every missed window — or
silently pretending nothing was missed.

**One thread per job, guarded in memory.** The DB claim stops double-firing across ticks;
the in-flight set stops a manual "run now" from racing the scheduled run of the same job.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Any, Callable

from ..data.market_hours import EASTERN, is_session_date
from . import cron, runner as runner_mod

log = logging.getLogger("axiom.jobs.scheduler")

POLL_SECONDS = 30
#: How late a job may be and still count as "on time". A tick can be starved by a busy
#: process; 2 minutes absorbs that without hiding a real outage.
MISSED_GRACE_SECONDS = 120
#: Consecutive errors before the cadence is stretched.
BACKOFF_STREAK = 3
#: Multiplier applied to the effective interval while backing off.
BACKOFF_MULTIPLIER = 4


def _is_trading_day(moment: float) -> bool:
    """True when the NYSE has a session on that date (holidays excluded).

    A 07:30 desk run on Thanksgiving would read stale bars and spend a model run on a closed
    market, so a job carrying ``payload.trading_days_only`` is skipped on a holiday.
    """
    try:
        return is_session_date(datetime.fromtimestamp(moment, EASTERN).date())
    except Exception:  # noqa: BLE001 — a calendar failure must not block every job
        return True


class JobScheduler:
    """Polls ``cron_jobs`` and runs what is due."""

    def __init__(
        self,
        cfg: Any,
        *,
        store: Any = None,
        poll: int = POLL_SECONDS,
        run: Callable[[dict, str], dict] | None = None,
        synchronous: bool = False,
    ) -> None:
        self.cfg = cfg
        self._store = store
        self.poll = max(5, int(poll))
        self._run = run or (lambda job, run_id: runner_mod.run_job(job, run_id, cfg=cfg))
        #: Run jobs inline instead of on a thread. For tests and for a one-shot CLI pass;
        #: production always spawns, so a slow job cannot stall the tick.
        self.synchronous = bool(synchronous)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._inflight: set[str] = set()

    # ------------------------------------------------------------------ lifecycle --

    @property
    def store(self):
        if self._store is None:
            from .store import job_store

            self._store = job_store()
        return self._store

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        try:
            reaped_runs = self.store.reap_orphaned_runs()
            if reaped_runs:
                log.warning("Reaped %d orphaned cron runs from prior process", reaped_runs)
        except Exception as exc:  # noqa: BLE001 — never block scheduler startup
            log.warning("Could not reap orphaned cron runs: %s", exc)
        try:
            from ..execution import intents as intents_mod

            reaped_intents = intents_mod.reap_stuck()
            if reaped_intents:
                log.warning("Reaped %d stuck processing order intents on startup", len(reaped_intents))
        except Exception as exc:  # noqa: BLE001 — never block scheduler startup
            log.warning("Could not reap stuck order intents: %s", exc)
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="axiom-jobs", daemon=True)
        self._thread.start()
        log.info("Job scheduler started (poll %ss)", self.poll)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 — a bad tick must not kill the scheduler
                log.exception("job scheduler tick failed")
            self._stop.wait(self.poll)

    # ----------------------------------------------------------------------- tick --

    def tick(self, now: float | None = None) -> dict[str, Any]:
        """One pass: claim every due job and spawn it. Returns a small report (tests)."""
        moment = float(now if now is not None else time.time())
        started: list[str] = []
        skipped: list[str] = []
        for job in self.store.due(moment):
            job_id = str(job.get("id") or "")
            seen = float(job.get("next_run_at") or 0)
            late = moment - seen
            if (job.get("payload") or {}).get("trading_days_only") and not _is_trading_day(moment):
                skip_reason = "market holiday (trading_days_only)"
            elif (job.get("schedule_kind") == "market_close"
                  and datetime.fromtimestamp(seen, EASTERN).date() != datetime.fromtimestamp(moment, EASTERN).date()):
                skip_reason = "NYSE close window expired on its scheduled date"
            elif late > MISSED_GRACE_SECONDS and not job.get("catch_up"):
                skip_reason = f"missed by {int(late)}s; catch_up is off"
            else:
                skip_reason = ""
            if skip_reason:
                nxt = self._next_after(job, moment)
                if self.store.claim(job_id, seen, nxt, moment):
                    run_id = self.store.start_run(job_id)
                    self.store.finish_run(run_id, "skipped", error=skip_reason)
                    self._publish("job.skipped", job, run_id)
                    skipped.append(job_id)
                continue
            if not self._begin(job, moment):
                continue
            started.append(job_id)
        return {"started": started, "skipped": skipped}

    def fire_now(self, job_id: str) -> str:
        """Run a job out of band, without moving its cadence. Returns the run id.

        Refuses while the same job is still running, the same rule `_begin` enforces: two
        copies of a desk run against one ledger is how a job double-orders.
        """
        job = self.store.get(job_id)
        if job is None:
            raise KeyError(f"no such job: {job_id}")
        with self._lock:
            if job_id in self._inflight:
                raise RuntimeError(f"job {job_id} is still running")
        run_id = self.store.start_run(job_id)
        self._spawn(job, run_id)
        return run_id

    # -------------------------------------------------------------------- helpers --

    def _begin(self, job: dict, now: float) -> bool:
        job_id = str(job["id"])
        with self._lock:
            if job_id in self._inflight:
                log.info("job %s is still running; not firing again", job_id)
                return False
        seen = float(job.get("next_run_at") or 0)
        nxt = self._next_after(job, now)
        if not self.store.claim(job_id, seen, nxt, now):
            return False
        run_id = self.store.start_run(job_id)
        self._spawn(job, run_id)
        return True

    def _next_after(self, job: dict, now: float) -> float:
        """When this job should next fire, including the persisted backoff."""
        kind = str(job.get("schedule_kind") or "interval")
        if kind == "once":
            return 0.0  # fired once; nothing follows
        nxt = cron.next_after(
            kind,
            str(job.get("schedule_expr") or ""),
            str(job.get("timezone") or ""),
            last_run=float(job.get("last_run_at") or 0),
            now=now,
        )
        if int(job.get("error_streak") or 0) >= BACKOFF_STREAK:
            step = _step_seconds(job)
            nxt += step * (BACKOFF_MULTIPLIER - 1)
        return nxt

    def _spawn(self, job: dict, run_id: str) -> None:
        job_id = str(job["id"])
        with self._lock:
            self._inflight.add(job_id)
        if self.synchronous:
            self._execute(job, run_id)
            return
        threading.Thread(
            target=self._execute, args=(job, run_id), name=f"axiom-job-{job_id}", daemon=True
        ).start()

    def _execute(self, job: dict, run_id: str) -> None:
        job_id = str(job["id"])
        session_id = ""
        try:
            self._publish("job.started", job, run_id)
            result = self._run(job, run_id) or {}
            status = str(result.get("status") or "error")
            session_id = str(result.get("session_id") or "")
            self.store.finish_run(
                run_id,
                status,
                error=str(result.get("error") or ""),
                session_id=session_id,
                note=str(result.get("note") or ""),
            )
            if status == "ok":
                self._publish("job.finished", job, run_id)
            elif status == "skipped":
                self._publish("job.skipped", job, run_id, error=str(result.get("note") or ""))
            else:
                self._publish("job.failed", job, run_id, error=str(result.get("error") or ""))
        except Exception as exc:  # noqa: BLE001 — the run row is the record, not the log
            log.exception("job %s crashed", job_id)
            try:
                self.store.finish_run(run_id, "error", error=f"{type(exc).__name__}: {exc}")
            except Exception:  # noqa: BLE001
                log.exception("could not record the crash of job %s", job_id)
            self._publish("job.failed", job, run_id, error=str(exc))
        finally:
            if str(job.get("schedule_kind")) == "once":
                try:
                    self.store.update(job_id, {"enabled": False})
                except Exception:  # noqa: BLE001
                    log.debug("could not disable one-shot job %s", job_id, exc_info=True)
            with self._lock:
                self._inflight.discard(job_id)

    @staticmethod
    def _publish(event: str, job: dict, run_id: str, **extra: Any) -> None:
        """Best-effort bus event, so a plugin or the UI can react to a failure."""
        try:
            from ..core.events import bus

            bus.publish(
                event,
                {
                    "job_id": str(job.get("id") or ""),
                    "job_name": str(job.get("name") or ""),
                    "run_id": run_id,
                    "job_kind": str(job.get("job_kind") or ""),
                    **extra,
                },
            )
        except Exception:  # noqa: BLE001 — an event must never break a run
            log.debug("could not publish %s", event, exc_info=True)


def _step_seconds(job: dict) -> float:
    """The nominal step for backoff: the interval, or 5 minutes for cron/once."""
    if str(job.get("schedule_kind")) == "interval":
        try:
            return cron.parse_interval(str(job.get("schedule_expr") or "1h"))
        except Exception:  # noqa: BLE001
            return 3600.0
    return 300.0


__all__ = [
    "BACKOFF_MULTIPLIER",
    "BACKOFF_STREAK",
    "JobScheduler",
    "MISSED_GRACE_SECONDS",
    "POLL_SECONDS",
]
