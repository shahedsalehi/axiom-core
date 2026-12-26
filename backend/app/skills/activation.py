"""Activation shared by every loop that can follow a procedure.

Two loops activate skills — the research runner and the chat turn — and they must agree,
because "what may the model call while this skill is active" is a policy question, not an
implementation detail. This module is that agreement:

* :func:`resolve` validates a slug into something callable (enabled, readable, preflight
  passed), naming what is missing when it is not.
* :func:`add` records the activation and folds the skill's ``allowed-tools`` into the
  run's allowlist.
* :func:`tools` projects the schemas for the next round.
* :func:`notice` is what the model is told, in one paragraph.
* :func:`persist` stamps ``active_skills`` + ``skill_set_hash`` on the session.

The always-available set is deliberate: a skill's allowlist narrows *market* tools, but
the model must still be able to read the reference files the skill tells it to read. Without
that, level-2 progressive disclosure would be unreachable inside exactly the skills that
need it.
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("axiom.skills.activation")

#: Callable even inside an activated skill's allowlist.
ALWAYS: frozenset[str] = frozenset({"list_skills", "read_skill", "read_skill_file", "use_skill"})


def resolve(slug: str) -> dict[str, Any]:
    """Validate a slug and return the activation payload, or ``{ok: False, error}``."""
    from .store import skill_store

    clean = str(slug or "").strip()
    if not clean:
        return {"ok": False, "error": "slug is required"}
    doc = skill_store().get(clean)
    if doc is None:
        return {"ok": False, "slug": clean, "error": f"no such skill: {clean}"}
    if doc.get("error"):
        return {"ok": False, "slug": clean, "error": doc["error"]}
    if not doc.get("enabled", True):
        return {
            "ok": False,
            "slug": clean,
            "error": f"'{clean}' is disabled; enable it on the Skills page first",
        }
    pre = doc.get("preflight") or {}
    if not pre.get("ok", True):
        return {
            "ok": False,
            "slug": clean,
            "error": doc.get("preflight_reason") or "requirements are not met",
            "missing": pre.get("missing") or {},
        }
    front = doc.get("frontmatter") or {}
    return {
        "ok": True,
        "slug": clean,
        "version": doc.get("version", 1),
        "body": doc.get("body", ""),
        "allowed_tools": list(front.get("allowed_tools") or []),
        "references": list(front.get("references") or []),
        "files": [f.get("name") for f in (doc.get("files") or [])],
    }


def add(active: list[str], allow: set[str], payload: dict[str, Any]) -> bool:
    """Record one activation. Returns True when it narrowed the tool set.

    Idempotent: activating the same skill twice changes nothing, so a model looping on
    ``use_skill`` cannot grow the state.
    """
    slug = str(payload.get("slug") or payload.get("activate") or "").strip()
    if not slug or slug in active:
        return False
    active.append(slug)
    allowed = [str(tool) for tool in payload.get("allowed_tools") or [] if str(tool).strip()]
    if allowed:
        allow.update(allowed)
        return True
    return False


def tools(allow: set[str] | frozenset[str], narrowed: bool) -> list[dict[str, Any]]:
    """The schemas for the next round: full registry, or the narrowed allowlist."""
    from ..capabilities.registry import schemas
    from ..agent.tools import get_tool_schemas

    if not narrowed:
        return get_tool_schemas()
    return schemas(allow | ALWAYS)


def notice(slug: str, allow: set[str] | frozenset[str]) -> str:
    """One short message telling the model that the tool set just changed."""
    return (
        "Skill **{slug}** is now active. For the rest of this run you may call only these "
        "tools: {tools}. `read_skill`, `read_skill_file` and `list_skills` stay available "
        "for its bundled files. Follow the procedure's steps; do not invent steps it does "
        "not describe, and do not report a number a listed tool did not return.".format(
            slug=slug, tools=", ".join(sorted(allow | ALWAYS))
        )
    )


def persist(store: Any, session_id: str, active: list[str]) -> None:
    """Stamp the active set on the session. Best-effort: never fails an activation."""
    if not session_id:
        return
    try:
        from .schema import set_hash

        store.update(
            session_id,
            active_skills=list(active),
            skill_set_hash=set_hash(active),
        )
        store.append_event(session_id, "skill", "Activated: " + ", ".join(active[-3:]))
    except Exception:  # noqa: BLE001 — a metadata write must not break the turn
        log.debug("could not persist active skills for %s", session_id, exc_info=True)


__all__ = ["ALWAYS", "add", "notice", "persist", "resolve", "tools"]
