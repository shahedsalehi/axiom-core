"""Tests for the read-only DuckDB analytics module (app/core/analytics_db.py).

Cases that genuinely need DuckDB skip cleanly when the optional dependency is
missing (``pytest.importorskip``); symbol parsing, the empty-cache paths, the
``AnalyticsUnavailable`` contract and ``available()`` run regardless.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

import pandas as pd
import pytest

from app.core.analytics_db import (
    OHLCV_COLUMNS,
    AnalyticsUnavailable,
    available,
    bars_overview,
    read_bars,
    symbol_from_path,
)

# Dots and dashes in symbols mirror the real cache (e.g. BRK.B, ZEC-USD).
CACHE_SPEC: dict[str, tuple[str, int]] = {
    "ALPHA": ("2020-01-01", 22),
    "BRK.B": ("2021-03-01", 18),
    "ZEC-USD": ("2019-06-03", 14),
}
EXPECTED_SYMBOLS = ["ALPHA", "BRK.B", "ZEC-USD"]


# ----------------------------------------------------------------------
# fixtures
# ----------------------------------------------------------------------


def _cache_name(symbol: str) -> str:
    """<12-hex-hash>_<SYMBOL>.parquet, exactly like local_cache._file."""
    return f"{hashlib.md5(symbol.encode()).hexdigest()[:12]}_{symbol}.parquet"


def _frame(start: str, periods: int, seed: int) -> pd.DataFrame:
    """Made-up OHLCV bars plus the OpenRaw/... columns the real cache stores."""
    index = pd.bdate_range(start, periods=periods, name="date")
    steps = pd.Series(range(periods), index=index, dtype="float64")
    close = 100.0 + seed * 10 + steps * 1.25
    return pd.DataFrame(
        {
            "Open": close - 0.5,
            "High": close + 1.0,
            "Low": close - 1.0,
            "Close": close,
            "Volume": 1_000_000.0 + seed * 1_000 + steps * 1_500,
            "OpenRaw": close - 0.5,
            "HighRaw": close + 1.0,
            "LowRaw": close - 1.0,
            "CloseRaw": close,
        },
        index=index,
    )


@pytest.fixture()
def cache(tmp_path: Path) -> tuple[Path, dict[str, pd.DataFrame]]:
    """A small parquet cache: three symbols plus a non-conforming decoy file."""
    root = tmp_path / "raw"
    root.mkdir()
    frames: dict[str, pd.DataFrame] = {}
    for seed, (symbol, (start, periods)) in enumerate(sorted(CACHE_SPEC.items())):
        frame = _frame(start, periods, seed)
        frames[symbol] = frame
        frame.to_parquet(root / _cache_name(symbol))
    # Same columns but a name that does not follow the convention: DuckDB scans
    # it, so the SQL-side cache-file filter is what must drop it.
    _frame("2020-01-01", 5, 99).to_parquet(root / "not-a-cache-file.parquet")
    return root, frames


def _snapshot(root: Path) -> list[tuple[str, int, int]]:
    return sorted(
        (str(path.relative_to(root)), path.stat().st_size, path.stat().st_mtime_ns)
        for path in root.rglob("*")
    )


# ----------------------------------------------------------------------
# no-duckdb cases: these must run even without the optional dependency
# ----------------------------------------------------------------------


def test_symbol_from_path_reads_cache_names():
    assert symbol_from_path("033bd94b1168_TEST.parquet") == "TEST"
    assert symbol_from_path("261fd26b0151_AMZN.parquet") == "AMZN"
    assert symbol_from_path("04bbf28a9e21_ZEC-USD.parquet") == "ZEC-USD"
    assert symbol_from_path("1a2b3c4d5e6f_BRK.B.parquet") == "BRK.B"
    # A full path must work too, portably: the function takes whatever the cache walker
    # hands it, so the test must not encode one OS's separator.
    assert symbol_from_path(Path("cache") / "raw" / "033bd94b1168_TEST.parquet") == "TEST"


def test_symbol_from_path_rejects_other_names():
    for name in (
        "_meta.json",
        "README.parquet",
        "033bd94b1168.parquet",  # no separator
        "zzzzzzzzzzzz_TEST.parquet",  # not hex
        "abc123abc1_TEST.parquet",  # hash too short
        "033bd94b1168_",  # no symbol
        "",
    ):
        assert symbol_from_path(name) == "", name


def test_available_returns_a_bool_and_never_raises():
    assert isinstance(available(), bool)


def test_analytics_unavailable_when_duckdb_missing(monkeypatch, cache):
    """Query helpers must raise AnalyticsUnavailable with the pip hint."""
    root, _ = cache
    monkeypatch.setitem(sys.modules, "duckdb", None)  # `import duckdb` now fails
    assert available() is False
    with pytest.raises(AnalyticsUnavailable) as err:
        read_bars(root=root)
    assert "pip install duckdb" in str(err.value)
    with pytest.raises(AnalyticsUnavailable):
        bars_overview(root=root)


def test_bars_overview_empty_or_missing_cache_is_empty_list(tmp_path):
    (tmp_path / "raw").mkdir()
    assert bars_overview(root=tmp_path / "raw") == []
    assert bars_overview(root=tmp_path / "does-not-exist") == []


def test_read_bars_empty_or_missing_cache_is_typed_empty_frame(tmp_path):
    (tmp_path / "raw").mkdir()
    for root in (tmp_path / "raw", tmp_path / "does-not-exist"):
        one = read_bars("ALPHA", root=root)
        assert isinstance(one.index, pd.DatetimeIndex)
        assert one.index.name == "date"
        assert one.empty
        assert len(one) == 0
        assert list(one.columns) == list(OHLCV_COLUMNS)
        assert all(str(dtype) == "float64" for dtype in one.dtypes)

        every = read_bars(root=root)
        assert isinstance(every.index, pd.DatetimeIndex)
        assert every.index.name == "date"
        assert every.empty
        assert list(every.columns) == ["symbol", *OHLCV_COLUMNS]
        assert every["symbol"].dtype == object


# ----------------------------------------------------------------------
# duckdb-backed cases
# ----------------------------------------------------------------------


def test_bars_overview_one_row_per_symbol_sorted(cache):
    pytest.importorskip("duckdb")
    root, frames = cache
    rows = bars_overview(root=root)

    assert [row["symbol"] for row in rows] == EXPECTED_SYMBOLS  # decoy dropped
    by_symbol = {row["symbol"]: row for row in rows}
    for symbol, frame in frames.items():
        row = by_symbol[symbol]
        assert list(row) == ["symbol", "bars", "first_date", "last_date", "avg_volume"]
        assert row["bars"] == len(frame)
        assert row["first_date"] == str(frame.index.min().date())
        assert row["last_date"] == str(frame.index.max().date())
        assert row["avg_volume"] == pytest.approx(float(frame["Volume"].mean()))


def test_bars_overview_rows_are_json_safe(cache):
    pytest.importorskip("duckdb")
    root, _ = cache
    rows = bars_overview(root=root)

    payload = json.dumps(rows, allow_nan=False)  # raises on NaN/Inf
    assert "NaN" not in payload and "Infinity" not in payload
    for row in rows:
        assert type(row["symbol"]) is str
        assert type(row["bars"]) is int
        assert type(row["avg_volume"]) is float
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", row["first_date"])
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", row["last_date"])


def test_bars_overview_missing_values_stay_json_safe(tmp_path):
    pytest.importorskip("duckdb")
    root = tmp_path / "raw"
    root.mkdir()
    frame = _frame("2022-01-03", 6, 5).assign(Close=float("nan"), Volume=float("nan"))
    frame.to_parquet(root / _cache_name("NANVOL"))

    rows = bars_overview(root=root)
    assert len(rows) == 1
    assert rows[0]["avg_volume"] == 0.0  # NaN average must not leak
    json.dumps(rows, allow_nan=False)


def test_bars_overview_dates_stay_none_without_valid_dates(tmp_path):
    pytest.importorskip("duckdb")
    root = tmp_path / "raw"
    root.mkdir()
    index = pd.DatetimeIndex([pd.NaT] * 4, name="date")
    frame = pd.DataFrame(
        {"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 10.0}, index=index
    )
    frame.to_parquet(root / _cache_name("NODATE"))

    rows = bars_overview(root=root)
    assert len(rows) == 1
    assert rows[0]["symbol"] == "NODATE"
    assert rows[0]["bars"] == 4
    assert rows[0]["first_date"] is None
    assert rows[0]["last_date"] is None
    assert rows[0]["avg_volume"] == pytest.approx(10.0)
    json.dumps(rows, allow_nan=False)


def test_read_bars_single_symbol(cache):
    pytest.importorskip("duckdb")
    root, frames = cache
    expected = frames["BRK.B"]

    out = read_bars("BRK.B", root=root)

    assert isinstance(out.index, pd.DatetimeIndex)
    assert out.index.name == "date"
    assert out.index.is_monotonic_increasing
    assert list(out.columns) == list(OHLCV_COLUMNS)  # OHLCV only, no raws/symbol
    assert len(out) == len(expected)
    assert list(out.index) == list(expected.index)
    for column in OHLCV_COLUMNS:
        assert out[column].tolist() == pytest.approx(expected[column].tolist())


def test_read_bars_date_window_is_inclusive(cache):
    pytest.importorskip("duckdb")
    root, frames = cache
    frame = frames["ALPHA"]
    start, end = frame.index[3], frame.index[-4]

    out = read_bars(
        "ALPHA", start=start.strftime("%Y-%m-%d"), end=end.strftime("%Y-%m-%d"), root=root
    )
    assert list(out.index) == list(frame.loc[start:end].index)
    assert out.index.min() == start and out.index.max() == end

    # Bounds are calendar dates: 2020-01-04/05 is a weekend, so nothing matches.
    assert read_bars("ALPHA", start="2020-01-04", end="2020-01-05", root=root).empty
    assert not read_bars("ALPHA", start="2020-01-06", root=root).empty
    assert len(read_bars("ALPHA", end="2020-01-03", root=root)) == 3


def test_read_bars_all_symbols_keeps_symbol_column(cache):
    pytest.importorskip("duckdb")
    root, frames = cache

    every = read_bars(root=root)

    assert list(every.columns) == ["symbol", *OHLCV_COLUMNS]
    assert every.index.name == "date"
    assert every.index.is_monotonic_increasing
    assert sorted(every["symbol"].unique().tolist()) == EXPECTED_SYMBOLS  # decoy dropped
    assert len(every) == sum(len(frame) for frame in frames.values())

    one = read_bars("ZEC-USD", root=root)
    selected = every[every["symbol"] == "ZEC-USD"]
    assert len(selected) == len(one)
    assert selected["Close"].tolist() == pytest.approx(one["Close"].tolist())


def test_read_bars_without_matches_returns_empty_frame(cache):
    pytest.importorskip("duckdb")
    root, _ = cache

    unknown = read_bars("NOPE", root=root)
    assert unknown.empty
    assert list(unknown.columns) == list(OHLCV_COLUMNS)
    assert isinstance(unknown.index, pd.DatetimeIndex) and unknown.index.name == "date"

    window = read_bars(start="2035-01-01", end="2035-12-31", root=root)
    assert window.empty
    assert list(window.columns) == ["symbol", *OHLCV_COLUMNS]
    assert window["symbol"].dtype == object


def test_queries_create_no_files(tmp_path, cache):
    """The module must not create a single file: snapshot before/after."""
    pytest.importorskip("duckdb")
    root, _ = cache
    before = _snapshot(tmp_path)

    assert bars_overview(root=root)
    assert not read_bars(root=root).empty
    assert not read_bars("BRK.B", root=root).empty
    assert read_bars("ALPHA", start="2020-01-02", end="2020-01-10", root=root) is not None
    assert bars_overview(root=tmp_path / "missing") == []

    assert _snapshot(tmp_path) == before
    assert list(tmp_path.rglob("*.duckdb")) == []
    assert list(tmp_path.rglob("*.wal")) == []
    assert list(tmp_path.rglob("*.tmp")) == []
