"""Self-registering module system for the Axiom backend (skeleton, wave W1-B).

Today nearly all REST routes live in ``app/main.py``. This module introduces
the target modular architecture so future waves can migrate domains one at a
time without breaking existing clients:

Pattern
-------
Each domain lives in ``backend/app/modules/<name>/``::

    backend/app/modules/<name>/
        module.toml   declarative metadata (see :func:`load_manifest`)
        router.py     ``router = APIRouter(prefix=<legacy prefix>)`` holding
                      the endpoints moved out of ``app/main.py``
        module.py     ``register(registry)`` wires manifest + router together

``app/main.py`` owns one :class:`ModuleRegistry`, calls each module's
``register(registry)``, then includes the routers::

    _module_registry = ModuleRegistry()
    register_watchlists_module(_module_registry)
    app.include_router(_module_registry.router("watchlists"))

Contract freeze: a migrated module must serve byte-identical paths, request/
response shapes and status codes as before the migration. The router's
``prefix`` therefore equals the legacy URL prefix and each decorator uses the
remaining relative path (``""`` for the collection root).

Adding a new module (future waves)
----------------------------------
1. Create ``backend/app/modules/<name>/module.toml`` (copy + edit the
   watchlists one).
2. Move the domain's routes out of ``main.py`` into ``router.py``, keeping
   paths/status codes/shapes identical. Shared helpers stay in ``main.py``
   and are imported lazily *inside* handlers (avoids circular imports);
   domain logic that already lives in its own module is imported normally.
3. Add ``register(registry)`` to ``module.py`` and wire it in ``main.py``
   next to the other ``include_router`` calls.

:func:`ModuleRegistry.discover` scans ``backend/app/modules/*/module.toml``
WITHOUT importing any code — discovery is data-only so tooling can enumerate
available modules safely. Actual wiring stays explicit in ``main.py`` for now;
automatic mount-by-discovery can come later without changing manifests.
"""

from __future__ import annotations

import logging
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import APIRouter

log = logging.getLogger("axiom.modules")

MANIFEST_NAME = "module.toml"
_REQUIRED_KEYS = ("name", "version", "description", "prefix")


@dataclass
class ModuleManifest:
    """Declarative metadata for one backend module (parsed from module.toml).

    Attributes mirror the TOML fields 1:1 except that TOML's ``prefix`` maps
    to :attr:`router_prefix`. ``permissions`` is reserved for future auth
    gating and defaults to empty.
    """

    name: str
    version: str
    description: str
    router_prefix: str
    permissions: list[str] = field(default_factory=list)


def load_manifest(path: str | Path) -> ModuleManifest:
    """Parse a ``module.toml`` file into a :class:`ModuleManifest`.

    Expected fields: ``name``, ``version``, ``description``, ``prefix`` plus
    optional ``permissions`` (list of strings, default ``[]``). Raises
    ``ValueError`` naming the file and missing keys when malformed.
    """
    manifest_path = Path(path)
    with manifest_path.open("rb") as fh:
        data = tomllib.load(fh)
    missing = [k for k in _REQUIRED_KEYS if not data.get(k)]
    if missing:
        raise ValueError(
            f"{manifest_path}: missing required keys: {', '.join(missing)}"
        )
    permissions = data.get("permissions") or []
    if not isinstance(permissions, list):
        raise ValueError(f"{manifest_path}: 'permissions' must be a list of strings")
    return ModuleManifest(
        name=str(data["name"]),
        version=str(data["version"]),
        description=str(data["description"]),
        router_prefix=str(data["prefix"]),
        permissions=[str(p) for p in permissions],
    )


@dataclass
class _Entry:
    """Internal pairing of a manifest with its mounted router."""

    manifest: ModuleManifest
    router: APIRouter


class ModuleRegistry:
    """In-memory registry pairing each :class:`ModuleManifest` with its router.

    One instance lives in ``app/main.py``; every module's ``register()``
    contributes exactly one ``(manifest, router)`` entry keyed by name.
    """

    def __init__(self) -> None:
        self._entries: dict[str, _Entry] = {}

    def register(self, manifest: ModuleManifest, router: APIRouter) -> None:
        """Add one module. Re-registering an existing name replaces it."""
        self._entries[manifest.name] = _Entry(manifest=manifest, router=router)

    def get(self, name: str) -> ModuleManifest:
        """Return the manifest for ``name``; raises KeyError when unknown."""
        return self._entries[name].manifest

    def router(self, name: str) -> APIRouter:
        """Return the APIRouter for ``name``; raises KeyError when unknown."""
        return self._entries[name].router

    def list(self) -> list[ModuleManifest]:
        """All registered manifests in registration order."""
        return [entry.manifest for entry in self._entries.values()]

    def routers(self) -> list[APIRouter]:
        """All registered routers in registration order."""
        return [entry.router for entry in self._entries.values()]

    @staticmethod
    def discover(directory: str | Path) -> list[ModuleManifest]:
        """Scan ``directory/*/module.toml`` and return manifests (data only!).

        NEVER imports module code — safe for tooling/enumeration. Directories
        lacking a valid ``module.toml`` are skipped with a warning so one bad
        drop-in cannot break startup. Returns manifests sorted by folder name.
        """
        root = Path(directory)
        manifests: list[ModuleManifest] = []
        if not root.is_dir():
            return manifests
        for child in sorted(root.iterdir()):
            manifest_path = child / MANIFEST_NAME
            if not child.is_dir() or not manifest_path.is_file():
                continue
            try:
                manifests.append(load_manifest(manifest_path))
            except Exception as exc:  # noqa: BLE001
                log.warning("Skipping invalid module manifest %s: %s", manifest_path, exc)
        return manifests
