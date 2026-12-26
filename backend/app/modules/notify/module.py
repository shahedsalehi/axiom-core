"""Registration hook for the notifications module (plan P3-3)."""

from pathlib import Path

from ...core.modules import ModuleRegistry, load_manifest
from .router import router

MANIFEST_PATH = Path(__file__).with_name("module.toml")


def register(registry: ModuleRegistry) -> None:
    registry.register(load_manifest(MANIFEST_PATH), router)
