"""Request/run context for audit attribution (audit plan §4.1).

A single :class:`contextvars.ContextVar` carries "who is this call for" down the
stack. That is what lets the HTTP layer attribute a news fetch to the research
session that triggered it, and lets an LLM call record which pass it belongs to
(``brief`` / ``critic`` / ``debate:bull`` / …), without threading ``session_id``
through ~40 function signatures.

``contextvars`` (not ``threading.local``) is the deliberate choice: it follows the
logical call chain into an ``asyncio`` task, and a nested ``with`` restores the
previous context on exit. **A plain thread does not inherit it** — neither
``threading.Thread`` nor ``ThreadPoolExecutor`` — so a producer that hands work to a
worker must snapshot the context first (``contextvars.copy_context().run`` in the
submitting thread). ``capabilities._with_timeout`` does exactly that.

Usage:
    from app.audit.context import audit_context, current_context_row
    with audit_context(session_id=sid, role="critic"):
        ...   # every audit row written here inherits session_id + role
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import asdict, dataclass, field, replace
from typing import Any

#: Fields the context can carry. Kept deliberately small and flat: every one is
#: copied onto the audit row, so adding a field means adding a column.
_FIELDS = (
    "session_id",
    "parent_id",
    "plan_id",
    "role",
    "round",
    "caller",
    # The prompt registry is versioned per template; the ledger row must name the version
    # actually used, or the exporter's `prompts.json` has nothing to reconstruct.
    "prompt_id",
    "prompt_version",
)


@dataclass(frozen=True)
class AuditContext:
    """Immutable attribution attached to every audited event on this stack."""

    session_id: str = ""
    parent_id: str = ""
    plan_id: str = ""
    role: str = ""
    round: int = 0
    caller: str = ""
    prompt_id: str = ""
    prompt_version: int = 0
    #: Free-form extras a specific writer wants to remember. Never persisted
    #: directly: a writer must promote anything it needs into a real column.
    extra: Mapping[str, Any] = field(default_factory=dict)

    def merged(self, **fields: Any) -> AuditContext:
        """A copy with ``fields`` overridden (unknown keys go to ``extra``)."""
        known = {k: v for k, v in fields.items() if k in _FIELDS}
        extras = {k: v for k, v in fields.items() if k not in _FIELDS}
        base = replace(self, **known) if known else self
        if extras:
            merged_extra = dict(self.extra)
            merged_extra.update(extras)
            base = replace(base, extra=merged_extra)
        return base

    def as_row(self) -> dict[str, Any]:
        """The subset that maps onto audit columns (extras dropped)."""
        out = asdict(self)
        out.pop("extra", None)
        return out


_EMPTY = AuditContext()

#: The live context. ``default=_EMPTY`` means an unattributed call (startup, a
#: CLI script, a unit test) still records — just with blank attribution.
_CURRENT: ContextVar[AuditContext] = ContextVar("axiom_audit_context", default=_EMPTY)


def current_context() -> AuditContext:
    """The context in force on this thread/task (never None)."""
    return _CURRENT.get()


def current_context_row() -> dict[str, Any]:
    """``current_context().as_row()`` — what the store merges into its columns."""
    return _CURRENT.get().as_row()


def set_context(**fields: Any) -> Token:
    """Set fields on the context; returns the token for :func:`reset_context`.

    Prefer :func:`audit_context` (a context manager). This pair exists for the
    runner, which opens a context around a whole run and must close it in a
    ``finally`` even when the run raises.
    """
    return _CURRENT.set(_CURRENT.get().merged(**fields))


def reset_context(token: Token) -> None:
    """Restore the context saved by :func:`set_context`."""
    _CURRENT.reset(token)


@contextmanager
def audit_context(**fields: Any) -> Iterator[AuditContext]:
    """Scope an attribution context; restores the previous one on exit.

    Nested use is the point: a session context (``session_id``) wraps the whole
    run, and each pass narrows it (``role="debate:bull"``, ``round=2``) without
    losing the session id it inherited.
    """
    token = _CURRENT.set(_CURRENT.get().merged(**fields))
    try:
        yield _CURRENT.get()
    finally:
        _CURRENT.reset(token)
