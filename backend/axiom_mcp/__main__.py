"""`python -m axiom_mcp` / the `axiom-mcp` console script.

Runs an MCP server over stdio. `--list` prints the curated surface and exits, which is the quickest
way to see what another harness will be offered without wiring one up.
"""

from __future__ import annotations

import argparse
import sys

from .curation import TOOLS
from .server import serve


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="axiom-mcp",
        description="MCP server exposing Axiom's tools over stdio.",
    )
    parser.add_argument("--url", default=None, help="backend base URL (default: $AXIOM_API_URL)")
    parser.add_argument("--token", default=None, help="session token (default: $AXIOM_TOKEN)")
    parser.add_argument(
        "--list", action="store_true", dest="list_tools", help="print the exported tools and exit"
    )
    args = parser.parse_args(argv)

    if args.list_tools:
        print(f"{len(TOOLS)} tools exposed (read-only):")
        for t in TOOLS:
            mut = " [MUTATES]" if t.mutates else ""
            print(f"  {t.name:<22} {t.method:<5} {t.path}{mut}")
            print(f"  {'':<22} {t.description[:110]}")
        return 0

    from axiom_cli.client import AxiomClient

    client = AxiomClient(args.url, token=args.token)
    try:
        return serve(client)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
