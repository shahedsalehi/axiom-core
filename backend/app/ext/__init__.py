"""Extension SDK package: the unified Axiom plugin system.

Plugins are self-contained Python packages under ``plugins/`` carrying a
``plugin.json`` manifest (v1 or v2) and a ``Plugin`` subclass.
"""

from app.ext.sdk import (
    Handler,
    Plugin,
    PluginContext,
    PluginHTTP,
    PluginKV,
    Unsubscribe,
    command,
    data_provider,
    hook,
    job,
    strategy,
    validate_manifest,
)

__all__ = [
    "Handler",
    "Plugin",
    "PluginContext",
    "PluginHTTP",
    "PluginKV",
    "Unsubscribe",
    "command",
    "data_provider",
    "hook",
    "job",
    "strategy",
    "validate_manifest",
]
