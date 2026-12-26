"""The capability plane: one place that knows what a tool is and who may call it.

Before this package, four unrelated modules each carried a hand-maintained list of
"which tools mutate / are expensive / are never worth de-duplicating":

    axiom_mcp/curation.py::MUTATING
    app/econ/report.py::REPORT_TOOLS
    app/agent/runner.py::_NEVER_SKIP_DUPLICATES
    app/agent/runner.py::_hitl_gate

Two of those lists had drifted (they named tools that no longer exist), which is
exactly what a fifth encoding would have done next. :mod:`app.capabilities.metadata`
is now the single table; :mod:`app.capabilities.policy` derives every view from it.

The registry order of ``TOOLS`` is prompt-visible and pinned by ``test_tools_split``,
so metadata lives in a **side table keyed by name** rather than inside the tool dicts.
That also means a tool added without metadata is detected by a test instead of
silently defaulting to harmless.

Import direction: nothing in this package imports the agent at module scope. The
registry resolves ``TOOLS`` lazily, and ``app.agent.tools._registry.invoke_tool``
delegates here lazily, so there is no import cycle in either direction.
"""

from .metadata import CAPABILITIES, DEFAULT_CAPABILITY, metadata_for
from .registry import (
    catalogue,
    get,
    invoke,
    register,
    schemas,
    unregister,
)
from .types import (
    Capability,
    CapabilityContext,
    CapabilityError,
    CapabilityMeta,
    CapabilityTimeout,
    UnknownCapability,
)

__all__ = [
    "CAPABILITIES",
    "DEFAULT_CAPABILITY",
    "Capability",
    "CapabilityContext",
    "CapabilityError",
    "CapabilityMeta",
    "CapabilityTimeout",
    "UnknownCapability",
    "catalogue",
    "get",
    "invoke",
    "metadata_for",
    "register",
    "schemas",
    "unregister",
]
