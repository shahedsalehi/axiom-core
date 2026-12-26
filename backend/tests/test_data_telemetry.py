"""The market-data fetch log: was it a rate limit, a bad symbol, or a dead provider?"""

from __future__ import annotations

import time

import pytest

from app.data import telemetry


@pytest.fixture
def log(tmp_path):
    return telemetry.FetchLog(db_path=tmp_path / "telemetry.db")


@pytest.fixture(autouse=True)
def _reset_singleton():
    telemetry.reset()
    yield
    telemetry.reset()


# ------------------------------------------------------------------ classifying


def test_a_429_is_a_rate_limit():
    assert telemetry.looks_rate_limited(429)
    assert telemetry.looks_rate_limited(None, "HTTP 429 Too Many Requests")
    assert telemetry.looks_rate_limited(None, "YFRateLimitError('Too Many Requests. Rate limited.')")


def test_a_bad_symbol_is_not_a_rate_limit():
    assert not telemetry.looks_rate_limited(404, "No data returned for ZZZZ")
    assert not telemetry.looks_rate_limited(None, "stooq returned no daily rows for nope.us")


def test_error_classes_stay_groupable():
    assert telemetry.classify_error(TimeoutError("timed out")) == "timeout"
    assert telemetry.classify_error(ConnectionError("connection reset")) == "connection"
    assert telemetry.classify_error(ValueError("No data returned for X")) == "no_data"
    assert telemetry.classify_error(RuntimeError("stooq returned a non-CSV response")) == "bot_check"
    assert telemetry.classify_error(RuntimeError("rate limit hit")) == "rate_limit"
    # A name we do not know survives as the class name rather than "error".
    assert telemetry.classify_error(KeyError("weird")) == "KeyError"


# --------------------------------------------------------------------- writing


def test_a_row_round_trips(log):
    log.record(
        provider="yahoo",
        operation="history",
        symbol="SPY",
        ok=False,
        status=429,
        rows=0,
        duration_ms=812.5,
        error="Too Many Requests",
        error_class="rate_limit",
        rate_limited=True,
    )
    rows = log.recent(10)
    assert len(rows) == 1
    row = rows[0]
    assert row["provider"] == "yahoo"
    assert row["symbol"] == "SPY"
    assert row["ok"] is False
    assert row["rate_limited"] is True
    assert row["status"] == 429
    assert row["duration_ms"] == 812.5


def test_a_telemetry_failure_never_raises(tmp_path):
    """The whole point: a broken log must not cost a fetch."""
    broken = telemetry.FetchLog(db_path=tmp_path)  # a directory, not a database
    broken.record(provider="yahoo", operation="history", symbol="SPY", ok=True)
    # If it had raised, the test would already have failed.


def test_recent_filters(tmp_path):
    log = telemetry.FetchLog(db_path=tmp_path / "t.db")
    log.record(provider="yahoo", operation="history", symbol="SPY", ok=True, rows=250)
    log.record(provider="stooq", operation="csv", symbol="SPY", ok=False, error="429")
    log.record(provider="yahoo", operation="quote", symbol="QQQ", ok=False, error="boom")

    assert len(log.recent(10)) == 3
    assert [r["provider"] for r in log.recent(10, provider="stooq")] == ["stooq"]
    assert [r["symbol"] for r in log.recent(10, symbol="QQQ")] == ["QQQ"]
    failures = log.recent(10, failures_only=True)
    assert len(failures) == 2
    assert all(r["ok"] is False for r in failures)


# ------------------------------------------------------------------ summarising


def test_summary_counts_and_latency(log):
    for ms in (100.0, 200.0, 300.0, 400.0):
        log.record(
            provider="yahoo", operation="history", symbol="SPY", ok=True, rows=10, duration_ms=ms
        )
    log.record(
        provider="yahoo",
        operation="history",
        symbol="SPY",
        ok=False,
        status=429,
        duration_ms=500.0,
        error="Too Many Requests",
        error_class="rate_limit",
        rate_limited=True,
    )
    summary = log.summary(hours=1)
    assert summary["providers"], "no provider rows"
    yahoo = next(p for p in summary["providers"] if p["provider"] == "yahoo")
    assert yahoo["calls"] == 5
    assert yahoo["ok"] == 4
    assert yahoo["failed"] == 1
    assert yahoo["rate_limited"] == 1
    assert yahoo["rows"] == 40
    assert yahoo["last_error"]["error_class"] == "rate_limit"
    assert yahoo["last_ok"] is not None
    assert yahoo["p95_ms"] == 500.0  # the 500 ms failure is the slowest of the five


def test_summary_window_excludes_old_rows(log):
    log.record(provider="yahoo", operation="history", symbol="SPY", ok=True)
    # Rewrite ts into the past: the window is what makes "last 24h" meaningful.
    with log._open() as conn:  # noqa: SLF001 - a test needs to age a row
        conn.execute("UPDATE data_fetch_log SET ts = :ts", {"ts": time.time() - 7200})
    assert log.summary(hours=1)["providers"] == []
    assert log.summary(hours=24)["providers"], "a 2-hour-old row belongs in a 24-hour window"


# --------------------------------------------------------------------- the API


def test_providers_endpoint_reports_health(monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    log = telemetry.fetch_log()
    log.record(provider="yahoo", operation="history", symbol="SPY", ok=True, rows=250)
    log.record(
        provider="yahoo",
        operation="history",
        symbol="QQQ",
        ok=False,
        status=429,
        error="Too Many Requests",
        error_class="rate_limit",
        rate_limited=True,
    )
    resp = TestClient(app).get("/api/data/providers?hours=1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["hours"] == 1
    yahoo = next(p for p in body["providers"] if p["provider"] == "yahoo")
    assert yahoo["rate_limited"] == 1
    assert body["recent_failures"][0]["symbol"] == "QQQ"
    assert "symbols_cached" in body


def test_fetches_endpoint_is_a_literal_route_not_a_symbol():
    """`/api/data/{symbol}` must not swallow `/api/data/fetches`."""
    from fastapi.testclient import TestClient

    from app.main import app

    resp = TestClient(app).get("/api/data/fetches?limit=5&failures_only=true")
    assert resp.status_code == 200
    assert "rows" in resp.json()
