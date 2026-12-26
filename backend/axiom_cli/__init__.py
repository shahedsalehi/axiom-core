"""`axiom` — the terminal client for Axiom.

Importable as a package, runnable as `python -m axiom_cli`, or installed as the `axiom` console
script. See `docs/2026-10-17-axiom-cli-and-mcp-design.md`.
"""

from __future__ import annotations

__version__ = "1.0.0"

__all__ = ["AxiomClient", "AxiomError", "VersionSkew", "__version__", "main"]


def __getattr__(name: str):
    """Lazily expose the client and `main`.

    A module-level `from .cli import main` would import argparse and the whole command surface just
    to read `__version__`, which the MCP server does at startup. Lazy keeps the import cheap and
    avoids a cycle between `cli` and `repl`.
    """
    if name in ("AxiomClient", "AxiomError", "VersionSkew"):
        from . import client as _client

        return getattr(_client, name)
    if name == "main":
        from .cli import main as _main

        return _main
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
