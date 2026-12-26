"""The job model: what a scheduled task is, before it is stored.

A job is four independent choices:

* **when** — ``schedule_kind`` + ``schedule_expr`` (+ a timezone for cron)
* **what** — ``job_kind`` + ``payload``
* **with what** — ``skills`` and ``tool_allowlist`` (the capability restriction)
* **how forgiving** — ``catch_up``, ``max_runtime_s``

Keeping them independent is what lets one scheduler run a research brief, a skill, a DAG
plan and a zero-token plugin watchdog without four schedulers.

Validation lives here, not in the route, so the same rules apply to the HTTP surface, the
agent's `job_create` tool (P3) and the CLI.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from . import cron

#: What the job does when it fires.
JOB_KINDS = ("report", "skill", "plan", "command", "outcomes", "maintenance")

#: Report kinds a `report` job may start (the canonical names in `agent/reports.py`).
REPORT_KINDS = ("morning", "evening", "weekly", "portfolio_review", "crypto", "desk", "stock", "economy")

MAX_NAME_CHARS = 120
#: A maintenance task is zero-token work and should finish quickly. A report or skill may be a
#: slow local-model run: the live GOOGL report took ~45 minutes, so 30 minutes was cutting real
#: reports off mid-flight. 90 minutes leaves room for the model plus the report write.
DEFAULT_MAX_RUNTIME_S = 1800
REPORT_MAX_RUNTIME_S = 5400


class JobError(ValueError):
    """A job definition that cannot be stored."""


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    raise JobError("expected a list of strings")


@dataclass
class JobSpec:
    """A validated job, ready to insert."""

    name: str
    schedule_kind: str = "interval"
    schedule_expr: str = "24h"
    timezone: str = ""
    job_kind: str = "report"
    payload: dict[str, Any] = field(default_factory=dict)
    skills: list[str] = field(default_factory=list)
    tool_allowlist: list[str] = field(default_factory=list)
    model: str = ""
    catch_up: bool = False
    max_runtime_s: int = DEFAULT_MAX_RUNTIME_S
    enabled: bool = True
    owner: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "schedule_kind": self.schedule_kind,
            "schedule_expr": self.schedule_expr,
            "timezone": self.timezone,
            "job_kind": self.job_kind,
            "payload": dict(self.payload),
            "skills": list(self.skills),
            "tool_allowlist": list(self.tool_allowlist),
            "model": self.model,
            "catch_up": self.catch_up,
            "max_runtime_s": self.max_runtime_s,
            "enabled": self.enabled,
            "owner_user": self.owner,
        }


def build(raw: dict[str, Any]) -> JobSpec:
    """Validate a request/tool payload into a :class:`JobSpec`.

    Every refusal names the field and the accepted values — this is the same dict the model
    reads when a `job_create` call is rejected, so "invalid schedule" would be useless to it.
    """
    name = str(raw.get("name") or "").strip()
    if not name:
        # A job with no name is unidentifiable in the list; derive one rather than refuse.
        name = _derived_name(raw)

    schedule_kind = str(raw.get("schedule_kind") or "interval").strip().lower()
    if schedule_kind not in cron.SCHEDULE_KINDS:
        raise JobError(
            f"schedule_kind must be one of {', '.join(cron.SCHEDULE_KINDS)}, "
            f"got {schedule_kind!r}"
        )
    expr = raw.get("schedule_expr")
    if expr is None or str(expr).strip() == "":
        if schedule_kind == "interval":
            expr = "24h"
        else:
            raise JobError(f"schedule_expr is required for a {schedule_kind} schedule")
    tz = str(raw.get("timezone") or "").strip()
    normalised = cron.validate(schedule_kind, str(expr), tz)
    if schedule_kind == "market_close":
        tz = cron.EASTERN.key

    job_kind = str(raw.get("job_kind") or "report").strip().lower()
    if job_kind not in JOB_KINDS:
        raise JobError(f"job_kind must be one of {', '.join(JOB_KINDS)}, got {job_kind!r}")

    payload = raw.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            raise JobError("payload must be a JSON object") from None
    if not isinstance(payload, dict):
        raise JobError("payload must be a JSON object")
    payload = _validate_payload(job_kind, payload)

    default_runtime = REPORT_MAX_RUNTIME_S if job_kind in ("report", "skill") else DEFAULT_MAX_RUNTIME_S
    try:
        runtime = int(raw.get("max_runtime_s") or default_runtime)
    except (TypeError, ValueError):
        raise JobError("max_runtime_s must be an integer") from None
    runtime = max(10, min(runtime, 6 * 3600))

    return JobSpec(
        name=name[:MAX_NAME_CHARS],
        schedule_kind=schedule_kind,
        schedule_expr=normalised,
        timezone=tz,
        job_kind=job_kind,
        payload=payload,
        skills=_as_list(raw.get("skills")),
        tool_allowlist=_as_list(raw.get("tool_allowlist")),
        model=str(raw.get("model") or "").strip(),
        catch_up=bool(raw.get("catch_up", False)),
        max_runtime_s=runtime,
        enabled=bool(raw.get("enabled", True)),
        owner=str(raw.get("owner_user") or raw.get("owner") or "").strip(),
    )


def _derived_name(raw: dict[str, Any]) -> str:
    kind = str(raw.get("job_kind") or "report").strip().lower()
    payload = raw.get("payload") or {}
    if isinstance(payload, dict):
        if kind == "report" and payload.get("kind"):
            return f"{payload['kind']} report"
        if kind == "skill" and payload.get("prompt"):
            return str(payload["prompt"])[:60]
        if kind == "command" and payload.get("command"):
            return f"command: {payload['command']}"
        if kind == "plan" and payload.get("plan_id"):
            return f"plan {payload['plan_id']}"
    return f"{kind} job"


def _validate_payload(job_kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Each kind has a small required shape; refuse a job that cannot possibly run."""
    out = dict(payload)
    if job_kind == "report":
        kind = str(out.get("kind") or "").strip().lower()
        if not kind:
            raise JobError(f"a report job needs payload.kind (one of {', '.join(REPORT_KINDS)})")
        if kind not in REPORT_KINDS:
            raise JobError(
                f"unknown report kind {kind!r}; choose one of {', '.join(REPORT_KINDS)}"
            )
        if kind == "stock" and not str(out.get("symbol") or "").strip():
            raise JobError("a stock report job needs payload.symbol")
        out["kind"] = kind
        out["run"] = True
    elif job_kind == "skill":
        prompt = str(out.get("prompt") or "").strip()
        if not prompt:
            raise JobError("a skill job needs payload.prompt (the task instruction)")
        out["prompt"] = prompt[:8000]
        out["context"] = str(out.get("context") or "")[:8000]
    elif job_kind == "plan":
        if not str(out.get("plan_id") or "").strip():
            raise JobError("a plan job needs payload.plan_id")
    elif job_kind == "command":
        if not str(out.get("command") or "").strip():
            raise JobError("a command job needs payload.command (e.g. 'risk_guard.check')")
    return out


__all__ = [
    "DEFAULT_MAX_RUNTIME_S",
    "JOB_KINDS",
    "JobError",
    "JobSpec",
    "MAX_NAME_CHARS",
    "REPORT_KINDS",
    "build",
]
