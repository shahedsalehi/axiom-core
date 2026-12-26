"""Types for the capability plane.

A :class:`Capability` is a callable the agent may invoke; :class:`CapabilityMeta`
is the policy metadata the harness consults *before* invoking it. They are separate
because the same callable can be reachable through more than one surface (the agent
loop, a skill's allowlisted subset, an MCP export) with different policy attached.

``CapabilityContext`` is deliberately thin: the session id and actor are all a tool
may need to attribute its own writes. Anything richer would tempt a tool to reach
into the runner.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


class CapabilityError(RuntimeError):
    """Base error for the capability plane."""


class UnknownCapability(CapabilityError, ValueError):
    """Raised when a name is not in the registry.

    Also a ``ValueError`` because the pre-capability dispatcher raised that for an
    unknown tool, and callers (and tests) still catch it. Being both means neither
    contract regresses.
    """


class CapabilityTimeout(CapabilityError):
    """Raised when a handler exceeds its ``timeout_s``.

    The worker thread is abandoned rather than killed (Python cannot kill a thread).
    Handlers that hold a socket are expected to have their own timeout too; this is a
    backstop so one hung call cannot pin a whole research run.
    """

    def __init__(self, name: str, seconds: float) -> None:
        super().__init__(f"tool '{name}' exceeded its {seconds:g}s timeout")
        self.name = name
        self.seconds = seconds


@dataclass(frozen=True)
class CapabilityMeta:
    """Policy metadata for one capability.

    Defaults are the *safe* end: an unknown capability is assumed to mutate and to be
    expensive, because assuming otherwise is how an unreviewed plugin gets to trade.
    """

    category: str = "research"
    mutates: bool = False
    cost: str = "moderate"          # cheap | moderate | expensive
    timeout_s: float = 180.0
    never_skip_dup: bool = False
    self_config: bool = False
    permissions: tuple[str, ...] = ()

    #: How many characters of this tool's *result* a loop may embed in the conversation.
    #: 0 means "use the caller's default" (research 1,800 / chat 4,000). Tools whose payload
    #: IS the answer — a report, a skill body, a diagnosis — set a larger value, because
    #: truncating them makes the model say "the rest isn't available to me" about something
    #: it was handed in full.
    result_chars: int = 0

    #: ``((arg_name, threshold), ...)`` — a HITL gate trips when the argument's count
    #: (``len()`` for lists, the value itself for ints) reaches the threshold.
    gate: tuple[tuple[str, int], ...] = ()
    #: Human label used in the gate's reason text ("large Monte Carlo run").
    gate_label: str = ""

    def as_dict(self) -> dict[str, Any]:
        """JSON-safe projection (the API and the agent's ``self_describe`` read this)."""
        return {
            "category": self.category,
            "mutates": self.mutates,
            "cost": self.cost,
            "timeout_s": self.timeout_s,
            "never_skip_dup": self.never_skip_dup,
            "self_config": self.self_config,
            "permissions": list(self.permissions),
            "result_chars": self.result_chars,
            "gate": [{"arg": a, "at": n} for a, n in self.gate],
            "gate_label": self.gate_label,
        }


@dataclass(frozen=True)
class CapabilityContext:
    """Ambient facts a handler may need. Never a channel for behaviour."""

    session_id: str = ""
    actor: str = ""
    source: str = "agent"           # agent | chat | job | plan | api
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Capability:
    """A registered callable plus its metadata."""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any]], Any]
    meta: CapabilityMeta
    source: str = "core"            # core | plugin:<slug>
