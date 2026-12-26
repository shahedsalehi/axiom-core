"""Registration hook for the portfolio module (plan P1).

Called once from ``app/main.py`` at import time::

    register_portfolio_module(_module_registry)
    app.include_router(_module_registry.router("portfolio"))

Two routers are combined under one module: ``/api/portfolio/*`` (policy, ledger, allocation,
sync, size) and ``/api/today`` (the landing-page aggregate, plan P3-1).
"""

from pathlib import Path

from fastapi import APIRouter

from ...core.modules import ModuleRegistry, load_manifest
from .router import router
from .today import router as today_router

MANIFEST_PATH = Path(__file__).with_name("module.toml")


def register(registry: ModuleRegistry) -> None:
    """Load this module's manifest and pair it with its APIRouter."""
    combined = APIRouter()
    combined.include_router(router)
    combined.include_router(today_router)
    registry.register(load_manifest(MANIFEST_PATH), combined)
