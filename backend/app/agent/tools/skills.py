"""Skill tools: discover a procedure, read it, activate it.

Four read-only tools, deliberately. Authoring a skill is a *self-configuration* action
(P3), gated by the ladder; these only let the model find and follow a procedure the
operator already trusts.

Activation is a contract between this module and the loop:

    t_use_skill({"slug": "..."}) -> {"ok": True, "activate": "slug", "body": "...",
                                     "allowed_tools": [...], ...}

The tool cannot narrow its own tool list — it is running inside a turn that already
received schemas. So it returns the intent and the **loop** applies it for the next round
(runner and chat both do). Keeping it that way means activation is a step in the audit
trail rather than a hidden mutation of process state.
"""

from __future__ import annotations

import logging
from typing import Any

from ...skills.store import skill_store
from ...skills.schema import SkillError

log = logging.getLogger("axiom.agent.tools.skills")


def _summary(row: dict) -> dict[str, Any]:
    front = row.get("frontmatter") or {}
    return {
        "slug": row.get("slug", ""),
        "name": row.get("name", ""),
        "description": row.get("description", ""),
        "source": row.get("source", ""),
        "enabled": bool(row.get("enabled", True)),
        "version": row.get("version", 1),
        "tags": list(row.get("tags") or []),
        "discoverable": bool(front.get("discoverable", True)),
        "allowed_tools": list(front.get("allowed_tools") or []),
    }


def t_list_skills(args: dict[str, Any]) -> dict[str, Any]:
    """List the skill library: what exists, where it came from, and what it needs."""
    store = skill_store()
    try:
        store.refresh()
    except Exception:  # noqa: BLE001 — a broken root must not break the listing tool
        log.debug("skills refresh failed during list_skills", exc_info=True)
    rows = store.list()
    source = str(args.get("source") or "").strip()
    tag = str(args.get("tag") or "").strip()
    if source:
        rows = [r for r in rows if r.get("source") == source]
    if tag:
        rows = [r for r in rows if tag in (r.get("tags") or [])]
    return {
        "count": len(rows),
        "skills": [_summary(row) for row in rows],
        "note": (
            "Activate one with use_skill(slug). Disabled skills are listed but cannot be "
            "activated."
        ),
    }


def t_read_skill(args: dict[str, Any]) -> dict[str, Any]:
    """Read one skill in full: its procedure, requirements and bundled files."""
    slug = str(args.get("slug") or "").strip()
    if not slug:
        return {"ok": False, "error": "slug is required"}
    doc = skill_store().get(slug)
    if doc is None:
        return {"ok": False, "error": f"no such skill: {slug}"}
    if doc.get("error"):
        return {"ok": False, "slug": slug, "error": doc["error"], "path": doc.get("path", "")}
    front = doc.get("frontmatter") or {}
    return {
        "ok": True,
        "slug": slug,
        "source": doc.get("source", ""),
        "version": doc.get("version", 1),
        "enabled": bool(doc.get("enabled", True)),
        "description": front.get("description", ""),
        "tags": list(front.get("tags") or []),
        "allowed_tools": list(front.get("allowed_tools") or []),
        "references": list(front.get("references") or []),
        "requires": front.get("requires") or {},
        "preflight": doc.get("preflight") or {"ok": True, "missing": {}},
        "preflight_reason": doc.get("preflight_reason", ""),
        "body": doc.get("body", ""),
        "files": doc.get("files") or [],
    }


def t_read_skill_file(args: dict[str, Any]) -> dict[str, Any]:
    """Read one bundled reference file from a skill (only when its body points at it)."""
    slug = str(args.get("slug") or "").strip()
    relpath = str(args.get("path") or "").strip()
    if not slug or not relpath:
        return {"ok": False, "error": "slug and path are required"}
    try:
        payload = skill_store().read_file(slug, relpath)
    except SkillError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, **payload}


def t_use_skill(args: dict[str, Any]) -> dict[str, Any]:
    """Activate a procedure for this session (the loop applies the narrowing).

    Refuses when the skill is disabled, missing, unreadable, or its declared
    requirements are unmet — naming exactly what is missing, because "it did not work"
    is not actionable for a model or a person.
    """
    slug = str(args.get("slug") or "").strip()
    if not slug:
        return {"ok": False, "error": "slug is required"}
    store = skill_store()
    doc = store.get(slug)
    if doc is None:
        return {"ok": False, "error": f"no such skill: {slug}"}
    if doc.get("error"):
        return {"ok": False, "slug": slug, "error": doc["error"]}
    if not doc.get("enabled", True):
        return {
            "ok": False,
            "slug": slug,
            "error": f"'{slug}' is disabled; enable it on the Skills page first",
        }
    pre = doc.get("preflight") or {}
    if not pre.get("ok", True):
        return {
            "ok": False,
            "slug": slug,
            "error": doc.get("preflight_reason") or "requirements are not met",
            "missing": pre.get("missing") or {},
        }
    front = doc.get("frontmatter") or {}
    return {
        "ok": True,
        "activate": slug,
        "slug": slug,
        "version": doc.get("version", 1),
        "body": doc.get("body", ""),
        "allowed_tools": list(front.get("allowed_tools") or []),
        "references": list(front.get("references") or []),
        "files": [f.get("name") for f in (doc.get("files") or [])],
        "note": (
            "This procedure is now active. Its allowlist narrows the tools for the rest "
            "of this session; read a bundled file with read_skill_file(slug, path)."
        ),
    }


__all__ = [
    "t_list_skills",
    "t_read_skill",
    "t_read_skill_file",
    "t_use_skill",
]
