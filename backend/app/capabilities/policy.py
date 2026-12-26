"""Policy predicates derived from :mod:`app.capabilities.metadata`.

Everything here is a pure function over the metadata table. Nothing in this module
touches a session, a database, or the network — which is what makes the whole tool
policy unit-testable without booting the app.

The four derived views replace hand-maintained lists that had already drifted:

``mutating_tools()``          replaced ``axiom_mcp/curation.MUTATING``
``never_skip_duplicates()``   replaced ``runner._NEVER_SKIP_DUPLICATES``
``gate_reason()``             replaced the body of ``runner._hitl_gate``
``schemas(allow=…)``          replaces ad-hoc filtering in the econ report and will
                              back a skill's ``allowed-tools`` in a later phase
"""

from __future__ import annotations

from typing import Any, Iterable

from .metadata import CAPABILITIES, metadata_for

#: The self-configuration ladder, lowest first. P3 reads these; declared here so the
#: vocabulary lives with the rest of the policy rather than in a router.
SELF_CONFIG_LEVELS: tuple[str, ...] = ("off", "skills", "jobs", "code")

#: Approval modes for self-configuration (P3). Skills and jobs apply immediately; code
#: proposes. ``none`` exists for a single-user install that wants full autonomy.
APPROVAL_MODES: tuple[str, ...] = ("code", "all", "none")

#: Argument names whose count is humanised in a gate reason.
_UNITS = {
    "n_sims": "sims",
    "n_windows": "windows",
    "values": "values",
    "symbols": "symbols",
    "universe": "symbols",
}


def _plugin_meta() -> dict[str, Any]:
    """Plugin-provided capabilities, resolved lazily to avoid an import cycle."""
    try:
        from .registry import plugin_capabilities

        return plugin_capabilities()
    except Exception:  # noqa: BLE001 — policy must work before the registry is importable
        return {}


def mutating_tools() -> frozenset[str]:
    """Every capability that changes state outside the process.

    Core tools come from the metadata table; plugin tools from the live registry, so the
    answer matches what the dispatcher would actually run. MCP may never export one of
    these, and a job with an empty tool allowlist still must not call one by accident.
    """
    core = {name for name, meta in CAPABILITIES.items() if meta.mutates}
    plugin = {name for name, cap in _plugin_meta().items() if cap.meta.mutates}
    return frozenset(core | plugin)


def never_skip_duplicates() -> frozenset[str]:
    """Catalogue/poll tools whose payload *is* the answer.

    Skipping a repeat call would hand back a 400-char excerpt instead of the list — the
    worst shape of the agent loop, already fixed once in this repo.
    """
    core = {name for name, meta in CAPABILITIES.items() if meta.never_skip_dup}
    plugin = {name for name, cap in _plugin_meta().items() if cap.meta.never_skip_dup}
    return frozenset(core | plugin)


def expensive_tools() -> frozenset[str]:
    core = {name for name, meta in CAPABILITIES.items() if meta.cost == "expensive"}
    plugin = {name for name, cap in _plugin_meta().items() if cap.meta.cost == "expensive"}
    return frozenset(core | plugin)


def self_config_tools() -> frozenset[str]:
    """Tools that change Axiom itself (P3). Gated by the ladder, not by the metadata."""
    return frozenset(name for name, meta in CAPABILITIES.items() if meta.self_config)


def count_of(value: Any) -> int:
    """The "size" of a gate argument: the number itself, or a container's length."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return len(value)  # type: ignore[arg-type]
    except TypeError:
        return 0


def result_chars_for(name: str, default: int) -> int:
    """How many characters of ``name``'s result a loop may embed.

    Tools whose payload *is* the answer (a report, a skill body, a diagnosis) declare a
    larger budget than the loop's default. Without this, a chat asked to read an 18 KB brief
    received the first 4 KB and told the user, correctly, that the rest was not available to
    it — even though the tool had returned every character.
    """
    declared = metadata_for(name).result_chars
    return int(declared) if declared and declared > 0 else int(default)


def level_allows(level: str, need: str) -> bool:
    """Whether ``level`` on the self-config ladder includes ``need``.

    Ordered, not set-based: ``jobs`` implies ``skills``. An unknown value allows nothing,
    because the failure mode of guessing is handing the agent more than the operator chose.
    """
    try:
        return SELF_CONFIG_LEVELS.index(str(level or "").strip().lower()) >= (
            SELF_CONFIG_LEVELS.index(str(need or "").strip().lower())
        )
    except ValueError:
        return False


def approval_required(mode: str, need: str) -> bool:
    """Whether a change at ``need`` requires a proposal under ``mode``.

    ``code`` (default): only code-level changes wait. ``all``: everything waits.
    ``none``: nothing does — an explicit choice for a single-user install.
    """
    resolved = str(mode or "code").strip().lower()
    if resolved == "all":
        return True
    if resolved == "none":
        return False
    return str(need or "").strip().lower() == "code"


def gate_reason(name: str, args: dict[str, Any] | None, *, enabled: bool = True) -> str:
    """A human-readable reason this call needs approval, or ``""``.

    Reproduces the old ``_hitl_gate`` thresholds exactly, including the two branches
    that were dead because they named tools that do not exist (``basket``/``screen``);
    those now work under their real names (``diversified_basket``/``market_screen``).
    """
    if not enabled:
        return ""
    meta = metadata_for(name)
    if not meta.gate:
        return ""
    payload = args or {}
    for arg, threshold in meta.gate:
        n = count_of(payload.get(arg))
        if n >= threshold:
            unit = _UNITS.get(arg, arg.replace("_", " "))
            label = meta.gate_label or name.replace("_", " ")
            return f"{label} ({n} {unit})"
    return ""


def allowed(names: Iterable[str] | None, universe: Iterable[str]) -> tuple[str, ...]:
    """Ordered intersection of ``names`` with ``universe``.

    Order comes from ``universe`` (the registry order), never from the caller: a
    skill's allowlist must not be able to reorder the prompt. Unknown names are
    dropped here; validation (refusing a typo) happens at skill load time.
    """
    if names is None:
        return tuple(universe)
    wanted = set(names)
    return tuple(n for n in universe if n in wanted)


__all__ = [
    "APPROVAL_MODES",
    "SELF_CONFIG_LEVELS",
    "allowed",
    "approval_required",
    "count_of",
    "expensive_tools",
    "gate_reason",
    "level_allows",
    "mutating_tools",
    "never_skip_duplicates",
    "result_chars_for",
    "self_config_tools",
]
