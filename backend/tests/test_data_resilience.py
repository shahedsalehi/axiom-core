"""Data-layer resilience tests: single-flight stampede guard, stale-on-error
fallbacks (daily + intraday), and CoinGecko Retry-After backoff.

No network anywhere: Yahoo downloads are monkeypatched at
``DataFetcher._download_yahoo``, HTTP at ``requests.get`` (crypto summary keeps
its historical seam), and caches live under ``tmp_path``.
"""

from __future__ import annotations

import threading
import time

import pandas as pd
import pytest

from app.data.fetcher import DataFetcher, fetch_intraday
from app.data.local_cache import LocalCache
from app.data import http_client


# --- helpers ------------------------------------------------------------------


def _mk_frame(rows: int, end: str = "2026-08-24", freq: str = "D") -> pd.DataFrame:
    """Synthetic normalized OHLCV frame with ``rows`` bars."""
    idx = pd.date_range(end=end, periods=rows, freq=freq)
    close = pd.Series([100.0 + i for i in range(rows)], index=idx)
    return pd.DataFrame(
        {
            "Open": close,
            "High": close + 1.0,
            "Low": close - 1.0,
            "Close": close,
            "Volume": [1000.0] * rows,
        },
        index=idx,
    )


@pytest.fixture
def quiet_events(monkeypatch):
    """Silence connectivity-monitor recording during fetch tests."""
    import app.data.fetcher as fetmod

    monkeypatch.setattr(fetmod, "_record_event", lambda *a, **k: None)


def _tmp_cache(tmp_path) -> LocalCache:
    return LocalCache(root=tmp_path / "raw", intraday_root=tmp_path / "intraday")


def test_yahoo_raw_prices_join_on_session_even_when_response_lengths_match(tmp_path, monkeypatch, quiet_events):
    from app.data import fetcher

    adjusted = _mk_frame(3, end="2024-01-05")
    raw = _mk_frame(3, end="2024-01-04")
    raw["Close"] *= 2

    class Ticker:
        def history(self, *, auto_adjust, **kwargs):
            return adjusted if auto_adjust else raw

    monkeypatch.setattr(fetcher.yf, "Ticker", lambda symbol: Ticker())
    result = DataFetcher(_tmp_cache(tmp_path)).fetch("SYNTH", force=True)
    assert result["Close"].tolist() == [100, 101, 102]
    assert result["CloseRaw"].iloc[:2].tolist() == [202, 204]
    assert pd.isna(result["CloseRaw"].iloc[-1])


# --- Part 1: single-flight stampede guard ---------------------------------------


def test_stampede_twenty_threads_one_download(tmp_path, monkeypatch, quiet_events):
    """20 concurrent fetches for one uncached symbol => exactly 1 network call."""
    cache = _tmp_cache(tmp_path)
    f = DataFetcher(cache)

    calls = {"n": 0}
    lock = threading.Lock()

    def fake_download(_self, symbol, start, end, auto_adjust):
        with lock:
            calls["n"] += 1
        time.sleep(0.15)  # simulated latency so all threads genuinely overlap
        return _mk_frame(60)

    monkeypatch.setattr(DataFetcher, "_download_yahoo", fake_download)

    n_threads = 20
    barrier = threading.Barrier(n_threads)
    results: list[pd.DataFrame] = []
    errors: list[Exception] = []

    def worker():
        try:
            barrier.wait(timeout=10)
            results.append(f.fetch("RESIL-STAMP", start="2026-01-01"))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert errors == [], f"worker threads failed: {errors}"
    assert calls["n"] == 1, f"expected exactly one download, saw {calls['n']}"
    assert len(results) == n_threads
    for df in results:
        assert len(df) == 60
        assert float(df["Close"].iloc[-1]) == pytest.approx(159.0)


def test_symbol_lock_registry_reuses_lock_per_symbol():
    import app.data.fetcher as fetmod

    a = fetmod._symbol_lock("spy")
    b = fetmod._symbol_lock(" spy ")
    c = fetmod._symbol_lock("SPY")
    d = fetmod._symbol_lock("qqq")
    assert a is b is c
    assert a is not d


def test_daily_coverage_marks_long_gaps_without_repeating_resolved_fallback(tmp_path):
    cache = _tmp_cache(tmp_path)
    bars = _mk_frame(3, end="2026-07-01")
    bars.index = pd.to_datetime(["2026-06-17", "2026-06-19", "2026-07-01"])
    cache.set_meta("SYNTH", last_fetch=20.0, last_stale_serve=10.0)

    coverage = cache.describe_daily_window("SYNTH", bars, "2026-06-01", "2026-07-02")

    assert coverage["first_session"] == "2026-06-17"
    assert coverage["last_session"] == "2026-07-01"
    assert coverage["warnings"] == [
        "SYNTH: 12 calendar days separate 2026-06-19 and 2026-07-01. "
        "Check the expected market sessions for this window."
    ]


# --- Part 2: stale-on-error fallback --------------------------------------------


def test_daily_stale_fallback_when_live_raises(tmp_path, monkeypatch, quiet_events):
    """Live fetch raising must serve the stale cached frame, flagged in meta."""
    cache = _tmp_cache(tmp_path)
    f = DataFetcher(cache)
    stale = _mk_frame(900, end="2026-07-01")  # ~2.5y deep -> no stooq backfill
    cache.save("RESIL-STALE", stale)

    def boom(_self, *a, **k):
        raise RuntimeError("provider outage")

    monkeypatch.setattr(DataFetcher, "_download_yahoo", boom)
    out = f.fetch("RESIL-STALE")

    assert out is not None and len(out) == 900
    assert float(out["Close"].iloc[-1]) == pytest.approx(999.0)
    meta = cache.get_meta("RESIL-STALE")
    assert isinstance(meta.get("last_stale_serve"), float)
    assert "provider outage" in str(meta.get("last_error"))
    coverage = cache.describe_daily_window("RESIL-STALE", out, "2024-01-01", "2026-07-02")
    assert coverage["last_session"] == "2026-07-01"
    assert coverage["bars"] == 900
    assert coverage["warnings"] == ["RESIL-STALE: the last refresh fell back to cached daily prices."]


def test_intraday_stale_fallback_when_live_raises(tmp_path, monkeypatch):
    """Intraday provider outage must fall back to persisted bars, not raise."""
    import app.data.fetcher as fetmod

    cache = _tmp_cache(tmp_path)
    saved = _mk_frame(96, end="2026-08-24 16:00", freq="15min")
    cache.save_intraday("RESIL-INT", "15m", saved)

    class BoomTicker:
        def history(self, **k):
            raise RuntimeError("yahoo 429")

    monkeypatch.setattr(fetmod.yf, "Ticker", lambda sym: BoomTicker())
    out = fetch_intraday("RESIL-INT", period="5d", interval="15m", cache=cache)
    assert len(out) == 96


def test_intraday_raises_when_neither_live_nor_cache(tmp_path, monkeypatch):
    import app.data.fetcher as fetmod

    cache = _tmp_cache(tmp_path)

    class BoomTicker:
        def history(self, **k):
            raise RuntimeError("yahoo down")

    monkeypatch.setattr(fetmod.yf, "Ticker", lambda sym: BoomTicker())
    with pytest.raises(ValueError, match="yahoo down"):
        fetch_intraday("RESIL-NONE", period="5d", interval="15m", cache=cache)


# --- Part 3: CoinGecko Retry-After backoff ---------------------------------------

@pytest.fixture
def cs():
    """The crypto summary module with a cold ranking cache per test."""
    import app.modules.crypto.summary as mod

    mod._CG_CACHE["ts"] = 0.0
    mod._CG_CACHE["symbols"] = []
    yield mod
    mod._CG_CACHE["ts"] = 0.0
    mod._CG_CACHE["symbols"] = []


class _Resp:
    def __init__(self, status=200, payload=None, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self._payload = payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        if self._payload is None:
            raise ValueError("bad json")
        return self._payload


def test_coingecko_429_honors_retry_after_then_succeeds(cs, monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(cs.time, "sleep", sleeps.append)
    payload = [{"symbol": "btc"}, {"symbol": "eth"}]
    responses = [_Resp(429, headers={"Retry-After": "2"}), _Resp(200, payload)]
    calls = {"n": 0}

    def fake_get(*a, **k):
        calls["n"] += 1
        return responses[calls["n"] - 1]

    monkeypatch.setattr(http_client, "get", fake_get)
    assert cs.top_crypto_symbols(3) == ["BTC-USD", "ETH-USD", "USDT-USD"]
    assert calls["n"] == 2          # exactly ONE retry
    assert sleeps == [2.0]          # bounded header value honored verbatim
    assert cs._CG_CACHE["symbols"]  # success was cached


def test_coingecko_5xx_retry_once_then_static_fallback(cs, monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(cs.time, "sleep", sleeps.append)
    responses = [
        _Resp(500, headers={"Retry-After": "1"}),
        _Resp(503, headers={"Retry-After": "1"}),
    ]
    calls = {"n": 0}

    def fake_get(*a, **k):
        calls["n"] += 1
        return responses[calls["n"] - 1]

    monkeypatch.setattr(http_client, "get", fake_get)
    assert cs.top_crypto_symbols(4) == list(cs.TOP_CRYPTO)[:4]
    assert calls["n"] == 2
    assert sleeps == [1.0]
    assert cs._CG_CACHE["symbols"] == []  # degraded result never cached


@pytest.mark.parametrize(
    "resp",
    [
        _Resp(429),                              # no Retry-After header
        _Resp(429, headers={"Retry-After": "abc"}),  # non-numeric form
        _Resp(429, headers={"Retry-After": "60"}),   # exceeds the 30s cap
    ],
)
def test_coingecko_unusable_retry_after_means_no_sleep_no_retry(cs, monkeypatch, resp):
    sleeps: list[float] = []
    monkeypatch.setattr(cs.time, "sleep", lambda s: sleeps.append(s))
    calls = {"n": 0}

    def fake_get(*a, **k):
        calls["n"] += 1
        return resp

    monkeypatch.setattr(http_client, "get", fake_get)
    assert cs.top_crypto_symbols(5) == list(cs.TOP_CRYPTO)[:5]
    assert calls["n"] == 1
    assert sleeps == []


def test_coingecko_statusless_response_still_falls_back(cs, monkeypatch):
    """Legacy mock shape (no status_code attr) degrades straight to static."""
    calls = {"n": 0}

    class BareResp:
        def raise_for_status(self):
            raise RuntimeError("HTTP 429")

        def json(self):
            return []

    def fake_get(*a, **k):
        calls["n"] += 1
        return BareResp()

    monkeypatch.setattr(http_client, "get", fake_get)
    assert cs.top_crypto_symbols(6) == list(cs.TOP_CRYPTO)[:6]
    assert calls["n"] == 1


# --- Part 4: an unreadable bar file is a cache miss, not a 500 -------------------
#
# Atomic writes stop US from producing a truncated parquet, but they cannot repair
# one written by an older pandas/pyarrow, by a process killed mid-`os.replace`, or by
# a bad disk. `read_parquet` used to raise straight out of `LocalCache.load`, which is
# called by `get_data`, the screener, the agent's bar loader and every page that
# touches the symbol. One bad file therefore broke that symbol permanently (and a
# 500 is what the user saw), while a cache miss is the honest, self-healing answer.


def test_a_corrupt_parquet_is_a_miss_and_is_quarantined(tmp_path):
    cache = _tmp_cache(tmp_path)
    cache.save("RESIL-CORRUPT", _mk_frame(40))
    path = cache.path_for("RESIL-CORRUPT")
    assert path.exists()
    path.write_bytes(b"PAR1 not really parquet")  # truncated / wrong magic

    assert cache.load("RESIL-CORRUPT") is None

    # Quarantined, not deleted silently: the bytes stay for inspection, and the
    # filename no longer matches the `*.parquet` glob that defines "cached".
    assert not path.exists()
    assert path.with_name(path.name + ".corrupt").exists()
    assert "RESIL-CORRUPT" not in cache.cached_symbols()


def test_quarantining_a_corrupt_file_forgets_its_freshness_metadata(tmp_path):
    """A quarantined symbol must not still look fresh, or it 404s until the cooldown."""
    cache = _tmp_cache(tmp_path)
    cache.save("RESIL-META", _mk_frame(40))
    cache.set_meta("RESIL-META", last_fetch=time.time(), last_bar="2026-08-24")
    cache.path_for("RESIL-META").write_bytes(b"broken")

    assert cache.load("RESIL-META") is None
    assert cache.get_meta("RESIL-META") == {}
    assert cache.last_fetch("RESIL-META") is None
    assert cache.last_bar_date("RESIL-META") is None


def test_a_parquet_without_our_columns_is_treated_as_unreadable(tmp_path):
    cache = _tmp_cache(tmp_path)
    path = cache.path_for("RESIL-SHAPE")
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"unrelated": [1.0, 2.0]}).to_parquet(path)

    assert cache.load("RESIL-SHAPE") is None
    assert path.with_name(path.name + ".corrupt").exists()


def test_a_good_cache_file_still_loads_after_a_quarantine(tmp_path):
    cache = _tmp_cache(tmp_path)
    cache.save("RESIL-GOOD", _mk_frame(40))
    cache.save("RESIL-BAD", _mk_frame(40))
    cache.path_for("RESIL-BAD").write_bytes(b"broken")

    assert cache.load("RESIL-BAD") is None
    good = cache.load("RESIL-GOOD")
    assert good is not None and len(good) == 40
    # Re-saving the symbol writes a fresh file and it reads normally again.
    cache.save("RESIL-BAD", _mk_frame(12))
    assert len(cache.load("RESIL-BAD")) == 12


# --- Part 5: get_data parses the parquet once, not three times -------------------


def test_serving_the_cache_parses_the_parquet_once(tmp_path, monkeypatch):
    """`get_data` loaded the same file three times on the common path: the frame, the
    freshness probe's own copy, then a re-read. A universe scan paid that per symbol."""
    from app import main as main_mod

    cache = _tmp_cache(tmp_path)
    cache.save("PERF-ONE", _mk_frame(60, end="2026-08-24"))
    cache.set_meta("PERF-ONE", last_fetch=time.time(), last_bar="2026-08-24")
    monkeypatch.setattr(main_mod, "cache", cache)
    monkeypatch.setattr(main_mod.market_hours, "should_refresh_daily", lambda *a, **k: False)

    calls = {"n": 0}
    real_load = cache.load

    def counting(symbol, *args, **kwargs):
        calls["n"] += 1
        return real_load(symbol, *args, **kwargs)

    monkeypatch.setattr(cache, "load", counting)
    df = main_mod.get_data("PERF-ONE")
    assert len(df) == 60
    assert calls["n"] == 1, "serving the cache must not re-parse the parquet"


def test_a_date_filtered_request_still_probes_the_full_history(tmp_path, monkeypatch):
    """Reusing a filtered frame for the freshness probe would read its window end as
    the last bar and refetch for no reason, so it must be passed only when unfiltered."""
    from app import main as main_mod

    cache = _tmp_cache(tmp_path)
    cache.save("PERF-TWO", _mk_frame(60, end="2026-08-24"))
    monkeypatch.setattr(main_mod, "cache", cache)

    seen: list[object] = []

    def probe(symbol, start, end, cached=None):
        seen.append(cached)
        return False

    monkeypatch.setattr(main_mod, "_maybe_refresh_symbol", probe)
    main_mod.get_data("PERF-TWO", start="2026-06-01")
    assert seen[-1] is None, "a filtered frame must not be used as the freshness probe"
    main_mod.get_data("PERF-TWO")
    assert seen[-1] is not None, "an unfiltered frame should be reused for the probe"
