"""The swing universe: what the desk is allowed to propose (review #2 Q2-1).

The Desk Run used to screen `by_tier("core")` — the boot-seeding tier, which mixes TSX names,
futures and crypto that Alpaca cannot trade. This list is the opposite: US-listed, liquid, and
chosen for 3–30 day holds. It ships as package data (`app/swing_universe.csv`), and membership is
the first filter the funnel applies.

**It is a screen universe, not a point-in-time backtest universe.** Today's list cannot be
backtested to 2010 without the names that were delisted, so absolute returns carry survivorship
bias — the setup event study stores that caveat on every row.
"""

from __future__ import annotations

import csv
from pathlib import Path

PATH = Path(__file__).with_name("swing_universe.csv")
COLUMNS = ("symbol", "name", "region", "group", "asset_class", "tier", "sector", "currency")
DEFAULT_DESK_LIMIT = 80


def load() -> list[dict]:
    rows: list[dict] = []
    seen: set[str] = set()
    if not PATH.exists():
        return rows
    with PATH.open(newline="", encoding="utf-8-sig") as fh:
        lines = [line for line in fh if not line.lstrip().startswith("#")]
    for row in csv.DictReader(lines):
        sym = str(row.get("symbol") or "").strip().upper()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        rows.append({key: (row.get(key) or "").strip() for key in COLUMNS})
    return rows


def symbols() -> list[str]:
    return [r["symbol"] for r in load()]


def desk_symbols(limit: int = DEFAULT_DESK_LIMIT) -> list[str]:
    return symbols()[:limit]


def by_group(group: str) -> list[str]:
    return [r["symbol"] for r in load() if r["group"].lower() == str(group).lower()]


def inverse_symbols() -> set[str]:
    return {r["symbol"] for r in load() if r["group"] == "INVERSE_ETF"}


def instrument_of(symbol: str) -> str:
    for row in load():
        if row["symbol"] == str(symbol).upper():
            if row["group"] == "INVERSE_ETF":
                return "inverse_etf"
            return "etf" if row["asset_class"] == "etf" else "stock"
    return "stock"


def sector_of(symbol: str) -> str | None:
    for row in load():
        if row["symbol"] == str(symbol).upper():
            return row["sector"] or None
    return None
