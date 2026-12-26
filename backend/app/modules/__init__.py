"""Modular route packages for the Axiom backend.

Registry + manifest machinery lives in ``app/core/modules.py``. Each
subpackage here is one self-contained domain module::

    <name>/module.toml   metadata consumed by ModuleRegistry.discover()
    <name>/router.py     the APIRouter (endpoints moved out of app/main.py)
    <name>/module.py     register(registry) wiring manifest + router

Migrated modules must keep serving byte-identical paths, request/response
shapes and status codes — existing frontend pages and tests depend on them.
Pilot module (wave W1-B): ``watchlists``.
"""
