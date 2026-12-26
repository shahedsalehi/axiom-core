"""`axiom-mcp` — an MCP server exposing Axiom's capabilities to other agent harnesses.

Standard-library only: MCP over stdio is JSON-RPC 2.0, so a hand-rolled server avoids adding a
heavyweight dependency for a single transport. See
`docs/2026-10-17-axiom-cli-and-mcp-design.md`.
"""

from __future__ import annotations

__version__ = "1.0.0"

__all__ = ["TOOLS", "curated_tool_names", "serve", "tool_result_payload", "__version__"]


def __getattr__(name: str):
    if name in ("TOOLS", "curated_tool_names"):
        from . import curation

        return getattr(curation, name)
    if name in ("serve", "tool_result_payload"):
        from . import server

        return getattr(server, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
