"""Symbol metadata lookup and resolution (lists, search)."""

from __future__ import annotations

import logging

from ..universe import build_universe, CANADIAN_SYMBOLS

log = logging.getLogger("axiom.resolve")


def lookup(symbol: str, meta: dict | None = None) -> dict:
    """Return display metadata for a symbol (falls back to the ticker itself)."""
    if meta and symbol in meta:
        return meta[symbol]
    # allow .TO alternatives without dot suffix
    if "." in symbol:
        base = symbol
    else:
        base = symbol
    return {
        "symbol": base,
        "name": base,
        "region": "US" if base not in CANADIAN_SYMBOLS else "CA",
        "group": "CUSTOM",
    }


def search(term: str, universe: dict[str, dict] | None = None) -> list[dict]:
    """Search the master universe by ticker or name."""
    uni = universe or build_universe()
    term = term.strip().upper()
    if not term:
        return []
    hits = []
    for sym, m in uni.items():
        if term in sym.upper() or term in m.get("name", "").upper():
            hits.append({"symbol": sym, **m})
    return hits[:20]


def universe_to_frontend() -> dict:
    """Return universe plus cached-aware metadata for the UI."""
    return build_universe()


def split_us_ca(syms: list[str]) -> dict[str, list[str]]:
    return {
        "us": [s for s in syms if not s.upper().endswith((".TO", ".V", ".CN"))],
        "ca": [s for s in syms if s.upper().endswith((".TO", ".V", ".CN"))],
    }