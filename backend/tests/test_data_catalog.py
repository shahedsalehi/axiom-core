"""Bar-cache catalog endpoints — the HTTP surface over ``core/analytics_db``.

These two endpoints are the first callers the analytics module has ever had: it was
written and unit-tested, then never wired to anything. So these tests cover the
*endpoints* — status codes, shapes, the degradation paths — and monkeypatch the
module rather than depending on whatever parquet cache happens to be on the machine.
"""

from __future__ import annotations

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.core import analytics_db
from app.main import app


@pytest.fixture()
def client() -> TestClient:
    # Auth is off suite-wide via conftest, so no login is needed here.
    return TestClient(app)


def _single(symbol: str = "AAPL", rows: int = 3) -> pd.DataFrame:
    idx = pd.date_range("2026-01-01", periods=rows, freq="D", name="date")
    return pd.DataFrame(
        {
            "open": [1.0] * rows,
            "high": [2.0] * rows,
            "low": [0.5] * rows,
            "close": [1.5] * rows,
            "volume": [100.0] * rows,
        },
        index=idx,
    )


def _many(symbols: tuple[str, ...], rows: int = 3) -> pd.DataFrame:
    parts = []
    for symbol in symbols:
        part = _single(symbol, rows)
        part["symbol"] = symbol
        parts.append(part)
    return pd.concat(parts).sort_index()


# ------------------------------------------------------------- /catalog ----


def test_catalog_reports_what_is_in_the_cache(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(analytics_db, "available", lambda: True)
    monkeypatch.setattr(
        analytics_db,
        "bars_overview",
        lambda root=None: [
            {
                "symbol": "AAPL",
                "bars": 10,
                "first_date": "2026-01-01",
                "last_date": "2026-01-10",
                "avg_volume": 1.0,
            },
            {
                "symbol": "MSFT",
                "bars": 5,
                "first_date": "2026-02-01",
                "last_date": "2026-02-05",
                "avg_volume": 2.0,
            },
        ],
    )
    body = client.get("/api/data/catalog").json()
    assert body["available"] is True
    assert body["total_symbols"] == 2
    assert body["total_bars"] == 15
    assert body["first_date"] == "2026-01-01"  # earliest across symbols
    assert body["last_date"] == "2026-02-05"  # latest across symbols
    assert [row["symbol"] for row in body["symbols"]] == ["AAPL", "MSFT"]


def test_catalog_degrades_instead_of_erroring_without_duckdb(
    client: TestClient, monkeypatch
) -> None:
    """A missing optional dependency must not turn a read-only view into a 500."""
    monkeypatch.setattr(analytics_db, "available", lambda: False)
    r = client.get("/api/data/catalog")
    assert r.status_code == 200
    assert r.json() == {
        "available": False,
        "symbols": [],
        "total_symbols": 0,
        "total_bars": 0,
        "first_date": None,
        "last_date": None,
    }


def test_catalog_handles_an_empty_cache(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(analytics_db, "available", lambda: True)
    monkeypatch.setattr(analytics_db, "bars_overview", lambda root=None: [])
    body = client.get("/api/data/catalog").json()
    assert body["available"] is True
    assert body["total_symbols"] == 0
    assert body["first_date"] is None and body["last_date"] is None


def test_catalog_ignores_undated_rows_when_widening_the_span(
    client: TestClient, monkeypatch
) -> None:
    """A file with no parsable dates reports None and must not break min()/max()."""
    monkeypatch.setattr(analytics_db, "available", lambda: True)
    monkeypatch.setattr(
        analytics_db,
        "bars_overview",
        lambda root=None: [
            {"symbol": "AAPL", "bars": 1, "first_date": None, "last_date": None, "avg_volume": 0.0},
            {"symbol": "MSFT", "bars": 2, "first_date": "2026-03-01", "last_date": "2026-03-02", "avg_volume": 0.0},
        ],
    )
    body = client.get("/api/data/catalog").json()
    assert body["first_date"] == "2026-03-01"
    assert body["last_date"] == "2026-03-02"


# ---------------------------------------------------------------- /bars ----


def test_bars_returns_a_single_symbol(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(analytics_db, "available", lambda: True)
    monkeypatch.setattr(
        analytics_db, "read_bars", lambda symbol=None, start=None, end=None, root=None: _single("AAPL")
    )
    body = client.get("/api/data/bars?symbols=AAPL").json()
    assert body["symbols"] == ["AAPL"]
    assert body["rows"] == 3
    assert body["start"] == "2026-01-01"
    assert body["end"] == "2026-01-03"
    assert len(body["data"]) == 3
    # Compact records — exactly the shape /api/data/{symbol} already serves, so a
    # client can consume either endpoint without a second parser.
    assert set(body["data"][0]) == {"t", "o", "h", "l", "c", "v"}


def test_bars_reads_every_symbol_when_none_are_named(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(analytics_db, "available", lambda: True)
    monkeypatch.setattr(
        analytics_db,
        "read_bars",
        lambda symbol=None, start=None, end=None, root=None: _many(("AAPL", "MSFT", "NVDA")),
    )
    body = client.get("/api/data/bars").json()
    assert body["symbols"] == ["AAPL", "MSFT", "NVDA"]  # sorted, straight from the frame


def test_bars_filters_the_multi_symbol_scan(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(analytics_db, "available", lambda: True)
    monkeypatch.setattr(
        analytics_db,
        "read_bars",
        lambda symbol=None, start=None, end=None, root=None: _many(("AAPL", "MSFT", "NVDA")),
    )
    body = client.get("/api/data/bars?symbols=AAPL,NVDA").json()
    assert body["symbols"] == ["AAPL", "NVDA"]
    assert body["rows"] == 6  # both symbols, three rows each


def test_bars_lowercases_and_trims_the_symbol_list(client: TestClient, monkeypatch) -> None:
    seen: list[str | None] = []
    monkeypatch.setattr(analytics_db, "available", lambda: True)

    def fake(symbol=None, start=None, end=None, root=None):
        seen.append(symbol)
        return _single("AAPL")

    monkeypatch.setattr(analytics_db, "read_bars", fake)
    client.get("/api/data/bars?symbols=%20aapl%20")
    assert seen == ["AAPL"]


def test_bars_caps_the_returned_rows(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(analytics_db, "available", lambda: True)
    monkeypatch.setattr(
        analytics_db, "read_bars", lambda symbol=None, start=None, end=None, root=None: _single("AAPL", 50)
    )
    body = client.get("/api/data/bars?symbols=AAPL&limit=5").json()
    assert body["rows"] == 50  # the frame size is reported honestly...
    assert len(body["data"]) == 5  # ...while the payload is capped


def test_bars_404_when_nothing_matched(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(analytics_db, "available", lambda: True)
    monkeypatch.setattr(
        analytics_db, "read_bars", lambda symbol=None, start=None, end=None, root=None: _single("AAPL").iloc[0:0]
    )
    assert client.get("/api/data/bars?symbols=ZZZZ").status_code == 404


def test_bars_503_when_duckdb_is_missing(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(analytics_db, "available", lambda: False)
    r = client.get("/api/data/bars?symbols=AAPL")
    assert r.status_code == 503
    assert "duckdb" in r.json()["detail"]
