"""Registration hook for the watchlists module (template for future waves).

Called once from ``app/main.py`` at import time::

    _module_registry = ModuleRegistry()
    register_watchlists_module(_module_registry)
    app.include_router(_module_registry.router("watchlists"))

Keeps the manifest parsing (module.toml) and the router import in one place so
adding the next module to main.py is a two-line change.
"""

from pathlib import Path

from ...core.modules import ModuleRegistry, load_manifest
from .router import router

MANIFEST_PATH = Path(__file__).with_name("module.toml")


def register(registry: ModuleRegistry) -> None:
    """Load this module's manifest and pair it with its APIRouter."""
    registry.register(load_manifest(MANIFEST_PATH), router)
