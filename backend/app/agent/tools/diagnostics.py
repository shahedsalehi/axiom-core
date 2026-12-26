"""Diagnostics tools: find a run, explain a failure, read a report.

These are the answer to "go check the recent morning brief, see what the issue was, and
maybe troubleshoot". They are read-only and compose facts that already exist:

* the session document (summary, events, steps)
* the audit ledger (which LLM call failed, with which model and prompt version)
* the cost rollup
* the in-process log ring (the traceback, when it is still there)

The output is a **diagnosis**, not a dump: ``causes`` and ``next_actions`` so the model can
act on it instead of narrating it. ``next_actions`` name real tools; nothing here mutates.
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("axiom.agent.tools.diagnostics")

#: Never return a whole report into a tool result; the caller can ask for the head.
_REPORT_CHARS = 20_000
_MAX_EVENTS = 20
_MAX_STEPS = 40
_MAX_CALLS = 20
_MAX_LOGS = 40


def _summary(row: dict) -> dict[str, Any]:
    return {
        "session_id": row.get("id", ""),
        "kind": row.get("kind", ""),
        "status": row.get("status", ""),
        "title": row.get("title", ""),
        "updated_at": row.get("updated_at", 0),
        "created_at": row.get("created_at", 0),
        "provider": row.get("provider", ""),
        "runs": row.get("runs", 0),
        "plan_id": row.get("plan_id", ""),
        "active_skills": list(row.get("active_skills") or []),
        "last_error": row.get("last_error", ""),
        "last_error_at": row.get("last_error_at", 0),
    }


def t_list_runs(args: dict[str, Any]) -> dict[str, Any]:
    """Find recent runs, optionally only failures (or only one kind of report).

    The filters are SQL, so this answers "the morning briefs that failed today" without
    opening every session document.
    """
    from ...agent.store import session_store

    status = str(args.get("status") or "").strip()
    kind = str(args.get("kind") or "").strip()
    try:
        limit = max(1, min(int(args.get("limit") or 20), 200))
    except (TypeError, ValueError):
        limit = 20
    rows = session_store().list(status=status or None, kind=kind or None)[:limit]
    return {
        "count": len(rows),
        "filters": {"status": status, "kind": kind, "limit": limit},
        "runs": [_summary(row) for row in rows],
        "note": (
            "Pass a session_id to diagnose_run for the failure detail, or to "
            "session_report to read what a successful run produced."
        ),
    }


def _causes(doc: dict, failing: list[dict]) -> list[dict[str, str]]:
    """Ordered, de-duplicated failure causes: session events first, then ledger rows."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for event in doc.get("events") or []:
        if str(event.get("type")) != "error":
            continue
        message = str(event.get("message") or "").strip()
        if message and message not in seen:
            seen.add(message)
            out.append({"source": "session event", "message": message})
    for call in failing:
        message = str(call.get("error") or "").strip()
        if not message:
            continue
        key = f"{call.get('model', '')}:{message}"
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "source": f"llm call (role={call.get('role') or '?'}, model={call.get('model') or '?'})",
                "message": message,
            }
        )
    last = str(doc.get("last_error") or "").strip()
    if last and last not in seen:
        out.append({"source": "last_error column", "message": last})
    return out


def _next_actions(doc: dict, causes: list[dict[str, str]]) -> list[dict[str, str]]:
    """The tools that could act on this diagnosis, with a reason each.

    Keyword mapping rather than a model judgment: a diagnosis that names an action it
    cannot take is how a report turns into a paragraph of advice.
    """
    text = " ".join(cause["message"] for cause in causes).lower()
    actions: list[dict[str, str]] = []
    status = str(doc.get("status") or "")

    if "budget" in text:
        actions.append(
            {
                "tool": "update_job",
                "why": "the run exhausted its tool-call budget; raise it for this job or narrow the prompt",
            }
        )
    if any(word in text for word in ("rate limit", "429", "quota", "insufficient")):
        actions.append(
            {
                "tool": "config_get",
                "why": "a provider limit or quota is involved; check the configured provider and model",
            }
        )
    if any(word in text for word in ("api key", "unauthorized", "401", "403", "invalid key")):
        actions.append(
            {
                "tool": "config_get",
                "why": "authentication failed; confirm the provider key is set (Settings holds secrets)",
            }
        )
    if any(word in text for word in ("empty content", "model", "timeout", "timed out", "unreachable")):
        actions.append(
            {
                "tool": "rerun_session",
                "why": "the failure looks transient or model-side; a re-run is the cheap next test",
            }
        )
    if status in ("error", "failed"):
        actions.append(
            {"tool": "rerun_session", "why": "re-run this session once the cause is addressed"}
        )
    if not actions:
        actions.append(
            {
                "tool": "list_runs",
                "why": "no failure recorded here; look at the neighbouring runs for a pattern",
            }
        )
    # De-duplicate by tool, keep the first reason.
    seen: set[str] = set()
    unique: list[dict[str, str]] = []
    for action in actions:
        if action["tool"] in seen:
            continue
        seen.add(action["tool"])
        unique.append(action)
    return unique


def t_diagnose_run(args: dict[str, Any]) -> dict[str, Any]:
    """Explain why one run failed: events, failing LLM calls, cost, and the exact prompt.

    Give it a `session_id`, or `kind` + `status` to diagnose the newest matching run
    (``{"kind": "morning", "status": "error"}``). Read-only; every field is already
    recorded somewhere, and the answer says which action could fix it.
    """
    from ...agent.store import session_store

    sid = str(args.get("session_id") or "").strip()
    if not sid:
        kind = str(args.get("kind") or "").strip()
        status = str(args.get("status") or "error,failed,cancelled").strip()
        rows = session_store().list(status=status or None, kind=kind or None)
        if not rows:
            return {
                "ok": False,
                "error": "no matching run",
                "filters": {"kind": kind, "status": status},
            }
        sid = str(rows[0]["id"])

    store = session_store()
    doc = store.get(sid)
    if doc is None:
        return {"ok": False, "error": f"no such session: {sid}"}

    failing: list[dict] = []
    cost: dict = {}
    try:
        from app.audit.store import current_store

        ledger = current_store()
        failing = ledger.list_calls(session_id=sid, ok=False, limit=_MAX_CALLS)
        cost = ledger.session_cost(sid)
    except Exception:  # noqa: BLE001 — a diagnosis must survive a broken ledger
        log.debug("audit ledger unavailable for %s", sid, exc_info=True)

    causes = _causes(doc, failing)
    logs: list[dict] = []
    try:
        from ...core import logbuffer

        logs = [
            {"level": e["level"], "logger": e["logger"], "message": e["message"]}
            for e in logbuffer.entries(_MAX_LOGS, q=sid)
        ]
    except Exception:  # noqa: BLE001
        log.debug("log ring unavailable for %s", sid, exc_info=True)

    events = [
        {"type": e.get("type"), "message": e.get("message"), "ts": e.get("ts")}
        for e in (doc.get("events") or [])[-_MAX_EVENTS:]
    ]
    steps = [
        {
            "step_id": s.get("step_id", ""),
            "tool": s.get("tool", ""),
            "ok": bool(s.get("ok", True)),
            "duration_s": s.get("duration_s", 0),
        }
        for s in (doc.get("steps") or [])[-_MAX_STEPS:]
    ]
    verdict = causes[0]["message"] if causes else "no failure recorded"
    return {
        "ok": True,
        "session": _summary({**doc, "id": sid}),
        "verdict": verdict,
        "causes": causes,
        "evidence": {
            "error_events": [e for e in (doc.get("events") or []) if e.get("type") == "error"][-5:],
            "failing_calls": [
                {
                    "role": c.get("role", ""),
                    "model": c.get("model", ""),
                    "provider": c.get("provider", ""),
                    "prompt_id": c.get("prompt_id", ""),
                    "prompt_version": c.get("prompt_version", 0),
                    "error": c.get("error", ""),
                    "created_at": c.get("created_at", 0),
                }
                for c in failing
            ],
            "steps": steps,
            "log_lines": logs,
            "prompt": {
                "prompt_id": doc.get("prompt_id", ""),
                "prompt_version": doc.get("prompt_version", 0),
                "app_version": doc.get("app_version", ""),
                "git_sha": doc.get("git_sha", ""),
                "prompt_bundle": doc.get("prompt_bundle", ""),
                "skill_set_hash": doc.get("skill_set_hash", ""),
                "active_skills": list(doc.get("active_skills") or []),
                "provider": doc.get("provider", ""),
            },
            "cost": cost,
            "recent_events": events,
        },
        "next_actions": _next_actions(doc, causes),
    }


def t_session_report(args: dict[str, Any]) -> dict[str, Any]:
    """Read what a finished run produced: the report text, its plan, and its tool trail.

    Use this to answer questions about a brief that *succeeded*; use `diagnose_run` when
    it failed. `session_id` is required — find it with `list_runs`.

    Long reports are **paged**, not silently cut: pass `offset` to read the next chunk and
    follow `next_offset` until it is null. A report is the answer, so the chunk is large by
    default (20 000 chars) and the caller's tool-result budget is raised for this tool.
    """
    from ...agent.store import session_store

    sid = str(args.get("session_id") or "").strip()
    if not sid:
        return {"ok": False, "error": "session_id is required (find one with list_runs)"}
    doc = session_store().get(sid)
    if doc is None:
        return {"ok": False, "error": f"no such session: {sid}"}
    report = str(doc.get("report") or "")

    try:
        offset = max(0, int(args.get("offset") or 0))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = int(args.get("limit") or _REPORT_CHARS)
    except (TypeError, ValueError):
        limit = _REPORT_CHARS
    offset = min(offset, len(report))
    limit = max(1_000, min(limit, 40_000))
    chunk = report[offset : offset + limit]
    end = offset + len(chunk)
    truncated = end < len(report)

    return {
        "ok": True,
        "session": _summary({**doc, "id": sid}),
        "report": chunk,
        "report_offset": offset,
        "report_chars": len(report),
        "report_truncated": truncated,
        "next_offset": end if truncated else None,
        "plan_id": doc.get("plan_id", ""),
        "trade_plan": (doc.get("trade_plan") or [])[:10],
        "critique": doc.get("critique") or {},
        "steps": [
            {
                "step_id": s.get("step_id", ""),
                "tool": s.get("tool", ""),
                "ok": bool(s.get("ok", True)),
            }
            for s in (doc.get("steps") or [])
        ],
        "events": [
            {"type": e.get("type"), "message": e.get("message"), "ts": e.get("ts")}
            for e in (doc.get("events") or [])[-_MAX_EVENTS:]
        ],
    }


__all__ = ["t_diagnose_run", "t_list_runs", "t_session_report"]
