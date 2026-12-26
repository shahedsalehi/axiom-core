"""Registration hook for the skills module (P1).

Called once from ``app/main.py`` at import time::

    register_skills_module(_module_registry)
    app.include_router(_module_registry.router("skills"))
"""

from pathlib import Path

from ...core.modules import ModuleRegistry, load_manifest
from .router import router

MANIFEST_PATH = Path(__file__).with_name("module.toml")


def register(registry: ModuleRegistry) -> None:
    """Load this module's manifest and pair it with its APIRouter."""
    registry.register(load_manifest(MANIFEST_PATH), router)
