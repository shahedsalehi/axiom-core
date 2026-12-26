"""Proposals: a change the agent may describe but not make.

The policy decision (2026-10-20) is proportional friction: **skills and jobs apply
immediately** because text and rows are reversible in one call; **plugin code, settings and
deletions** wait for a human.

A proposal reuses the session's existing ``pending`` slot — the same field the research
loop's HITL gate writes and ``POST /api/agent/sessions/{sid}/approve`` resolves — so there
is one approval mechanism in the product rather than a second one invented for this phase.
The difference is what resolution *does*: a HITL approval releases a blocked tool call; a
proposal approval **applies the change** through the registered applier.

Deliberately not stored: the callable. The pending document carries the tool name and its
arguments; :data:`_APPLIERS` is the code-side map. A proposal therefore survives a restart
and can be approved from another process without pickling anything.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

log = logging.getLogger("axiom.agent.proposals")

PROPOSAL = "proposal"

#: tool name -> callable(args) -> result dict. Registered by the tool modules.
_APPLIERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {}


class ProposalError(RuntimeError):
    """A proposal could not be created or applied."""


def register_applier(tool: str, fn: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
    """Register how to apply an approved proposal for ``tool``."""
    _APPLIERS[str(tool)] = fn


def applier_for(tool: str) -> Callable[[dict[str, Any]], dict[str, Any]] | None:
    return _APPLIERS.get(str(tool))


def propose(
    store: Any,
    session_id: str,
    *,
    tool: str,
    args: dict[str, Any],
    summary: str,
    requested_by: str = "agent",
) -> dict[str, Any]:
    """Record a pending proposal on the session and return the tool's answer.

    The session's **status is left alone**: a chat turn that ended with a proposal is still
    a finished turn, and flipping it to ``awaiting_approval`` here would be overwritten by
    the turn's own persistence a moment later (the bug this ordering avoids).
    """
    if session_id:
        pending = {
            "kind": PROPOSAL,
            "tool": str(tool),
            "args": dict(args),
            "summary": str(summary)[:2000],
            "requested_at": time.time(),
            "requested_by": requested_by,
            "status": "pending",
        }
        try:
            store.update(session_id, pending=pending)
        except Exception as exc:  # noqa: BLE001 — a proposal that cannot be stored must say so
            raise ProposalError(f"could not record the proposal: {exc}") from exc
    return {
        "ok": False,
        "pending": True,
        "proposal": {
            "tool": tool,
            "args": args,
            "summary": summary,
            "how_to_approve": (
                "POST /api/agent/sessions/{sid}/approve with "
                "{{\"action\": \"approve\"}} — or \"reject\"".format(sid=session_id or "<session>")
            ),
        },
        "message": (
            "This change needs your approval. It has been recorded as a proposal; nothing "
            "has been applied yet."
        ),
    }


def pending_of(store: Any, session_id: str) -> dict[str, Any] | None:
    """The session's pending proposal, or None (a HITL gate's pending has no ``kind``)."""
    if not session_id:
        return None
    try:
        doc = store.get(session_id) or {}
    except Exception:  # noqa: BLE001
        return None
    pending = doc.get("pending") or {}
    return pending if isinstance(pending, dict) and pending.get("kind") == PROPOSAL else None


def resolve(
    store: Any,
    session_id: str,
    verdict: str,
    *,
    actor: str = "",
) -> dict[str, Any]:
    """Approve or reject the session's proposal. Idempotent on an already-resolved one."""
    pending = pending_of(store, session_id)
    if pending is None:
        return {"ok": False, "error": "this session has no pending proposal"}
    decision = str(verdict or "").strip().lower()
    if decision in ("approve", "approved", "yes"):
        tool = str(pending.get("tool") or "")
        fn = applier_for(tool)
        if fn is None:
            return {"ok": False, "error": f"no applier is registered for '{tool}'"}
        try:
            result = fn(dict(pending.get("args") or {}))
        except Exception as exc:  # noqa: BLE001 — report, never crash the approve route
            log.exception("applying proposal %s failed", tool)
            _finish(store, session_id, {**pending, "status": "failed", "error": str(exc)})
            return {"ok": False, "tool": tool, "error": f"{type(exc).__name__}: {exc}"}
        _finish(store, session_id, {**pending, "status": "applied", "applied_by": actor})
        return {"ok": True, "decision": "approved", "tool": tool, "result": result}

    if decision in ("reject", "rejected", "no"):
        _finish(store, session_id, {**pending, "status": "rejected", "applied_by": actor})
        return {"ok": True, "decision": "rejected", "tool": pending.get("tool")}
    return {"ok": False, "error": f"unknown verdict {verdict!r}; use 'approve' or 'reject'"}


def _finish(store: Any, session_id: str, resolved: dict[str, Any]) -> None:
    """Clear ``pending`` and keep the resolved record for the audit trail."""
    try:
        store.update(
            session_id,
            pending=None,
            last_proposal={**resolved, "resolved_at": time.time()},
        )
        store.append_event(
            session_id,
            "approval",
            "Proposal {tool} {status}".format(
                tool=resolved.get("tool"), status=resolved.get("status")
            ),
        )
    except Exception:  # noqa: BLE001 — the ledger event is a courtesy
        log.debug("could not record the proposal outcome for %s", session_id, exc_info=True)


__all__ = [
    "PROPOSAL",
    "ProposalError",
    "applier_for",
    "pending_of",
    "propose",
    "register_applier",
    "resolve",
]
