"""Tests for W6-C macro + sentiment gauges (FRED + Fear & Greed)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from app.data import http_client


def test_historical_macro_tool_uses_only_the_requested_vintage(monkeypatch):
    from app.agent.tools.econ import t_get_economy_state

    def fetch(url, *, params, timeout):
        assert params["realtime_start"] == params["realtime_end"] == params["observation_end"] == "2024-02-28"
        response = MagicMock(status_code=200)
        response.json.return_value = {"observations": [
            {"date": "2024-01-01", "value": "3.7", "realtime_start": "2024-02-28", "realtime_end": "2024-02-28"},
            {"date": "2024-01-01", "value": "3.9", "realtime_start": "2024-03-01", "realtime_end": "2024-03-01"},
        ]}
        return response

    monkeypatch.setenv("FRED_API_KEY", "fixture-key")
    monkeypatch.setattr(http_client, "get", fetch)
    args = {"vintage": {"series_id": "UNRATE", "as_of": "2024-02-28"}}
    out = t_get_economy_state(args)
    assert out["source"] == "ALFRED" and out["unit"] == "percent"
    assert out["observations"] == [{"date": "2024-01-01", "value": 3.7}]
    monkeypatch.delenv("FRED_API_KEY")
    assert t_get_economy_state(args)["ok"] is False


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _canned_cpi_csv() -> str:
    # 14 months: 2023-01 to 2024-02, values 100..113
    lines = ["DATE,VALUE"]
    base = 100.0
    for i in range(14):
        y = 2023 + (i // 12)
        m = 1 + (i % 12)
        d = f"{y:04d}-{m:02d}-01"
        lines.append(f"{d},{base + i:.1f}")
    return "\n".join(lines)


def _canned_unrate_csv() -> str:
    lines = ["DATE,VALUE"]
    for i in range(5):
        lines.append(f"2024-0{i+1}-01,{4.0 + i*0.1:.1f}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# FRED CSV parsing + YoY
# ---------------------------------------------------------------------------

def test_fetch_fred_series_parses_csv_and_yoy(monkeypatch, tmp_path):
    """Canned CSV → correct row parsing + yoy computation."""
    import app.data.fred as fred

    # redirect cache dir to tmp
    monkeypatch.setattr(fred, "CACHE_DIR", tmp_path)

    canned = _canned_cpi_csv()

    def fake_get(url, params=None, timeout=None, headers=None):
        m = MagicMock()
        m.status_code = 200
        m.text = canned
        m.raise_for_status = MagicMock()
        return m

    monkeypatch.setattr(http_client, "get", fake_get)

    rows = fred.fetch_fred_series("CPIAUCSL", observations=14)
    assert len(rows) == 14
    assert rows[0]["date"] == "2023-01-01"
    assert rows[0]["value"] == 100.0
    assert rows[-1]["date"] == "2024-02-01"
    assert rows[-1]["value"] == 113.0

    # YoY: latest 113 vs value 12 months prior = 101 (2023-02-01)
    # _compute_yoy uses rows[-1] vs rows[-13]
    yoy = fred._compute_yoy(rows)
    assert yoy is not None
    # 113 / 101 -1 = 0.1188... -> 11.88
    assert abs(yoy - 11.88) < 0.01

    # also test missing values skipped
    csv_with_dots = "DATE,VALUE\n2024-01-01,100.0\n2024-02-01,.\n2024-03-01,102.0\n"
    # write cache fresh then ensure parse handles dot
    def fake_get2(url, params=None, timeout=None, headers=None):
        m = MagicMock()
        m.status_code = 200
        m.text = csv_with_dots
        m.raise_for_status = MagicMock()
        return m
    monkeypatch.setattr(http_client, "get", fake_get2)
    # force cache miss by using different id
    rows2 = fred.fetch_fred_series("TEST_DOTS", observations=10)
    assert len(rows2) == 2
    assert rows2[0]["value"] == 100.0
    assert rows2[1]["value"] == 102.0


def test_fetch_fred_series_cache_hit(monkeypatch, tmp_path):
    """Pre-written fresh cache → no HTTP call."""
    import app.data.fred as fred

    monkeypatch.setattr(fred, "CACHE_DIR", tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)
    canned = _canned_unrate_csv()
    cache_path = tmp_path / "fred_UNRATE.csv"
    cache_path.write_text(canned, encoding="utf-8")
    # ensure fresh (<6h)
    assert fred._is_fresh(cache_path, fred.CACHE_TTL_FRED)

    def exploding_get(*a, **kw):
        raise AssertionError("HTTP should not be called on cache hit")

    monkeypatch.setattr(http_client, "get", exploding_get)

    rows = fred.fetch_fred_series("UNRATE", observations=5)
    assert len(rows) == 5
    assert rows[0]["value"] == 4.0


# ---------------------------------------------------------------------------
# macro_snapshot
# ---------------------------------------------------------------------------

def test_macro_snapshot_partial_failure(monkeypatch, tmp_path):
    """One series failing → others still present, no raise."""
    import app.data.fred as fred

    monkeypatch.setattr(fred, "CACHE_DIR", tmp_path)

    # stub fetch_fred_series to succeed for all except DGS10
    orig_series = dict(fred.SERIES)

    def fake_fetch(sid, observations=24):
        if sid == "DGS10":
            return []
        # return 5 rows for others
        return [{"date": f"2024-0{i+1}-01", "value": 100.0 + i} for i in range(5)]

    monkeypatch.setattr(fred, "fetch_fred_series", fake_fetch)

    snap = fred.macro_snapshot()
    # should not raise, should contain all series keys
    for sid in orig_series:
        assert sid in snap
    # DGS10 should be error entry
    assert "error" in snap["DGS10"]
    # others should have latest/prev
    assert "latest" in snap["CPIAUCSL"]
    assert snap["CPIAUCSL"]["latest"] == 104.0
    # ensure _as_of present
    assert "_as_of" in snap


def test_macro_snapshot_never_raises_even_if_fetch_throws(monkeypatch, tmp_path):
    import app.data.fred as fred
    monkeypatch.setattr(fred, "CACHE_DIR", tmp_path)

    def exploding_fetch(sid, observations=24):
        raise RuntimeError("boom")

    monkeypatch.setattr(fred, "fetch_fred_series", exploding_fetch)
    snap = fred.macro_snapshot()
    for sid in fred.SERIES:
        assert "error" in snap[sid]


# ---------------------------------------------------------------------------
# Fear & Greed
# ---------------------------------------------------------------------------

def test_fear_greed_canned_json_happy_path(monkeypatch, tmp_path):
    import app.data.fred as fred

    monkeypatch.setattr(fred, "CACHE_DIR", tmp_path)

    payload = {"fear_and_greed": {"score": 42, "rating": "fear", "timestamp": "2024-01-01"}}

    def fake_get(url, timeout=None, headers=None):
        m = MagicMock()
        m.status_code = 200
        m.json = MagicMock(return_value=payload)
        m.text = json.dumps(payload)
        return m

    monkeypatch.setattr(http_client, "get", fake_get)

    res = fred.fear_greed()
    assert res["value"] == 42
    assert res["score"] == 42
    assert res["label"].lower() == "fear"
    assert "as_of" in res

    # alternative shape: top-level score
    payload2 = {"score": 75}
    def fake_get2(url, timeout=None, headers=None):
        m = MagicMock()
        m.status_code = 200
        m.json = MagicMock(return_value=payload2)
        m.text = json.dumps(payload2)
        return m
    # need fresh cache miss: remove cache file
    fg_cache = tmp_path / "fear_greed.json"
    if fg_cache.exists():
        fg_cache.unlink()
    monkeypatch.setattr(http_client, "get", fake_get2)
    res2 = fred.fear_greed()
    assert res2["value"] == 75
    # 75 is at Greed boundary (55-75 Greed)
    assert res2["label"] in ("Greed", "Extreme Greed")


def test_fear_greed_http_error_returns_error_shape(monkeypatch, tmp_path):
    import app.data.fred as fred
    monkeypatch.setattr(fred, "CACHE_DIR", tmp_path)
    # ensure no fresh cache
    fg_cache = tmp_path / "fear_greed.json"
    if fg_cache.exists():
        fg_cache.unlink()

    def fake_get(url, timeout=None, headers=None):
        m = MagicMock()
        m.status_code = 418
        m.text = "I'm a teapot. You're a bot."
        m.json = MagicMock(return_value={})
        return m

    monkeypatch.setattr(http_client, "get", fake_get)
    res = fred.fear_greed()
    assert "error" in res
    assert "418" in res["error"] or "teapot" in res["error"].lower() or "HTTP" in res["error"]

    # also test exception path
    def raising_get(url, timeout=None, headers=None):
        raise RuntimeError("network down")

    monkeypatch.setattr(http_client, "get", raising_get)
    # remove cache again
    if fg_cache.exists():
        fg_cache.unlink()
    res2 = fred.fear_greed()
    assert "error" in res2


def test_fear_greed_cached_file_served_when_fresh(monkeypatch, tmp_path):
    import app.data.fred as fred
    monkeypatch.setattr(fred, "CACHE_DIR", tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)
    cached = {"value": 66, "label": "Greed", "as_of": "2024-01-02", "score": 66}
    fg_cache = tmp_path / "fear_greed.json"
    fg_cache.write_text(json.dumps(cached), encoding="utf-8")
    assert fred._is_fresh(fg_cache, fred.CACHE_TTL_FG)

    def exploding_get(*a, **kw):
        raise AssertionError("HTTP should not be called on fresh cache hit")

    monkeypatch.setattr(http_client, "get", exploding_get)
    res = fred.fear_greed()
    assert res["value"] == 66
    assert res["label"] == "Greed"


# ---------------------------------------------------------------------------
# market_context includes macro + fear_greed
# ---------------------------------------------------------------------------

def test_market_context_includes_macro_and_fear_greed(monkeypatch, tmp_path):
    """market_context() must expose macro + fear_greed plus pre-existing keys."""
    import app.agent.morning as morning_mod

    # stub the data fetchers to avoid network/cache
    canned_macro = {"CPIAUCSL": {"id": "CPIAUCSL", "label": "CPI", "latest": 320.0}}
    canned_fg = {"value": 55, "label": "Neutral", "as_of": "2024-01-01"}

    monkeypatch.setattr(morning_mod, "macro_snapshot", lambda: canned_macro)
    monkeypatch.setattr(morning_mod, "fear_greed", lambda: canned_fg)
    monkeypatch.setattr(morning_mod, "get_quotes", lambda syms: [])
    monkeypatch.setattr(morning_mod, "fetch_news", lambda q, n: [])
    monkeypatch.setattr(morning_mod, "market_sentiment", lambda syms: {"score": 0})

    ctx = morning_mod.market_context(universe=[])
    # new keys
    assert "macro" in ctx
    assert "fear_greed" in ctx
    assert ctx["macro"] == canned_macro
    assert ctx["fear_greed"] == canned_fg
    # pre-existing keys still present
    for key in ("date", "as_of", "indices", "sectors", "bonds", "commodities", "top_movers", "econ_calendar", "news", "sentiment"):
        assert key in ctx, f"missing pre-existing key {key}"


def test_market_context_bounded_and_stale(monkeypatch):
    """market_context() must never hang: slow build -> last-good served, flagged stale."""
    import time as _time

    import app.agent.morning as morning_mod

    seeded = {
        "indices": [{"symbol": "^GSPC", "label": "S&P 500", "price": 1.0}],
        "as_of": "seeded",
        "_seed": True,
    }
    monkeypatch.setattr(morning_mod, "_LAST_GOOD", seeded)
    monkeypatch.setattr(morning_mod, "_CTX_BUILD_TIMEOUT", 0.4)

    def hang_get_quotes(syms):
        _time.sleep(1.5)
        return []

    monkeypatch.setattr(morning_mod, "get_quotes", hang_get_quotes)
    # stub the other sections so the ABANDONED build thread (which outlives
    # this test) finishes in ~1.6s instead of making real network calls for
    # minutes and holding the single-flight lock past the next test.
    monkeypatch.setattr(morning_mod, "fetch_news", lambda q, n: [])
    monkeypatch.setattr(morning_mod, "market_sentiment", lambda syms: {"score": 0})
    monkeypatch.setattr(morning_mod, "macro_snapshot", lambda: {})
    monkeypatch.setattr(morning_mod, "fear_greed", lambda: {"value": 50})

    t0 = _time.monotonic()
    ctx = morning_mod.market_context(universe=[])
    elapsed = _time.monotonic() - t0
    assert elapsed < 1.2, f"market_context took {elapsed:.1f}s — must be bounded"
    assert ctx is not seeded  # defensive copy, seed untouched
    assert ctx["_seed"] is True
    assert ctx["stale"] is True


def test_market_context_parallel_sections_degrade_independently(monkeypatch):
    """A slow section (macro) must not starve the others: quotes still return."""
    import time as _time

    import app.agent.morning as morning_mod

    # ensure any in-flight build from prior tests released the single-flight lock
    for _ in range(50):
        if morning_mod._BUILD_LOCK.acquire(blocking=False):
            morning_mod._BUILD_LOCK.release()
            break
        _time.sleep(0.1)
    else:
        pytest.fail("market_context build lock stuck from prior test")

    def slow_macro():
        _time.sleep(3.0)
        return {"CPIAUCSL": {"latest": 1}}

    monkeypatch.setattr(morning_mod, "macro_snapshot", slow_macro)
    monkeypatch.setattr(morning_mod, "fear_greed", lambda: {"value": 50, "label": "Neutral"})
    monkeypatch.setattr(
        morning_mod, "get_quotes",
        lambda syms: [{"symbol": "^GSPC", "price": 1.0, "change_pct": 0.5}],
    )
    monkeypatch.setattr(morning_mod, "fetch_news", lambda q, n: [{"title": "t"}])
    monkeypatch.setattr(morning_mod, "market_sentiment", lambda syms: {"score": 1})

    t0 = _time.monotonic()
    ctx = morning_mod.market_context(universe=[])
    elapsed = _time.monotonic() - t0
    # instant sections present even though macro is slow
    assert any(r["symbol"] == "^GSPC" for r in ctx["indices"])
    assert ctx["news"] == [{"title": "t"}]
    # macro either made it or degraded to an error shape — never hangs the build
    assert "macro" in ctx and ("error" in ctx["macro"] or "CPIAUCSL" in ctx["macro"])
    assert elapsed < 10.0, f"parallel build took {elapsed:.1f}s — must stay bounded"


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------

def test_macro_snapshot_endpoint(monkeypatch, tmp_path):
    """GET /api/macro/snapshot → 200 + shape, lazy imports + never 500."""
    import app.data.fred as fred
    import app.data.sentiment_gauge as sg

    # patch both fetchers to canned data so endpoint doesn't hit network
    monkeypatch.setattr(fred, "macro_snapshot", lambda: {"CPIAUCSL": {"id": "CPIAUCSL", "label": "CPI", "latest": 1}})
    monkeypatch.setattr(sg, "fear_greed", lambda: {"value": 50, "label": "Neutral", "as_of": "2024-01-01"})

    # Need to ensure main's lazy imports see our patches — patch the source
    # modules that main imports from.
    # main does: from .data.fred import macro_snapshot
    #           from .data.sentiment_gauge import fear_greed
    # So patching those modules is enough before TestClient request.

    from app.main import app

    client = TestClient(app)
    r = client.get("/api/macro/snapshot")
    assert r.status_code == 200
    body = r.json()
    assert "macro" in body
    assert "fear_greed" in body
    assert body["macro"]["CPIAUCSL"]["latest"] == 1
    assert body["fear_greed"]["value"] == 50

    # even when underlying functions raise, endpoint still 200 with error inline
    monkeypatch.setattr(fred, "macro_snapshot", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(sg, "fear_greed", lambda: (_ for _ in ()).throw(RuntimeError("boom2")))
    r2 = client.get("/api/macro/snapshot")
    assert r2.status_code == 200
    assert "error" in r2.json()["macro"] or "error" in str(r2.json())
