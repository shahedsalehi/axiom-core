"""The universe catalog: the column contract, the tiers, and the packaging.

The bug this guards against is quiet: the catalog moved from Python dicts to a CSV (package
data), and a wheel that ships the loader without the CSV fails only after `pip install .`,
with a FileNotFoundError at import. The same class of failure as an undeclared dependency.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app import universe

#: The 27 symbols the catalog shipped with before tiers existed. Their display metadata is
#: part of the compatibility surface (chips, search, exports), so it must not drift.
_ORIGINAL = {
    "SPY": ("SPDR S&P 500 ETF", "US", "S&P500"),
    "QQQ": ("Invesco Nasdaq-100 ETF", "US", "NASDAQ"),
    "^NDX": ("Nasdaq-100 Index", "US", "NASDAQ"),
    "DIA": ("SPDR Dow Jones ETF", "US", "DJIA"),
    "IWM": ("iShares Russell 2000 ETF", "US", "RUSSELL2000"),
    "TLT": ("iShares 20+ Year Treasury ETF", "US", "BONDS"),
    "GLD": ("SPDR Gold Shares ETF", "US", "COMMODITIES"),
    "^VIX": ("CBOE Volatility Index", "US", "RISK"),
    "RY.TO": ("Royal Bank of Canada", "CA", "TSX"),
    "TD.TO": ("Toronto-Dominion Bank", "CA", "TSX"),
    "BNS.TO": ("Bank of Nova Scotia", "CA", "TSX"),
    "SHOP.TO": ("Shopify Inc", "CA", "TSX"),
    "CNQ.TO": ("Canadian Natural Resources", "CA", "TSX"),
    "CP.TO": ("Canadian Pacific Kansas City", "CA", "TSX"),
    "BMO.TO": ("Bank of Montreal", "CA", "TSX"),
    "ENB.TO": ("Enbridge Inc", "CA", "TSX"),
    "MFC.TO": ("Manulife Financial", "CA", "TSX"),
    "LUN.TO": ("Lundin Mining", "CA", "TSX"),
    "AAPL": ("Apple", "US", "S&P500"),
    "MSFT": ("Microsoft", "US", "S&P500"),
    "GOOGL": ("Alphabet Class A", "US", "S&P500"),
    "AMZN": ("Amazon", "US", "S&P500"),
    "NVDA": ("NVIDIA", "US", "S&P500"),
    "META": ("Meta Platforms", "US", "S&P500"),
    "TSLA": ("Tesla", "US", "S&P500"),
    "COST": ("Costco", "US", "S&P500"),
    "JPM": ("JPMorgan Chase", "US", "S&P500"),
}


def test_the_catalog_is_a_file_beside_the_module():
    assert universe.CATALOG_PATH.name == "universe.csv"
    assert universe.CATALOG_PATH.exists()


def test_the_catalog_ships_as_package_data():
    """A wheel without the CSV imports the loader and fails on the first read."""
    import tomllib

    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    cfg = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    patterns = cfg["tool"]["setuptools"]["package-data"]["app"]
    assert "universe.csv" in patterns
    assert "swing_universe.csv" in patterns
    # Skills and module manifests are files-as-truth too; a wheel without them lists zero
    # built-in skills and the module registry loses every manifest.
    assert "skills/builtin/*/SKILL.md" in patterns
    assert "modules/*/module.toml" in patterns


def test_every_row_carries_the_whole_contract():
    rows = universe.build_universe()
    assert rows
    for symbol, row in rows.items():
        assert set(universe.COLUMNS) <= set(row), symbol
        assert row["symbol"] == symbol
        assert row["name"], symbol
        assert row["region"] in universe.VALID_REGIONS, symbol
        assert row["asset_class"] in universe.VALID_ASSET_CLASSES, symbol
        assert row["tier"] in universe.VALID_TIERS, symbol
        assert row["currency"] in universe.VALID_CURRENCIES, symbol


def test_core_is_the_seeded_tier_and_extended_is_lazy():
    core = universe.by_tier("core")
    extended = universe.by_tier("extended")
    assert universe.SEED_SYMBOLS == core
    assert 50 <= len(core) <= 70, f"core is {len(core)}; the design target is ~60"
    assert len(core) + len(extended) == len(universe.build_universe())
    # Extended must be reachable but NOT seeded: seeding is a network call per symbol.
    assert not set(extended) & set(core)


def test_the_universe_is_expanded_but_bounded():
    rows = universe.build_universe()
    assert 180 <= len(rows) <= 500, f"{len(rows)} symbols is outside the agreed 100-500 band"
    assert any(row["asset_class"] == "commodity" for row in rows.values())
    assert any(row["asset_class"] == "index" for row in rows.values())
    assert any(row["symbol"].endswith(".TO") for row in rows.values())
    assert any(row["symbol"].endswith("=F") for row in rows.values())


def test_the_original_twenty_seven_are_unchanged():
    rows = universe.build_universe()
    missing = sorted(set(_ORIGINAL) - set(rows))
    assert not missing, f"removed from the catalog: {missing}"
    for symbol, (name, region, group) in _ORIGINAL.items():
        row = rows[symbol]
        assert (row["name"], row["region"], row["group"]) == (name, region, group), symbol


def test_build_universe_hands_out_copies():
    first = universe.build_universe()
    first["SPY"]["name"] = "mutated"
    assert universe.build_universe()["SPY"]["name"] == "SPDR S&P 500 ETF"


def test_canadian_membership_is_derived_from_region():
    assert universe.is_canadian("ry.to")
    assert not universe.is_canadian("SPY")
    assert set(universe.CANADIAN_SYMBOLS) == {
        s for s, row in universe.build_universe().items() if row["region"] == "CA"
    }


def test_a_duplicate_symbol_fails_loudly(tmp_path):
    bad = tmp_path / "universe.csv"
    header = ",".join(universe.COLUMNS)
    bad.write_text(
        f"{header}\nAAA,First,US,TSX,equity,core,x,USD\nAAA,Second,US,TSX,equity,core,x,USD\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate symbol AAA"):
        universe._read(bad)  # noqa: SLF001 - the parser is the unit under test


def test_an_unknown_asset_class_fails_loudly(tmp_path):
    bad = tmp_path / "universe.csv"
    header = ",".join(universe.COLUMNS)
    bad.write_text(f"{header}\nAAA,Thing,US,TSX,widget,core,x,USD\n", encoding="utf-8")
    with pytest.raises(ValueError, match="bad asset_class"):
        universe._read(bad)  # noqa: SLF001


def test_the_universe_endpoint_exposes_the_new_columns():
    from fastapi.testclient import TestClient

    from app.main import app

    body = TestClient(app).get("/api/universe").json()
    assert body["SPY"]["tier"] == "core"
    assert body["SPY"]["asset_class"] == "etf"
    assert body["GC=F"]["asset_class"] == "commodity"
    assert body["CSU.TO"]["currency"] == "CAD"
