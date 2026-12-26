"""Market data universe catalog.

The list lives in ``universe.csv`` beside this module — not in three hand-written dicts.
Adding a symbol is a one-line diff a reviewer can read, and the columns say what the
symbol *is*: ``region`` (US / CA), ``group`` (TSX, S&P500, BONDS, FUTURES …),
``asset_class`` (equity / etf / index / commodity / crypto), ``tier``, ``sector`` and
``currency``.

**Tier is the seeding policy.** ``core`` (~60) is seeded on first boot;
``extended`` (~155) is fetched lazily the first time a strategy, screen or backtest asks
for it. Seeding 200 symbols at boot would be 200 network calls, a slow first run, and a
guaranteed rate limit — the fetch log (`app/data/telemetry.py`) would now show it, but the
fix is not to make the calls in the first place.

**This is a screen universe, not a point-in-time backtest universe.** Today's list cannot
be backtested to 2005 without the names that were delisted along the way, so absolute
returns from it carry survivorship bias. Say so when quoting one.

The CSV is package data (`[tool.setuptools.package-data]`), so an installed wheel ships it;
`tests/test_universe_catalog.py` pins both the column contract and that declaration.
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

CATALOG_PATH = Path(__file__).with_name("universe.csv")

#: The column contract. Order matters only for the reader; names matter for the tests.
COLUMNS: tuple[str, ...] = (
    "symbol",
    "name",
    "region",
    "group",
    "asset_class",
    "tier",
    "sector",
    "currency",
)
VALID_REGIONS = frozenset({"US", "CA", "GLOBAL"})
VALID_ASSET_CLASSES = frozenset({"equity", "etf", "index", "commodity", "crypto", "fx"})
VALID_TIERS = frozenset({"core", "extended"})
VALID_CURRENCIES = frozenset({"USD", "CAD"})
#: Bar-cache file names are derived from the symbol, so a symbol must be a safe token.
_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-^=_-")


def _read(path: Path = CATALOG_PATH) -> tuple[dict[str, Any], ...]:
    """Parse and validate the catalog. A bad row fails at import with its line number."""
    if not path.exists():
        raise FileNotFoundError(f"universe catalog is missing: {path}")
    rows: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    # utf-8-sig tolerates a BOM from a spreadsheet export.
    with path.open(newline="", encoding="utf-8-sig") as fh:
        lines = [line for line in fh if not line.lstrip().startswith("#")]
    reader = csv.DictReader(lines)
    missing = set(COLUMNS) - set(reader.fieldnames or [])
    if missing:
        raise ValueError(f"universe catalog is missing columns: {sorted(missing)}")
    for index, raw in enumerate(reader, start=2):
        symbol = (raw.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        if symbol in seen:
            raise ValueError(
                f"universe catalog: duplicate symbol {symbol} (lines {seen[symbol]} and {index})"
            )
        seen[symbol] = index
        if not set(symbol) <= _SAFE:
            raise ValueError(f"universe catalog: unsafe symbol {symbol!r} (line {index})")
        row = {
            "symbol": symbol,
            "name": (raw.get("name") or symbol).strip(),
            "region": (raw.get("region") or "US").strip().upper(),
            "group": (raw.get("group") or "CUSTOM").strip().upper(),
            "asset_class": (raw.get("asset_class") or "equity").strip().lower(),
            "tier": (raw.get("tier") or "extended").strip().lower(),
            "sector": (raw.get("sector") or "").strip(),
            "currency": (raw.get("currency") or "USD").strip().upper(),
        }
        if row["region"] not in VALID_REGIONS:
            raise ValueError(f"universe catalog: bad region {row['region']!r} for {symbol}")
        if row["asset_class"] not in VALID_ASSET_CLASSES:
            raise ValueError(
                f"universe catalog: bad asset_class {row['asset_class']!r} for {symbol}"
            )
        if row["tier"] not in VALID_TIERS:
            raise ValueError(f"universe catalog: bad tier {row['tier']!r} for {symbol}")
        if row["currency"] not in VALID_CURRENCIES:
            raise ValueError(f"universe catalog: bad currency {row['currency']!r} for {symbol}")
        rows.append(row)
    if not rows:
        raise ValueError(f"universe catalog is empty: {path}")
    return tuple(rows)


_CATALOG: tuple[dict[str, Any], ...] = _read()


def build_universe() -> dict[str, dict[str, Any]]:
    """The full catalog keyed by symbol (a fresh dict per call, so callers may mutate)."""
    return {row["symbol"]: dict(row) for row in _CATALOG}


def seed_symbols() -> list[str]:
    """Symbols downloaded on first boot: ``tier=core`` only, in catalog order."""
    return [row["symbol"] for row in _CATALOG if row["tier"] == "core"]


def by_tier(tier: str) -> list[str]:
    """Every symbol of one tier (``core`` or ``extended``)."""
    wanted = tier.strip().lower()
    return [row["symbol"] for row in _CATALOG if row["tier"] == wanted]


def is_canadian(symbol: str) -> bool:
    """True for a catalogued Canadian symbol (used when metadata has no region)."""
    return (symbol or "").upper() in CANADIAN_SYMBOLS


CANADIAN_SYMBOLS: dict[str, dict[str, Any]] = {
    row["symbol"]: dict(row) for row in _CATALOG if row["region"] == "CA"
}

#: Seeded on first boot. Kept as a module constant because `main.py` and the seed job
#: read it by value.
SEED_SYMBOLS: list[str] = seed_symbols()


__all__ = [
    "CATALOG_PATH",
    "CANADIAN_SYMBOLS",
    "COLUMNS",
    "SEED_SYMBOLS",
    "build_universe",
    "by_tier",
    "is_canadian",
    "seed_symbols",
]
