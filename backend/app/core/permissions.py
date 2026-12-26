"""Plugin permission system — capability tokens checked at call sites (T2.2).

Cooperative V1: Python import probing is NOT a security boundary.
Permissions prove *intent* and gate *our* call sites (event bus dispatch,
command invocation, strategy registration). An ungranted plugin action is
denied, logged at warning level, and surfaced as a structured denial dict
(403-equivalent) — never an escaping exception that crashes the caller.

Registry
--------
``PERMISSIONS`` is the authoritative set of capability names. Only these
strings should appear in ``plugin.json`` ``permissions`` lists; unknown
names are still stored but a warning is emitted so typos surface early.

Grant store
-----------
Grants are loaded from each plugin manifest's ``permissions`` list at load
time (the loader and :mod:`app.core.plugin_registry` call
:func:`set_grants` when they inventory manifests). Tests can mutate the
in-memory store via :func:`grant` / :func:`revoke` / :func:`revoke_all` and
inspect it via :func:`granted`.

Contextvar
----------
``current_plugin`` is set by the loader / event bus around each plugin
invocation so call sites can do ``require("some.cap")`` without threading a
slug through every frame. ``require(permission, plugin_slug=None)`` uses the
var when no slug is given.
"""

from __future__ import annotations

import contextvars
import logging
import threading

log = logging.getLogger("axiom.core.permissions")

# ---------------------------------------------------------------------------
# Registry — keep minimal: only capabilities actually used by first-party
# plugins, plus one dormant example for the spec's "agent.tools" mention.
# ---------------------------------------------------------------------------

PERMISSIONS: dict[str, str] = {
    "events.subscribe": "Subscribe to event-bus topics (receive events such as brief.completed, trade.recorded)",
    "events.publish": "Publish events onto the bus (emit custom events like risk.violation)",
    "market_data.read": "Read market data via the data layer (quotes, OHLCV, bars)",
    "data.read": "Legacy alias for market_data.read — read market data (kept for backward compatibility)",
    "files.write": "Write to plugin-owned data directory and namespaced SQLite KV store",
    "backtest.run": "Execute backtest engine runs from plugin commands or routes",
    "strategy.register": "Register @strategy classes into the backtest strategy registry",
    "data.provider": "Register @data_provider adapters into the data layer",
    "agent.tools": "Register agent tools in the capability registry and persist typed evidence packets",
    "routes.mount": "Mount dynamic HTTP routes under /api/ext/{slug}/*",
    "ui.panel": "Serve declarative UI specs at /api/plugins/{slug}/ui and appear in the Plugins sidebar",
    "jobs.register": "Register scheduled @job definitions (always created disabled until enabled by an admin)",
    "http.outbound": "Make audited outbound HTTP requests via ctx.http restricted to manifest allowed_hosts",
    "broker.paper": "Submit, modify, or cancel orders on a paper broker account via the OMS",
    "broker.live": "Submit, modify, or cancel orders on a live broker account (still requires global 30-day arming)",
}

# Contextvar tracking the plugin currently executing (set by loader / bus).
current_plugin: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "current_plugin", default=None
)

_grants: dict[str, set[str]] = {}
_lock = threading.Lock()


class PermissionDenied(PermissionError):
    """Raised by :func:`require` when a plugin lacks the requested capability."""

    def __init__(self, plugin: str, permission: str) -> None:
        super().__init__(f"plugin '{plugin}' lacks permission '{permission}'")
        self.plugin = plugin
        self.permission = permission


# ---------------------------------------------------------------------------
# Store helpers
# ---------------------------------------------------------------------------

def _warn_unknown(perms: list[str]) -> None:
    for p in perms:
        if p not in PERMISSIONS:
            log.warning("unknown permission '%s' — not in PERMISSIONS registry (typo?)", p)


def set_grants(plugin_slug: str, permissions: list[str] | tuple[str, ...] | set[str]) -> None:
    """Replace the grant set for ``plugin_slug`` (called by the loader at manifest load)."""
    slug = str(plugin_slug).strip()
    if not slug:
        return
    perms = [str(p).strip() for p in (permissions or []) if str(p).strip()]
    _warn_unknown(perms)
    with _lock:
        _grants[slug] = set(perms)


def grant(plugin_slug: str, permission: str) -> None:
    """Add one permission to ``plugin_slug`` (test helper)."""
    slug = str(plugin_slug).strip()
    perm = str(permission).strip()
    if not slug or not perm:
        return
    if perm not in PERMISSIONS:
        log.warning("granting unknown permission '%s' to '%s'", perm, slug)
    with _lock:
        _grants.setdefault(slug, set()).add(perm)


def revoke(plugin_slug: str, permission: str) -> None:
    """Remove one permission from ``plugin_slug`` (test helper)."""
    slug = str(plugin_slug).strip()
    perm = str(permission).strip()
    with _lock:
        s = _grants.get(slug)
        if s is not None:
            s.discard(perm)


def revoke_all() -> None:
    """Clear every grant (used between tests)."""
    with _lock:
        _grants.clear()


def clear_grants(plugin_slug: str) -> None:
    """Clear grants for a single slug."""
    slug = str(plugin_slug).strip()
    with _lock:
        _grants.pop(slug, None)


def granted(plugin_slug: str) -> frozenset[str]:
    """Return the granted permission set for ``plugin_slug`` (frozenset copy)."""
    slug = str(plugin_slug).strip()
    with _lock:
        return frozenset(_grants.get(slug, set()))


def is_granted(plugin_slug: str, permission: str) -> bool:
    """True when ``plugin_slug`` has ``permission``."""
    slug = str(plugin_slug).strip()
    perm = str(permission).strip()
    with _lock:
        return perm in _grants.get(slug, set())


def require(permission: str, plugin_slug: str | None = None) -> None:
    """Require that the current (or named) plugin holds ``permission``.

    When ``plugin_slug`` is None the ``current_plugin`` contextvar is used.
    Raises :class:`PermissionDenied` when the grant is missing, and
    ``RuntimeError`` when no plugin identity can be resolved.
    """
    perm = str(permission).strip()
    if not perm:
        raise ValueError("permission must be a non-empty string")
    slug: str | None = str(plugin_slug).strip() if plugin_slug is not None else None
    if slug is None or slug == "":
        slug = current_plugin.get()
    if not slug:
        raise PermissionDenied("<unknown>", perm)
    with _lock:
        grants = _grants.get(slug, set())
        if perm in grants:
            return
        # alias: data.read <-> market_data.read are treated as equivalent
        if perm == "market_data.read" and "data.read" in grants:
            return
        if perm == "data.read" and "market_data.read" in grants:
            return
    raise PermissionDenied(slug, perm)


__all__ = [
    "PERMISSIONS",
    "PermissionDenied",
    "clear_grants",
    "current_plugin",
    "grant",
    "granted",
    "is_granted",
    "require",
    "revoke",
    "revoke_all",
    "set_grants",
]
