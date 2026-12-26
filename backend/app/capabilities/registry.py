"""The one dispatch path for capabilities.

``invoke()`` is what the agent loop, the chat loop, the DAG executor and the economy
report all end up in. It resolves the handler, applies the metadata's timeout, calls
it, and cleans the result. Keeping it in one place is what makes "every tool call is
audited" true rather than aspirational.

The registry is built from two sources:

* **core** — ``app.agent.tools.TOOLS``, the 55 shipped tools. Order is prompt-visible
  and pinned by ``test_tools_split.py``; this module never reorders them.
* **plugin** — capabilities registered by the extension loader (P4). They are appended,
  never interleaved, so the core prompt prefix stays byte-identical.

Imports of the agent package are lazy in both directions: ``app.agent.tools._registry``
imports this module inside ``invoke_tool``, and this module imports ``TOOLS`` inside
the functions that need it. That is why ``import app.capabilities`` costs nothing.
"""

from __future__ import annotations

import contextvars
import logging
import threading
from typing import Any, Iterable

from .metadata import DEFAULT_CAPABILITY, metadata_for
from .types import (
    Capability,
    CapabilityContext,
    CapabilityMeta,
    CapabilityTimeout,
    UnknownCapability,
)

log = logging.getLogger("axiom.capabilities")

_lock = threading.Lock()
#: Plugin-provided capabilities, keyed by tool name. Core tools are read from TOOLS.
_extra: dict[str, Capability] = {}


# --------------------------------------------------------------- registration --

def register(
    name: str,
    handler: Any,
    *,
    description: str = "",
    parameters: dict[str, Any] | None = None,
    meta: CapabilityMeta | None = None,
    source: str = "core",
) -> Capability:
    """Register a capability outside ``TOOLS`` (a plugin tool, or a test double).

    Re-registering a name replaces it, which is what a hot plugin reload needs. A
    plugin tool defaults to :data:`DEFAULT_CAPABILITY` — mutating — so an incomplete
    manifest cannot hand a foreign agent a state-changing tool by omission.
    """
    clean = str(name or "").strip()
    if not clean:
        raise ValueError("capability name must be a non-empty string")
    if source.startswith("plugin:"):
        slug = source.split(":", 1)[1]
        # A plugin tool may not shadow a core tool: the registry checks `_extra` first, so
        # an accidental `backtest` here would replace the real engine silently.
        if any(tool.get("name") == clean for tool in _core_tools()):
            raise ValueError(f"'{clean}' is a core tool and cannot be replaced by a plugin")
        # The `agent.tools` permission is real as of P4: a plugin that did not ask for
        # it cannot put a callable in front of the model.
        from ..core import permissions

        permissions.require("agent.tools", slug)
    cap = Capability(
        name=clean,
        description=description,
        parameters=parameters or {"type": "object", "properties": {}, "required": []},
        handler=handler,
        meta=meta or DEFAULT_CAPABILITY,
        source=source,
    )
    with _lock:
        _extra[clean] = cap
    log.info("registered capability '%s' from %s", clean, source)
    return cap


def unregister(name: str) -> bool:
    """Remove a plugin capability. Returns False when it was never registered."""
    with _lock:
        return _extra.pop(str(name), None) is not None


def unregister_source(source: str) -> int:
    """Remove every capability contributed by ``source`` (a plugin unload)."""
    with _lock:
        doomed = [n for n, c in _extra.items() if c.source == source]
        for n in doomed:
            _extra.pop(n, None)
    return len(doomed)


def plugin_capabilities() -> dict[str, Capability]:
    """A snapshot of the plugin-provided capabilities (name -> Capability).

    Used by policy to include plugin tools in the mutating/expensive sets, so a policy
    view cannot disagree with what the dispatcher would actually run.
    """
    with _lock:
        return dict(_extra)


# ------------------------------------------------------------------ resolution --

def _core_tools() -> list[dict[str, Any]]:
    from ..agent.tools._registry import TOOLS

    return TOOLS


def _find(name: str) -> tuple[Any, CapabilityMeta, str] | None:
    """``(handler, meta, source)`` for ``name``, or None."""
    with _lock:
        extra = _extra.get(name)
    if extra is not None:
        return extra.handler, extra.meta, extra.source
    for tool in _core_tools():
        if tool.get("name") == name:
            return tool.get("handler"), metadata_for(name), "core"
    return None


def get(name: str) -> Capability | None:
    """The registered capability, or None. Read-only; used by tests and inspection."""
    found = _find(name)
    if found is None:
        return None
    handler, meta, source = found
    if source != "core":
        with _lock:
            return _extra.get(name)
    for tool in _core_tools():
        if tool.get("name") == name:
            return Capability(
                name=name,
                description=str(tool.get("description") or ""),
                parameters=tool.get("parameters") or {},
                handler=handler,
                meta=meta,
                source="core",
            )
    return None


def catalogue() -> list[dict[str, Any]]:
    """Every capability with its metadata, in prompt order (core first, then plugins).

    This is what ``self_describe`` will read in P3, and what the UI needs to explain
    which tools are dangerous.
    """
    rows: list[dict[str, Any]] = []
    for tool in _core_tools():
        name = str(tool.get("name") or "")
        rows.append(
            {
                "name": name,
                "description": str(tool.get("description") or ""),
                "source": "core",
                **metadata_for(name).as_dict(),
            }
        )
    with _lock:
        extra = sorted(_extra.values(), key=lambda c: c.name)
    for cap in extra:
        rows.append(
            {
                "name": cap.name,
                "description": cap.description,
                "source": cap.source,
                **cap.meta.as_dict(),
            }
        )
    return rows


def schemas(allow: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """Tool schemas, optionally narrowed to ``allow``.

    The projection stays exactly three keys (``name``/``description``/``parameters``)
    because that is what the model sees and what every cached prompt depends on.
    ``allow=None`` is the full registry; an unknown name is simply absent.
    """
    from ..agent.tools._registry import get_tool_schemas

    rows = get_tool_schemas()
    if allow is None:
        return rows
    wanted = set(allow)
    return [row for row in rows if row.get("name") in wanted]


# -------------------------------------------------------------------- dispatch --

def _with_timeout(handler: Any, args: dict[str, Any], seconds: float, name: str) -> Any:
    """Run ``handler`` with a backstop timeout.

    A daemon thread is abandoned on timeout because Python cannot kill one. Handlers are
    expected to carry their own network timeouts; this exists so a *hung* call cannot pin
    a research run until the round budget gives up.

    **The caller's contextvars are copied into the worker.** Neither a bare ``Thread``
    nor a ``ThreadPoolExecutor`` worker inherits them, so a producer that submits work
    to a pool has to snapshot the context itself; this function copies it again for the
    timeout thread. Without that the audit session id — which is how a tool's outbound
    HTTP call is attributed, and how a control tool knows which session a proposal
    belongs to — silently vanishes. The failure is invisible: the tool succeeds, the
    row just has no session.
    """
    if not seconds or seconds <= 0:
        return handler(args)
    box: dict[str, Any] = {}
    context = contextvars.copy_context()

    def _run() -> None:
        try:
            box["value"] = context.run(handler, args)
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller
            box["error"] = exc

    thread = threading.Thread(target=_run, name=f"capability:{name}", daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        raise CapabilityTimeout(name, seconds)
    if "error" in box:
        raise box["error"]
    return box.get("value")


def invoke(
    name: str,
    args: dict[str, Any] | None = None,
    *,
    ctx: CapabilityContext | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Call one capability and return a JSON-safe dict.

    Raises :class:`UnknownCapability` for an unregistered name (the old ``ValueError``,
    so existing ``except ValueError`` callers keep working) and
    :class:`CapabilityTimeout` when the backstop fires.
    """
    find_name = str(name or "").strip()
    found = _find(find_name)
    if found is None:
        raise UnknownCapability(f"Unknown tool '{find_name}'.")
    handler, meta, source = found
    if handler is None:
        raise UnknownCapability(f"Tool '{find_name}' has no handler.")

    seconds = meta.timeout_s if timeout is None else float(timeout)
    value = _with_timeout(handler, args or {}, seconds, find_name)

    from ..agent.tools._base import _clean

    cleaned = _clean(value)
    if not isinstance(cleaned, dict):
        # Every tool returns a dict today; a bare value would break the result frame
        # and the claim linter, so normalise rather than leak the shape.
        cleaned = {"result": cleaned}
    if ctx is not None and ctx.source and ctx.source != "agent":
        cleaned.setdefault("_source", ctx.source)
    if source.startswith("plugin:"):
        _attach_plugin_evidence(find_name, source.split(":", 1)[1], cleaned)
    return cleaned


def _attach_plugin_evidence(tool_name: str, slug: str, cleaned: dict[str, Any]) -> None:
    """Persist typed EvidencePackets for plugin tools declaring ``tools[].evidence``."""
    try:
        from ..ext import evidence, loader

        info = loader.get_tool_manifest(tool_name)
        if not info:
            return
        _slug, entry = info
        ev_cfg = entry.get("evidence")
        if not isinstance(ev_cfg, dict):
            return
        session_id = None
        try:
            from ..audit.context import current_context

            session_id = current_context().session_id or None
        except Exception:  # noqa: BLE001
            session_id = None
        packets = evidence.extract_from_tool_result(
            slug,
            tool_name,
            ev_cfg,
            cleaned,
            session_id=session_id,
        )
        if not packets:
            return
        ids: list[str] = []
        digests: list[str] = []
        any_uncalibrated = False
        for pkt in packets:
            ids.append(pkt.packet_id)
            digests.append(pkt.sha256_digest)
            if not pkt.calibrated:
                any_uncalibrated = True
            try:
                evidence.store_packet(pkt)
            except Exception:  # noqa: BLE001
                log.debug("Could not persist evidence packet %s", pkt.packet_id, exc_info=True)
        cleaned["_evidence_ids"] = ids
        cleaned["_sha256"] = digests
        if any_uncalibrated:
            cleaned.setdefault(
                "_epistemic_note",
                "MODEL OUTPUT / HEURISTIC — not observed market data",
            )
    except Exception:  # noqa: BLE001
        log.debug("Plugin evidence extraction failed for '%s'", tool_name, exc_info=True)


__all__ = [
    "catalogue",
    "get",
    "invoke",
    "register",
    "schemas",
    "unregister",
    "unregister_source",
]
