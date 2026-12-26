"""The control plane: tools that let the agent inspect and change Axiom itself.

This is the module the whole design exists for. It is deliberately **small, boring and
gated** — every tool here returns a dict, refuses with a reason, and records what it did.

The ladder (``AgentConfig.self_config``):

``off``      read-only. Nothing below is called.
``skills``   write procedures (``skill_create/update/distill``).
``jobs``     ...and schedule work (the ``job_*`` tools, ``rerun_session``). **Default.**
``code``     ...and propose plugin code (P4's ``plugin_scaffold``).

What still needs a human even at ``code``:

* ``config_set`` — settings are operator territory, and a key typed into a conversation
  would end up in an audit body and a publication bundle;
* ``skill_delete`` — the only genuinely destructive skill action;
* a ``command`` job — it runs plugin code on a timer.

Those return a **proposal** (:mod:`app.agent.proposals`) instead of applying. Skills and
jobs apply immediately by default: every skill write snapshots a version first, and jobs
are soft-deleted, so the undo is one call. If the operator sets
``self_config_approval = "all"``, skill and job writes also become proposals — that
setting is enforced here, not merely reported by ``self_describe``.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from ...agent import proposals
from ...skills import schema as skill_schema
from ...skills.store import skill_store
from ...capabilities.policy import (
    APPROVAL_MODES,
    SELF_CONFIG_LEVELS,
    approval_required,
    level_allows,
)
from ...jobs import schemas as job_schemas
from ...jobs.schemas import JobError
from ...jobs.store import job_store

log = logging.getLogger("axiom.agent.tools.control")

#: Settings the agent may read and (with approval) change. Secrets and provider identity
#: are deliberately absent: `api_key`, `provider`, `base_url` and the per-provider keys
#: stay in Settings, where the form is the only writer.
CONFIG_ALLOWLIST: dict[str, str] = {
    "self_config": "what the agent may change: off | skills | jobs | code",
    "self_config_approval": "when a change needs approval: code | all | none",
    "skills_enabled": "include the skill catalogue in the system prompt",
    "skills_max_chars": "character budget for the skill catalogue",
    "parallel_read_tools": "run independent read-only tool calls concurrently",
    "hitl": "pause before expensive tool calls",
    "max_rounds": "safety cap on agent rounds per run",
    "llm_request_timeout_s": "read timeout for one LLM request, in seconds (default 900)",
    "context_window": "model context window in tokens (0 = auto-detect)",
    "econ_report_max_tool_calls": "tool-call budget for the economy report",
    "temperature": "sampling temperature",
    "max_tokens": "max output tokens (blank = provider default)",
}

CONTROL_NEED_SKILLS = "skills"
CONTROL_NEED_JOBS = "jobs"
CONTROL_NEED_CODE = "code"


# --------------------------------------------------------------------- helpers --


def _cfg():
    from ...agent.config import AgentConfig

    return AgentConfig()


def _session_id() -> str:
    """The session this tool call belongs to (set by the audit context)."""
    try:
        from app.audit.context import current_context

        return str(current_context().session_id or "")
    except Exception:  # noqa: BLE001
        return ""


def _level_gate(need: str) -> dict[str, Any] | None:
    """Refuse a write the ladder does not allow, naming the current level."""
    level = _cfg().self_config()
    if level_allows(level, need):
        return None
    return {
        "ok": False,
        "error": (
            f"self-configuration is set to '{level}', which does not allow {need} changes. "
            f"Raise it to '{need}' or higher in Settings to let the agent do this."
        ),
        "self_config": level,
        "needed": need,
    }


def _needs_approval(need: str) -> bool:
    """Whether ``self_config_approval`` makes this class of change a proposal."""
    try:
        mode = _cfg().self_config_approval()
    except Exception:  # noqa: BLE001 — default to the safe answer
        mode = "code"
    return approval_required(mode, need)


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return (slug[:48] or "draft-skill").strip("-")


def _skill_summary(doc: dict) -> dict[str, Any]:
    front = doc.get("frontmatter") or {}
    return {
        "slug": doc.get("slug", ""),
        "description": front.get("description", ""),
        "source": doc.get("source", ""),
        "version": doc.get("version", 1),
        "enabled": bool(doc.get("enabled", True)),
        "path": doc.get("path", ""),
    }


def _document(args: dict[str, Any]) -> str:
    """Build a SKILL.md from either ``text`` or ``name/description/body`` + extras."""
    text = str(args.get("text") or "").strip()
    if text:
        return text
    front = skill_schema.SkillFrontmatter(
        name=str(args.get("name") or args.get("slug") or "").strip(),
        description=str(args.get("description") or "").strip(),
        version=1,
        tags=tuple(str(t) for t in (args.get("tags") or [])),
        discoverable=bool(args.get("discoverable", True)),
        allowed_tools=tuple(str(t) for t in (args.get("allowed_tools") or [])),
        requires={str(k): tuple(v or ()) for k, v in (args.get("requires") or {}).items()},
        model=str(args.get("model") or "main"),
    )
    return skill_schema.render(front, str(args.get("body") or ""))


# ------------------------------------------------------------------ inspection --


def t_self_describe(args: dict[str, Any]) -> dict[str, Any]:
    """Describe what Axiom is made of and what you may change about it.

    Returns the self-configuration level, the tool catalogue grouped by category (with
    mutating tools flagged), the skill library and the job list, plus a plain statement of
    what this level permits. Call it before proposing a change, so you ask for something
    the operator has actually enabled.
    """
    from ...capabilities.registry import catalogue

    level = _cfg().self_config()
    approval = _cfg().self_config_approval()
    rows = catalogue()
    by_category: dict[str, dict[str, int]] = {}
    for row in rows:
        bucket = by_category.setdefault(row["category"], {"tools": 0, "mutating": 0})
        bucket["tools"] += 1
        if row.get("mutates"):
            bucket["mutating"] += 1
    skills = skill_store().list()
    jobs = job_store().list(include_disabled=False)
    return {
        "self_config": level,
        "self_config_approval": approval,
        "levels": list(SELF_CONFIG_LEVELS),
        "approval_modes": list(APPROVAL_MODES),
        "may": {
            "skills": level_allows(level, CONTROL_NEED_SKILLS),
            "jobs": level_allows(level, CONTROL_NEED_JOBS),
            "code": level_allows(level, CONTROL_NEED_CODE),
        },
        "needs_approval": {
            "config_set": True,
            "skill_delete": True,
            "command_job": True,
            "skills_and_jobs": approval == "all",
        },
        "tool_categories": by_category,
        "tool_count": len(rows),
        "mutating_tools": sorted(row["name"] for row in rows if row.get("mutates")),
        "skills": {"count": len(skills), "enabled": sum(1 for s in skills if s["enabled"])},
        "jobs": {
            "count": len(jobs),
            "enabled": sum(1 for j in jobs if j["enabled"]),
        },
        "config_keys": sorted(CONFIG_ALLOWLIST),
    }


def t_config_get(args: dict[str, Any]) -> dict[str, Any]:
    """Read the settings the agent is allowed to see (never secrets).

    Returns ``{values, keys, self_config}``. Provider, base URL and every API key are
    deliberately absent — they live in Settings and are not readable from a conversation.
    """
    cfg = _cfg()
    public = cfg.public(include_key=False)
    values = {key: public.get(key) for key in CONFIG_ALLOWLIST}
    return {
        "values": values,
        "keys": CONFIG_ALLOWLIST,
        "self_config": cfg.self_config(),
        "note": "Secrets and provider identity are not readable here; use Settings.",
    }


def _apply_config_set(args: dict[str, Any]) -> dict[str, Any]:
    """The approved form of ``config_set``: apply one allowlisted key."""
    key = str(args.get("key") or "").strip()
    if key not in CONFIG_ALLOWLIST:
        raise ValueError(f"'{key}' is not an allowlisted setting")
    cfg = _cfg()
    before = cfg.public(include_key=False).get(key)
    cfg.update({key: args.get("value")})
    after = cfg.public(include_key=False).get(key)
    return {"key": key, "before": before, "after": after}


proposals.register_applier("config_set", _apply_config_set)


def t_config_set(args: dict[str, Any]) -> dict[str, Any]:
    """Propose a settings change. Never applied directly — a human approves it.

    Only the allowlisted keys are accepted (`config_get` lists them). A secret key is
    refused outright: a value typed into a conversation is stored in the audit ledger and,
    eventually, in a publication bundle.
    """
    key = str(args.get("key") or "").strip()
    if not key:
        return {"ok": False, "error": "key is required"}
    if key not in CONFIG_ALLOWLIST:
        return {
            "ok": False,
            "error": (
                f"'{key}' is not a setting the agent may change. Allowed: "
                + ", ".join(sorted(CONFIG_ALLOWLIST))
            ),
        }
    if "value" not in args:
        return {"ok": False, "error": "value is required"}
    summary = f"change {key} from {_cfg().public(False).get(key)!r} to {args.get('value')!r}"
    return proposals.propose(
        _store(),
        _session_id(),
        tool="config_set",
        args={"key": key, "value": args.get("value")},
        summary=summary,
    )


def t_system_health(args: dict[str, Any]) -> dict[str, Any]:
    """One call for the desk's health: data freshness, connectivity, broker, scheduler,
    logs, and the job/skill counts.

    Read-only and offline (it never calls a provider). Use it before blaming a run for a
    failure that is actually a stale cache or an unreachable data source.
    """
    out: dict[str, Any] = {}
    try:
        from ...syshealth import api_system_health

        out = dict(api_system_health())
    except Exception as exc:  # noqa: BLE001
        out = {"error": f"health is unavailable: {exc}"}
    try:
        out["jobs"] = job_store().stats()
    except Exception:  # noqa: BLE001
        out["jobs"] = {}
    try:
        rows = skill_store().list()
        out["skills"] = {"count": len(rows), "enabled": sum(1 for r in rows if r["enabled"])}
    except Exception:  # noqa: BLE001
        out["skills"] = {}
    return out


# ---------------------------------------------------------------------- skills --


def t_skill_create(args: dict[str, Any]) -> dict[str, Any]:
    """Create a skill: a reusable procedure the desk can load on demand.

    Give either a full `text` (SKILL.md with frontmatter) or `name`/`description`/`body`.
    A skill with no `allowed_tools` narrows nothing; one with them restricts the tools
    available while it is active. The write is versioned, so it can be rolled back.
    """
    gate = _level_gate(CONTROL_NEED_SKILLS)
    if gate:
        return gate
    slug = str(args.get("slug") or "").strip() or _slugify(str(args.get("name") or ""))
    if _needs_approval(CONTROL_NEED_SKILLS):
        return proposals.propose(
            _store(),
            _session_id(),
            tool="skill_create",
            args={**args, "slug": slug},
            summary=f"create skill '{slug}'",
        )
    return _apply_skill_create({**args, "slug": slug})


def _apply_skill_create(args: dict[str, Any]) -> dict[str, Any]:
    slug = str(args.get("slug") or "").strip() or _slugify(str(args.get("name") or ""))
    try:
        text = _document({**args, "slug": slug})
        doc = skill_store().create(slug, text, note=str(args.get("note") or "created from chat"))
    except skill_schema.SkillError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        log.exception("skill_create failed")
        return {"ok": False, "error": f"could not create the skill: {exc}"}
    return {"ok": True, "created": True, "skill": _skill_summary(doc)}


proposals.register_applier("skill_create", _apply_skill_create)


def t_skill_update(args: dict[str, Any]) -> dict[str, Any]:
    """Edit a skill: replace the procedure body, the whole document, or the frontmatter.

    A **builtin** is read-only; pass `fork: true` to copy it into your own skills root and
    edit the copy. Every write snapshots a new version first, so this is reversible.
    """
    gate = _level_gate(CONTROL_NEED_SKILLS)
    if gate:
        return gate
    slug = str(args.get("slug") or "").strip()
    if not slug:
        return {"ok": False, "error": "slug is required"}
    if _needs_approval(CONTROL_NEED_SKILLS):
        return proposals.propose(
            _store(),
            _session_id(),
            tool="skill_update",
            args={**args, "slug": slug},
            summary=f"update skill '{slug}'",
        )
    return _apply_skill_update({**args, "slug": slug})


def _apply_skill_update(args: dict[str, Any]) -> dict[str, Any]:
    slug = str(args.get("slug") or "").strip()
    if not slug:
        return {"ok": False, "error": "slug is required"}
    store = skill_store()
    current = store.get(slug)
    if current is None:
        return {"ok": False, "error": f"no such skill: {slug}"}
    if current.get("error"):
        return {"ok": False, "error": current["error"]}
    try:
        if str(args.get("text") or "").strip():
            doc = store.update(
                slug, str(args["text"]), note=str(args.get("note") or ""),
                fork=bool(args.get("fork", False)),
            )
        elif str(args.get("body") or "").strip() or _has_front_edits(args):
            front = _merge_front(current.get("frontmatter") or {}, args)
            body = str(args.get("body") or current.get("body") or "")
            doc = store.update(
                slug,
                skill_schema.render(front, body),
                note=str(args.get("note") or "edited from chat"),
                # NOT an implicit fork: editing a builtin must refuse unless the caller
                # asked to copy it, or the read-only rule silently means nothing.
                fork=bool(args.get("fork", False)),
            )
        else:
            return {"ok": False, "error": "provide text, body, or frontmatter fields to change"}
    except skill_schema.SkillError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        log.exception("skill_update failed")
        return {"ok": False, "error": f"could not update the skill: {exc}"}
    return {"ok": True, "updated": True, "skill": _skill_summary(doc)}


proposals.register_applier("skill_update", _apply_skill_update)


def _has_front_edits(args: dict[str, Any]) -> bool:
    return any(
        args.get(key) is not None
        for key in ("description", "tags", "allowed_tools", "discoverable")
    )


def _merge_front(front: dict[str, Any], args: dict[str, Any]) -> skill_schema.SkillFrontmatter:
    data = dict(front or {})
    for key in ("description", "tags", "allowed_tools", "discoverable"):
        if args.get(key) is not None:
            data[key] = args[key]
    requires = data.get("requires") or {}
    return skill_schema.SkillFrontmatter(
        name=str(data.get("name") or ""),
        description=str(data.get("description") or ""),
        version=int(data.get("version") or 1) + 1,
        tags=tuple(data.get("tags") or ()),
        discoverable=bool(data.get("discoverable", True)),
        allowed_tools=tuple(data.get("allowed_tools") or ()),
        references=tuple(data.get("references") or ()),
        model=str(data.get("model") or "main"),
        requires={k: tuple(v or ()) for k, v in requires.items()},
        schedule=str(data.get("schedule") or ""),
        deliver=tuple(data.get("deliver") or ()),
        extra=dict(data.get("extra") or {}),
    )


def _apply_skill_delete(args: dict[str, Any]) -> dict[str, Any]:
    return skill_store().delete(str(args.get("slug") or ""))


proposals.register_applier("skill_delete", _apply_skill_delete)


def t_skill_delete(args: dict[str, Any]) -> dict[str, Any]:
    """Propose deleting a user skill. It moves to ``.trash`` (recoverable); a builtin
    cannot be deleted, only disabled. Needs approval — this is the one destructive skill
    action."""
    gate = _level_gate(CONTROL_NEED_SKILLS)
    if gate:
        return gate
    slug = str(args.get("slug") or "").strip()
    if not slug:
        return {"ok": False, "error": "slug is required"}
    doc = skill_store().get(slug)
    if doc is None:
        return {"ok": False, "error": f"no such skill: {slug}"}
    if doc.get("source") == "builtin":
        return {
            "ok": False,
            "error": "a builtin is read-only; disable it instead of deleting it",
        }
    return proposals.propose(
        _store(),
        _session_id(),
        tool="skill_delete",
        args={"slug": slug},
        summary=f"delete skill '{slug}' (moved to .trash)",
    )


def t_skill_distill(args: dict[str, Any]) -> dict[str, Any]:
    """Turn a finished run into a draft skill you can follow next time.

    Deterministic — no model call, so it cannot invent a step the run did not take. The
    draft is created with ``discoverable: false`` and tagged ``distilled``, so it exists
    without costing prompt tokens until someone decides it is general enough to show.
    """
    gate = _level_gate(CONTROL_NEED_SKILLS)
    if gate:
        return gate
    from ...agent.store import session_store

    sid = str(args.get("session_id") or "").strip()
    if not sid:
        return {"ok": False, "error": "session_id is required"}
    doc = session_store().get(sid)
    if doc is None:
        return {"ok": False, "error": f"no such session: {sid}"}
    brief = doc.get("brief") or {}
    title = str(brief.get("title") or "Research run")[:80]
    objective = str(brief.get("objective") or "").strip()
    steps = [s for s in (doc.get("steps") or []) if s.get("tool")]
    tools_used: list[str] = []
    for step in steps:
        tool = str(step.get("tool"))
        if tool and tool not in tools_used:
            tools_used.append(tool)
    report = str(doc.get("report") or "").strip()
    slug = _slugify(f"{title}-runbook")
    lines = [
        f"# {title}",
        "",
        f"Distilled from session `{sid}`" + (f" — objective: {objective}" if objective else ""),
        "",
        "## What this run did",
        "",
    ]
    if tools_used:
        lines += [f"- `{tool}`" for tool in tools_used[:20]]
    else:
        lines.append("- (the run recorded no tool calls)")
    lines += ["", "## What it concluded", ""]
    lines.append(report[:2000] if report else "(the run produced no report)")
    lines += [
        "",
        "## Rules",
        "",
        "- Repeat the checks above in the same order; they are what produced this result.",
        "- Do not report a number a tool did not return.",
        "- If a step's tool is no longer available, say so instead of substituting one.",
    ]
    front = skill_schema.SkillFrontmatter(
        name=slug,
        description=f"Repeat the work of \"{title}\"."[:200],
        version=1,
        tags=("distilled",),
        discoverable=False,
        allowed_tools=tuple(tools_used[:20]),
        model="main",
    )
    text = skill_schema.render(front, "\n".join(lines))
    try:
        created = skill_store().create(
            slug, text, note=f"distilled from {sid}", author="agent"
        )
    except skill_schema.SkillError as exc:
        # A repeat distillation should update rather than fail.
        if "already exists" in str(exc):
            try:
                created = skill_store().update(slug, text, note=f"re-distilled from {sid}")
            except Exception as inner:  # noqa: BLE001
                return {"ok": False, "error": f"could not distill: {inner}"}
        else:
            return {"ok": False, "error": str(exc)}
    return {
        "ok": True,
        "skill": _skill_summary(created),
        "discoverable": False,
        "note": "The draft is hidden from the prompt catalogue until it is made discoverable.",
    }


# ------------------------------------------------------------------------ jobs --


def _job_summary(job: dict) -> dict[str, Any]:
    return {
        "id": job.get("id", ""),
        "name": job.get("name", ""),
        "enabled": bool(job.get("enabled", True)),
        "job_kind": job.get("job_kind", ""),
        "schedule": job.get("schedule_label", ""),
        "next_run_iso": job.get("next_run_iso", ""),
        "last_status": job.get("last_status", ""),
        "last_run_iso": job.get("last_run_iso", ""),
        "error_streak": job.get("error_streak", 0),
        "skills": list(job.get("skills") or []),
    }


def t_job_list(args: dict[str, Any]) -> dict[str, Any]:
    """List scheduled jobs with their cadence, next fire and last status.

    Use this before creating a duplicate: two jobs running the same brief is a duplicate
    model spend, and it looks like one job with erratic timing.
    """
    rows = job_store().list(include_disabled=bool(args.get("include_disabled", True)))
    return {
        "count": len(rows),
        "jobs": [_job_summary(job) for job in rows],
        "stats": job_store().stats(),
    }


def _job_payload(args: dict[str, Any]) -> dict[str, Any]:
    payload = args.get("payload")
    if isinstance(payload, dict) and payload:
        return payload
    kind = str(args.get("job_kind") or "report").lower()
    if kind == "report":
        return {"kind": str(args.get("report_kind") or "morning")}
    if kind == "skill":
        return {"prompt": str(args.get("prompt") or "")}
    if kind == "command":
        return {"command": str(args.get("command") or "")}
    if kind == "plan":
        return {"plan_id": str(args.get("plan_id") or "")}
    return {}


def t_job_create(args: dict[str, Any]) -> dict[str, Any]:
    """Schedule work: a report, a skill/prompt task, a DAG plan, or a plugin command.

    Schedules include `interval` ('6h'), `cron` ('0 13 * * 1-5' + a timezone), `once`
    (ISO-8601), and `market_close` ('week_end+30m'). A `command` job is proposed, not
    applied. Everything else applies immediately and can be paused from here.
    """
    gate = _level_gate(CONTROL_NEED_JOBS)
    if gate:
        return gate
    job_kind = str(args.get("job_kind") or "report").strip().lower()
    raw = {
        "name": str(args.get("name") or "").strip(),
        "schedule_kind": str(args.get("schedule_kind") or "interval"),
        "schedule_expr": str(args.get("schedule_expr") or "24h"),
        "timezone": str(args.get("timezone") or ""),
        "job_kind": job_kind,
        "payload": _job_payload({**args, "job_kind": job_kind}),
        "skills": list(args.get("skills") or []),
        "tool_allowlist": list(args.get("tool_allowlist") or []),
        "catch_up": bool(args.get("catch_up", False)),
        "model": str(args.get("model") or ""),
        "enabled": bool(args.get("enabled", True)),
    }
    if job_kind == "command" or _needs_approval(CONTROL_NEED_JOBS):
        return proposals.propose(
            _store(),
            _session_id(),
            tool="job_create",
            args={"job": raw},
            summary=f"schedule plugin command '{raw['payload'].get('command')}'",
        )
    try:
        spec = job_schemas.build(raw)
    except JobError as exc:
        return {"ok": False, "error": str(exc)}
    job = job_store().create(spec)
    return {"ok": True, "created": True, "job": _job_summary(job)}


def _apply_job_create(args: dict[str, Any]) -> dict[str, Any]:
    spec = job_schemas.build(dict(args.get("job") or {}))
    return {"job": _job_summary(job_store().create(spec))}


proposals.register_applier("job_create", _apply_job_create)


def t_job_update(args: dict[str, Any]) -> dict[str, Any]:
    """Change a job: its cadence, its prompt, its skills, or whether it is enabled.

    A schedule change re-anchors the next fire from now, so "every 6h" edited at noon does
    not immediately fire because the old anchor was midnight.
    """
    gate = _level_gate(CONTROL_NEED_JOBS)
    if gate:
        return gate
    job_id = str(args.get("job_id") or "").strip()
    if not job_id:
        return {"ok": False, "error": "job_id is required"}
    if _needs_approval(CONTROL_NEED_JOBS):
        return proposals.propose(
            _store(),
            _session_id(),
            tool="job_update",
            args={**args, "job_id": job_id},
            summary=f"change job '{job_id}'",
        )
    return _apply_job_update({**args, "job_id": job_id})


def _apply_job_update(args: dict[str, Any]) -> dict[str, Any]:
    job_id = str(args.get("job_id") or "").strip()
    if not job_id:
        return {"ok": False, "error": "job_id is required"}
    patch: dict[str, Any] = {}
    for key in ("name", "schedule_kind", "schedule_expr", "timezone", "job_kind", "skills",
                "tool_allowlist", "catch_up", "model", "enabled", "max_runtime_s"):
        if args.get(key) is not None:
            patch[key] = args[key]
    payload = _job_payload({**args, "job_kind": args.get("job_kind") or ""})
    if payload:
        patch["payload"] = payload
    if not patch:
        return {"ok": False, "error": "nothing to change"}
    try:
        job = job_store().update(job_id, patch)
    except JobError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "updated": True, "job": _job_summary(job)}


proposals.register_applier("job_update", _apply_job_update)


def t_job_pause(args: dict[str, Any]) -> dict[str, Any]:
    """Pause or resume a job. Its run history is untouched; resuming schedules the next
    fire from now."""
    gate = _level_gate(CONTROL_NEED_JOBS)
    if gate:
        return gate
    job_id = str(args.get("job_id") or "").strip()
    enabled = bool(args.get("enabled", False))
    if not job_id:
        return {"ok": False, "error": "job_id is required"}
    try:
        job = job_store().set_enabled(job_id, enabled)
    except JobError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "job": _job_summary(job)}


def t_job_run_now(args: dict[str, Any]) -> dict[str, Any]:
    """Fire a job immediately without moving its cadence (a one-off test run)."""
    gate = _level_gate(CONTROL_NEED_JOBS)
    if gate:
        return gate
    job_id = str(args.get("job_id") or "").strip()
    if not job_id:
        return {"ok": False, "error": "job_id is required"}
    try:
        from ...main import agent_scheduler

        run_id = agent_scheduler.fire_now(job_id)
    except KeyError:
        return {"ok": False, "error": f"no such job: {job_id}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"could not start the job: {exc}"}
    return {"ok": True, "run_id": run_id, "job_id": job_id, "note": "poll with list_runs"}


def t_job_delete(args: dict[str, Any]) -> dict[str, Any]:
    """Delete a job (soft: it stops firing, the row and its run history survive)."""
    gate = _level_gate(CONTROL_NEED_JOBS)
    if gate:
        return gate
    job_id = str(args.get("job_id") or "").strip()
    if not job_id:
        return {"ok": False, "error": "job_id is required"}
    try:
        return {"ok": True, **job_store().delete(job_id)}
    except JobError as exc:
        return {"ok": False, "error": str(exc)}


def t_rerun_session(args: dict[str, Any]) -> dict[str, Any]:
    """Re-run a session (a failed brief, a research run) in the background.

    The original session is the reference for the diagnosis; this starts a fresh run with
    the same brief and returns immediately. Refused when the session is already running.
    """
    gate = _level_gate(CONTROL_NEED_JOBS)
    if gate:
        return gate
    from ...agent.store import session_store

    sid = str(args.get("session_id") or "").strip()
    if not sid:
        return {"ok": False, "error": "session_id is required"}
    doc = session_store().get(sid)
    if doc is None:
        return {"ok": False, "error": f"no such session: {sid}"}
    kind = str(doc.get("kind") or "research")
    # Re-running a session runs the RESEARCH agent over it. That is only right for sessions the
    # research agent produced. An economy report has its own loop, and running the research agent
    # over one overwrites its report with a universe-research report (it happened once, from this
    # tool). Briefs have their own launchers; a chat turn is not a run at all.
    if kind == "economy":
        return {
            "ok": False,
            "error": (
                "an economy report is written by its own loop, not the research agent. Start "
                "a new one with run_economy_report — re-running this session would overwrite "
                "its report."
            ),
        }
    if kind not in ("research", "panel_member", "job"):
        return {
            "ok": False,
            "error": (
                f"'{kind}' sessions are not re-run in place; start a new one with the matching "
                "tool (run_morning_brief, run_weekly_brief, run_portfolio_review, "
                "run_crypto_brief, run_economy_report)."
            ),
        }
    try:
        from ...main import _start_session

        started = bool(_start_session(sid))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"could not start the run: {exc}"}
    if not started:
        return {"ok": False, "error": "that session is already running"}
    return {"ok": True, "session_id": sid, "started": True, "note": "poll with report_status"}


def _store():
    """The session store, resolved at call time (tests patch the factory)."""
    from ...agent.store import session_store

    return session_store()


__all__ = [
    "CONFIG_ALLOWLIST",
    "t_config_get",
    "t_config_set",
    "t_job_create",
    "t_job_delete",
    "t_job_list",
    "t_job_pause",
    "t_job_run_now",
    "t_job_update",
    "t_rerun_session",
    "t_self_describe",
    "t_skill_create",
    "t_skill_delete",
    "t_skill_distill",
    "t_skill_update",
    "t_system_health",
]
