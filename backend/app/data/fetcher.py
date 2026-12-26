"""yfinance-powered data fetcher with local cache integration.

Freshness policy: daily re-downloads are gated by ``market_hours`` so we stop
asking Yahoo for data that is already final (closed market / recent fetch).
Quotes and profiles get short TTL caches to keep polling loops cheap. When
Yahoo fails, stooq (free CSV) is used as a deeper-history fallback so symbols
still get seeded.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from datetime import date, datetime, timezone

import pandas as pd
import yfinance as yf

from ..core.redact import redact_text
from . import market_hours, telemetry
from .local_cache import LocalCache, OHLCV_COLUMNS, normalize_ohlcv

log = logging.getLogger("axiom.data")

# A reasonable free default for daily data. The end is resolved per call, not at import:
# a long-running process (or the nightly job) otherwise keeps asking Yahoo for data up to
# the day the module was imported and never sees a new bar.
DEFAULT_START = "1980-01-01"
DEFAULT_END: str | None = None

# A cache shallower than this (in years) triggers a stooq backfill on Yahoo
# failure so the symbol still gets reasonable history.
MIN_CACHE_DEPTH_YEARS = 2.0

# ---- quote / profile TTL caches -----------------------------------------

QUOTE_TTL = 30.0            # seconds a live quote row is served from cache
QUOTE_ERROR_TTL = 10.0      # errored rows are cached much shorter
PROFILE_TTL = 3600.0        # seconds a profile is served from cache

_QUOTE_CACHE: dict[str, tuple[float, dict]] = {}
_QUOTE_LOCK = threading.Lock()
_QUOTE_HITS = 0
_QUOTE_MISSES = 0

_PROFILE_CACHE: dict[tuple, tuple[float, dict]] = {}
_PROFILE_LOCK = threading.Lock()

# ---- per-symbol single-flight registry (cache-stampede protection) --------
# Concurrent callers asking for the same uncached symbol share one "flight":
# the first thread performs the download while the rest wait on the symbol's
# lock and then read the freshly-filled cache instead of each hitting Yahoo.

_FETCH_LOCKS: dict[str, threading.Lock] = {}
_FETCH_LOCKS_GUARD = threading.Lock()


def _symbol_lock(symbol: str) -> threading.Lock:
    """Return the process-wide per-symbol fetch lock (created on first use)."""
    key = (symbol or "").strip().upper()
    with _FETCH_LOCKS_GUARD:
        lk = _FETCH_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _FETCH_LOCKS[key] = lk
        return lk


def quote_cache_stats() -> tuple[int, int]:
    """(hits, misses) for the in-process quote TTL cache."""
    with _QUOTE_LOCK:
        return _QUOTE_HITS, _QUOTE_MISSES


def _clean_float(v) -> float | None:
    """Return a JSON-safe float, mapping NaN/Inf/None to None."""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (math.inf, -math.inf):
        return None
    return f


def _connectivity_monitor():
    """Lazily resolve the connectivity monitor (owned by the connectivity
    agent — tolerate it being absent)."""
    try:
        from .connectivity import get_monitor

        return get_monitor()
    except Exception:  # noqa: BLE001
        return None


def _plugin_providers(kind: str) -> list[dict]:
    """Return active plugin-registered data providers for ``kind`` (fail-open)."""
    try:
        from ..ext import loader

        return [p for p in loader.get_data_providers().values() if p.get("kind") == kind]
    except Exception:  # noqa: BLE001
        return []


def _fetch_bars_from_plugins(
    symbol: str,
    start: str,
    end: str,
    auto_adjust: bool,
) -> tuple[str, pd.DataFrame, int] | None:
    """Try active ``kind="bars"`` plugin providers before Yahoo.

    Returns ``(provider_name, normalized_df, fetched_rows)`` on the first
    non-empty frame, or ``None`` if no plugin handled the symbol.
    """
    for p in _plugin_providers("bars"):
        pname = str(p.get("name") or "plugin")
        handler = p.get("handler")
        if handler is None:
            continue
        started = time.perf_counter()
        try:
            raw = handler(symbol=symbol, start=start, end=end, auto_adjust=auto_adjust)
            if raw is None or (isinstance(raw, pd.DataFrame) and raw.empty):
                continue
            if not isinstance(raw, pd.DataFrame):
                continue
            raw_cols = [c for c in ("OpenRaw", "HighRaw", "LowRaw", "CloseRaw") if c in raw.columns]
            raw_prices = raw[raw_cols].copy() if raw_cols else None
            df = normalize_ohlcv(raw)
            if df.empty:
                continue
            if raw_prices is not None:
                raw_prices.index = pd.to_datetime(raw_prices.index, errors="coerce")
                if getattr(raw_prices.index, "tz", None) is not None:
                    raw_prices.index = raw_prices.index.tz_convert(None)
                raw_prices.index = raw_prices.index.normalize()
                raw_prices = raw_prices[raw_prices.index.notna()]
                raw_prices = raw_prices[~raw_prices.index.duplicated(keep="first")].sort_index()
                df = df.join(raw_prices)
            fetched_rows = len(df)
            _record_fetch(
                pname,
                "history",
                symbol,
                ok=True,
                rows=fetched_rows,
                duration_ms=(time.perf_counter() - started) * 1000.0,
            )
            return pname, df, fetched_rows
        except Exception as exc:  # noqa: BLE001
            _record_fetch(
                pname,
                "history",
                symbol,
                ok=False,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                error=exc,
            )
            log.warning("data provider plugin '%s' failed for %s: %s", pname, symbol, exc)
    return None


def _fetch_quote_from_plugins(sym: str) -> dict | None:
    """Try active ``kind="quotes"`` plugin providers before Yahoo fast_info."""
    for p in _plugin_providers("quotes"):
        pname = str(p.get("name") or "plugin")
        handler = p.get("handler")
        if handler is None:
            continue
        started = time.perf_counter()
        try:
            res = handler(symbol=sym)
            if res is None or not isinstance(res, dict):
                continue
            if res.get("error") or res.get("price") is None:
                continue
            row = dict(res)
            row["symbol"] = sym
            row["price"] = _clean_float(row.get("price"))
            if row["price"] is None:
                continue
            row.setdefault(
                "retrieved_at",
                datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            )
            row.setdefault("source", pname)
            prev = row.get("regular_market_previous_close") or row.get("previous_close")
            if row.get("change") is None and prev:
                row["change"] = round(float(row["price"]) - float(prev), 4)
            if row.get("change_pct") is None and prev:
                row["change_pct"] = round((float(row["price"]) / float(prev) - 1.0), 5)
            return row
        except Exception as exc:  # noqa: BLE001
            _record_fetch(
                pname,
                "quote",
                sym,
                ok=False,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                error=exc,
            )
            log.warning("quote provider plugin '%s' failed for %s: %s", pname, sym, exc)
    return None


def _record_event(kind: str, symbol: str = "") -> None:
    """Record a fetch_ok / fetch_fail event on the connectivity monitor."""
    mon = _connectivity_monitor()
    if mon is None:
        return
    try:
        mon.record_event(kind, symbol=symbol)
    except TypeError:
        try:
            mon.record_event(kind)
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass


def _record_fetch(
    provider: str,
    operation: str,
    symbol: str,
    *,
    ok: bool,
    status: int | None = None,
    rows: int = 0,
    duration_ms: float | None = None,
    error: BaseException | str | None = None,
) -> None:
    """Write one provider-call row (never raises; see data/telemetry.py)."""
    text = str(error or "")
    telemetry.fetch_log().record(
        provider=provider,
        operation=operation,
        symbol=symbol,
        ok=ok,
        status=status,
        rows=rows,
        duration_ms=duration_ms,
        error=text,
        error_class=telemetry.classify_error(error),
        rate_limited=telemetry.looks_rate_limited(status, text),
    )


class DataFetcher:
    """Downloads and caches historical OHLCV for a set of symbols."""

    def __init__(self, cache: LocalCache | None = None) -> None:
        self.cache = cache or LocalCache()

    def fetch(
        self,
        symbol: str,
        start: str = DEFAULT_START,
        end: str | None = DEFAULT_END,
        force: bool = False,
        auto_adjust: bool = True,
    ) -> pd.DataFrame:
        """Return normalized daily OHLCV for a symbol, pulling from cache first.

        Unless ``force`` is set, the market-hours/cooldown policy decides
        whether a Yahoo fetch is even worth making: when the cache is fresh
        (final bars for the latest completed session, or fetched recently) the
        cache is served without touching the network. Yahoo failures fall back
        to the cache when it has data, or to a stooq seed when it doesn't.

        Single-flight guard: concurrent calls for the same symbol are
        serialized on a per-symbol lock — exactly one caller downloads; the
        rest wait and then serve the freshly-filled cache.
        """
        with _symbol_lock(symbol):
            return self._fetch_locked(symbol, start, end, force, auto_adjust)

    def _fetch_locked(
        self,
        symbol: str,
        start: str,
        end: str | None,
        force: bool,
        auto_adjust: bool,
    ) -> pd.DataFrame:
        end = end or date.today().isoformat()
        if not force and self.cache.exists(symbol):
            full = self.cache.load(symbol)
            if full is not None and not full.empty:
                last_fetch = self.cache.last_fetch(symbol)
                last_bar = full.index.max().date()
                if not market_hours.should_refresh_daily(last_fetch, last_bar):
                    log.info("Serving fresh cache for %s (last bar %s)", symbol, last_bar)
                    return self.cache.load(symbol, start, end)

        plugin_hit = _fetch_bars_from_plugins(symbol, start, end, auto_adjust)
        if plugin_hit is not None:
            pname, df, _fetched_rows = plugin_hit
            existing = self.cache.load(symbol) if self.cache.exists(symbol) else None
            if existing is not None and len(existing):
                merged = _merge_history(existing, df)
                if len(merged) >= len(df):
                    df = merged
            self.cache.save(symbol, df)
            self.cache.set_meta(symbol, last_fetch=time.time(), source=pname)
            _record_event("fetch_ok", symbol)
            return self.cache.load(symbol, start, end)

        try:
            df = self._download_yahoo(symbol, start, end, auto_adjust)
            self.cache.save(symbol, df)
            self.cache.set_meta(symbol, last_fetch=time.time(), source="yahoo")
            _record_event("fetch_ok", symbol)
        except Exception as exc:  # noqa: BLE001
            _record_event("fetch_fail", symbol)
            cached = self.cache.load(symbol) if self.cache.exists(symbol) else None
            if cached is not None and not cached.empty:
                # Shallow cache -> try to deepen it from stooq before serving.
                if _span_years(cached) < MIN_CACHE_DEPTH_YEARS:
                    try:
                        self.backfill_history(symbol, years=20, source="stooq")
                    except Exception as back_exc:  # noqa: BLE001
                        log.warning("stooq backfill failed for %s: %s", symbol, back_exc)
                log.warning("Yahoo fetch failed for %s (%s); serving cached data", symbol, exc)
                # Stale-on-error fallback: flag that we just served possibly
                # stale data so operators can spot provider outages via meta.
                self.cache.set_meta(
                    symbol,
                    last_stale_serve=time.time(),
                    last_error=redact_text(str(exc))[:300],
                )
                return self.cache.load(symbol, start, end)
            # Never cached: try to seed the symbol from stooq before giving up.
            try:
                self.backfill_history(symbol, years=20, source="stooq")
                seeded = self.cache.load(symbol, start, end)
                if seeded is not None and not seeded.empty:
                    return seeded
            except Exception as back_exc:  # noqa: BLE001
                log.warning("stooq seed failed for %s: %s", symbol, back_exc)
            raise ValueError(f"No data returned for {symbol} ({exc})") from exc

        return self.cache.load(symbol, start, end)

    def _download_yahoo(
        self,
        symbol: str,
        start: str,
        end: str,
        auto_adjust: bool,
    ) -> pd.DataFrame:
        """Download daily history from Yahoo and merge it over the cache.

        The merge is additive (never truncates history). Returns the full
        merged frame (not sliced to start/end).

        Every attempt is recorded in `app/data/telemetry.py`: yfinance does not go
        through `http_client`, so without this row a Yahoo rate limit is invisible.
        """
        log.info("Downloading %s", symbol)
        started = time.perf_counter()
        try:
            ticker = yf.Ticker(symbol)
            raw = ticker.history(
                start=start,
                end=end,
                auto_adjust=auto_adjust,
                actions=False,
                raise_errors=True,
            )
        except Exception as exc:
            _record_fetch(
                "yahoo",
                "history",
                symbol,
                ok=False,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                error=exc,
            )
            raise
        if raw is None or raw.empty:
            _record_fetch(
                "yahoo",
                "history",
                symbol,
                ok=False,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                error=ValueError(f"No data returned for {symbol}"),
            )
            raise ValueError(f"No data returned for {symbol}")

        df = normalize_ohlcv(raw)
        if df.empty:
            _record_fetch(
                "yahoo",
                "history",
                symbol,
                ok=False,
                rows=len(raw),
                duration_ms=(time.perf_counter() - started) * 1000.0,
                error=ValueError(f"No usable OHLCV for {symbol}"),
            )
            raise ValueError(f"No usable OHLCV for {symbol}")

        # What the provider returned, before the merge with the cache: "rows" in the log
        # must mean the download, not the symbol's total history.
        fetched_rows = len(df)

        # Feature #10: preserve BOTH price bases. Fetch the unadjusted (raw)
        # history too and store it in separate columns, so the UI can toggle
        # adjusted vs raw prices without re-downloading, and dividend-aware
        # equity curves stay possible.
        if auto_adjust:
            try:
                raw_hist = ticker.history(
                    start=start, end=end, auto_adjust=False, actions=False,
                    raise_errors=True,
                )
                raw_hist = normalize_ohlcv(raw_hist)
                if not raw_hist.empty:
                    raw_prices = raw_hist[["Open", "High", "Low", "Close"]].add_suffix("Raw")
                    df = df.join(raw_prices)
            except Exception:  # noqa: BLE001
                log.warning("Could not fetch raw (unadjusted) prices for %s", symbol)

        # MERGE, don't overwrite: a narrow refresh (e.g. start=2026-01-01) must
        # never truncate the full cached history. New rows overlay existing ones
        # by date; the union of all dates is kept.
        existing = self.cache.load(symbol) if self.cache.exists(symbol) else None
        if existing is not None and len(existing):
            merged = _merge_history(existing, df)
            if len(merged) >= len(df):
                df = merged
        _record_fetch(
            "yahoo",
            "history",
            symbol,
            ok=True,
            rows=fetched_rows,
            duration_ms=(time.perf_counter() - started) * 1000.0,
        )
        return df

    def backfill_history(
        self,
        symbol: str,
        years: int = 20,
        source: str = "stooq",
    ) -> dict:
        """Merge full stooq history into the local cache (additive).

        Never truncates existing rows; stooq only fills dates/NaNs we're
        missing (existing yahoo rows win on conflicts). Updates the symbol's
        meta with source='stooq'. Returns {ok, added_start, rows_before,
        rows_after, ...}.
        """
        if source != "stooq":
            raise ValueError(f"Unsupported backfill source: {source}")
        from . import stooq

        cutoff = None
        if years and years > 0:
            cutoff = (pd.Timestamp.now().normalize() - pd.DateOffset(years=int(years))).strftime("%Y-%m-%d")
        df = stooq.fetch_stooq_daily(symbol, start=cutoff)
        if df is None or df.empty:
            raise ValueError(f"stooq returned no data for {symbol}")

        existing = self.cache.load(symbol) if self.cache.exists(symbol) else None
        rows_before = int(len(existing)) if existing is not None and len(existing) else 0
        if existing is not None and len(existing):
            merged = _merge_backfill(existing, df)
        else:
            merged = df

        self.cache.save(symbol, merged)
        self.cache.set_meta(
            symbol,
            last_fetch=time.time(),
            source="stooq",
            backfill_start=str(merged.index.min().date()),
        )
        _record_event("fetch_ok", symbol)
        return {
            "symbol": symbol.upper(),
            "ok": True,
            "source": "stooq",
            "added_start": str(merged.index.min().date()),
            "rows_before": rows_before,
            "rows_after": int(len(merged)),
            "added_rows": int(len(merged)) - rows_before,
        }

    def update_all(
        self,
        symbols: list[str],
        start: str = DEFAULT_START,
        end: str | None = DEFAULT_END,
        force: bool = False,
    ) -> dict[str, dict]:
        """Fetch a list of symbols and return a status report per symbol.

        With ``force=False`` symbols that are still fresh per the policy are
        skipped (marked ``fresh: True``) instead of re-downloaded.
        """
        results: dict[str, dict] = {}
        for sym in symbols:
            try:
                if not force and self.cache.exists(sym):
                    cached = self.cache.load(sym)
                    last_fetch = self.cache.last_fetch(sym)
                    last_bar = cached.index.max().date() if cached is not None and len(cached) else None
                    if not market_hours.should_refresh_daily(last_fetch, last_bar):
                        dates = self.cache.cached_dates(sym) or {}
                        results[sym] = {"ok": True, "fresh": True, **dates}
                        continue
                self.fetch(sym, start=start, end=end, force=force)
                dates = self.cache.cached_dates(sym) or {}
                results[sym] = {"ok": True, **dates}
            except Exception as exc:  # noqa: BLE001
                log.exception("Failed to fetch %s", sym)
                results[sym] = {"ok": False, "error": str(exc)}
        return results

    def identify_canadian(self, symbol: str) -> bool:
        """Heuristic: '.TO' / '.V' suffixed tickers are Canadian exchanges."""
        return symbol.upper().endswith((".TO", ".V", ".CN"))


def _merge_history(existing: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame:
    """Union two OHLCV frames by date, preferring the newer frame's rows on
    conflicts (used so a narrow refresh never truncates cached history)."""
    merged = pd.concat([existing, new])
    merged = merged[~merged.index.duplicated(keep="last")].sort_index()
    return merged


def _merge_backfill(existing: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame:
    """Merge stooq history into the existing cache additively.

    Existing (yahoo) rows win on date conflicts; stooq only fills rows/dates
    that are missing or NaN in the existing frame. Never truncates.
    """
    existing, new = existing.align(new, join="outer")
    merged = existing.copy()
    for col in OHLCV_COLUMNS:
        mask = existing[col].isna() & new[col].notna()
        merged.loc[mask, col] = new.loc[mask, col]
    merged = merged[~merged.index.duplicated(keep="last")].sort_index()
    return merged


def _span_years(df: pd.DataFrame) -> float:
    if df is None or df.empty:
        return 0.0
    return (df.index.max() - df.index.min()).days / 365.25


def fetch_intraday(
    symbol: str,
    period: str = "5d",
    interval: str = "15m",
    max_rows: int | None = 1000,
    cache: LocalCache | None = None,
    retention_days: int = 60,
) -> pd.DataFrame:
    """Fetch recent intraday OHLCV from Yahoo and (feature #59) persist it.

    `period` is a yfinance period string ("1d", "5d", "1mo"...) and `interval`
    a bar size ("1m", "5m", "15m", "30m", "1h"...). Yahoo enforces a min
    interval per period (1m only up to ~7 days). When a ``cache`` is supplied
    the fresh bars are MERGED over the previously cached intraday bars (new
    rows win, full span preserved, rolling retention applied) so intraday
    history accumulates across days and intraday backtests can replay more
    than the last session.
    """
    t = yf.Ticker(symbol)
    live_exc: Exception | None = None
    try:
        raw = t.history(period=period, interval=interval, auto_adjust=True, actions=False)
    except Exception as exc:  # noqa: BLE001 — provider outage must not 500 when cache exists
        raw = None
        live_exc = exc
    if raw is None or raw.empty:
        if cache is not None and cache.intraday_exists(symbol, interval):
            df = cache.load_intraday(symbol, interval, max_rows=max_rows)
            if df is not None and not df.empty:
                if live_exc is not None:
                    log.warning(
                        "intraday fetch failed for %s (%s); serving %s cached bars",
                        symbol, live_exc, len(df),
                    )
                return df
        if live_exc is not None:
            raise ValueError(f"No intraday data returned for {symbol} ({live_exc})") from live_exc
        raise ValueError(f"No intraday data returned for {symbol}")
    df = _normalize_intraday(raw)
    if df.empty:
        raise ValueError(f"No usable intraday OHLCV for {symbol}")

    if cache is not None:
        cache.save_intraday(symbol, interval, df, retention_days=retention_days)
        df = cache.load_intraday(symbol, interval, max_rows=max_rows)
        if df is None or df.empty:
            df = _normalize_intraday(raw)

    if max_rows is not None and len(df) > max_rows:
        df = df.iloc[-max_rows:]
    return df


def _normalize_intraday(df: pd.DataFrame) -> pd.DataFrame:
    """Normalize an intraday yfinance frame, preserving timestamps."""
    if df is None or df.empty:
        return pd.DataFrame()

    df = df.copy()
    if isinstance(df.columns, pd.MultiIndex):
        df = df.droplevel(level=1, axis=1)
    for col in OHLCV_COLUMNS:
        if col not in df.columns:
            df[col] = float("nan")
    df = df[OHLCV_COLUMNS].copy()

    if not isinstance(df.index, pd.DatetimeIndex):
        df.index = pd.to_datetime(df.index)
    if df.index.tz is not None:
        df.index = df.index.tz_localize(None)
    df.index = pd.DatetimeIndex(df.index)

    for col in OHLCV_COLUMNS:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df = df[~df.index.duplicated(keep="first")].sort_index()
    df = df[(df["Close"].notna()) | (df["Open"].notna())]
    df["Volume"] = df["Volume"].fillna(0.0)
    return df


def _fetch_quote_row(sym: str) -> dict:
    """Fetch one symbol's quote row via fast_info (no cache). Returns a dict
    with an 'error' key on failure so the board stays resilient.

    Only *failures* are recorded in the fetch log: a board poll succeeds thousands of
    times a day and would drown the table, while a failing quote is exactly what the
    operator is looking for (usually a rate limit).
    """
    plugin_row = _fetch_quote_from_plugins(sym)
    if plugin_row is not None:
        return plugin_row

    row: dict = {"symbol": sym}
    started = time.perf_counter()
    try:
        t = yf.Ticker(sym)
        fi = t.fast_info
        price = _clean_float(fi["last_price"])
        row["price"] = price
        if price is not None:
            row["retrieved_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        for key in ("previous_close", "open", "day_high", "day_low", "volume", "market_cap", "currency", "regular_market_previous_close"):
            try:
                v = fi[key]
                row[key] = _clean_float(v) if key != "currency" else v
            except Exception:  # noqa: BLE001
                row[key] = None
        prev = row.get("regular_market_previous_close") or row.get("previous_close")
        if price is not None and prev is not None:
            row["change"] = round(price - prev, 4)
            row["change_pct"] = round((price / prev - 1.0), 5) if prev else None
        else:
            row["change"] = None
            row["change_pct"] = None
    except Exception as exc:  # noqa: BLE001
        row["error"] = str(exc)
        _record_fetch(
            "yahoo",
            "quote",
            sym,
            ok=False,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            error=exc,
        )
    return row


def get_quotes(symbols: list[str]) -> list[dict]:
    """Fetch lightweight live quotes via yfinance fast_info.

    fast_info follows the ticker's *current* price context (live for US/CA,
    delayed for some venues). Returns a compact dict per symbol; failures are
    included with an 'error' key so the board stays resilient.

    A short TTL cache (``QUOTE_TTL``) serves repeat requests without re-hitting
    Yahoo — polling loops for the same board only pay for a fast_info call once
    per TTL window. Cache-miss symbols are fetched in parallel (each fast_info
    is an independent network round-trip), so a 40-symbol board loads in ~1-2s
    instead of ~15s sequential.
    """
    global _QUOTE_HITS, _QUOTE_MISSES
    now = time.time()

    # 1) Serve everything that's still fresh from cache; collect misses.
    out: list[dict] = []
    misses: list[str] = []
    with _QUOTE_LOCK:
        for sym in symbols:
            entry = _QUOTE_CACHE.get(sym)
            if entry is not None and _quote_fresh(entry, now):
                _QUOTE_HITS += 1
                out.append(dict(entry[1]))
            else:
                _QUOTE_MISSES += 1
                misses.append(sym)

    # 2) Fetch all misses in parallel.
    if misses:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(10, len(misses))) as ex:
            fresh = list(ex.map(_fetch_quote_row, misses))
        with _QUOTE_LOCK:
            for sym, row in zip(misses, fresh):
                _QUOTE_CACHE[sym] = (now, dict(row))
        out.extend(fresh)

    # Reorder to match the requested input order (cache-hits and fresh merged).
    order = {s: i for i, s in enumerate(symbols)}
    out.sort(key=lambda r: order.get(r.get("symbol"), 0))
    return out


def _quote_fresh(entry: tuple[float, dict], now: float) -> bool:
    ts, row = entry
    ttl = QUOTE_ERROR_TTL if row.get("error") else QUOTE_TTL
    return now - ts < ttl


_FUNDAMENTAL_KEYS = {
    "trailingPE": "trailing_pe",
    "forwardPE": "forward_pe",
    "priceToBook": "price_to_book",
    "dividendYield": "dividend_yield",
    "beta": "beta",
    "marketCap": "market_cap",
    "enterpriseValue": "enterprise_value",
    "revenueGrowth": "revenue_growth",
    "earningsGrowth": "earnings_growth",
    "totalRevenue": "revenue",
    "trailingEps": "trailing_eps",
    "forwardEps": "forward_eps",
    "bookValue": "book_value",
    "debtToEquity": "debt_to_equity",
    "returnOnEquity": "return_on_equity",
    "totalCash": "total_cash",
    "totalDebt": "total_debt",
}


def get_profile(
    symbol: str,
    with_fundamentals: bool = True,
    with_sector: bool = True,
    force: bool = False,
) -> dict:
    """Fetch a tidy profile for a symbol via yfinance `info`.

    Combines the static classification data (sector/industry/country —
    issue #8) with headline fundamentals (EPS, revenue, P/E — issue #7).
    All values are JSON-safe; anything unavailable is omitted or None.

    Profiles are TTL-cached (``PROFILE_TTL``) per (symbol, flags) so the Data
    page doesn't re-pull ``info`` on every visit; ``force`` bypasses the cache.
    """
    key = (symbol.strip().upper(), bool(with_fundamentals), bool(with_sector))
    now = time.time()
    if not force:
        with _PROFILE_LOCK:
            hit = _PROFILE_CACHE.get(key)
            if hit is not None and now - hit[0] < PROFILE_TTL:
                return dict(hit[1])

    out: dict = {"symbol": symbol.upper()}
    try:
        info = yf.Ticker(symbol).info
        if not info or "longName" not in info:
            out["error"] = "No profile info returned"
            return out
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)
        return out

    if with_sector:
        for key_, field in (
            ("longName", "name"),
            ("industry", "industry"),
            ("sector", "sector"),
            ("industryKey", "industry_key"),
            ("sectorKey", "sector_key"),
            ("country", "country"),
            ("exchange", "exchange"),
            ("currency", "currency"),
            ("quoteType", "quote_type"),
            ("quoteTimezone", "timezone"),
        ):
            v = info.get(key_)
            if v is not None:
                out[field] = v
        for key_, field in (
            ("marketCap", "market_cap"),
            ("sharesOutstanding", "shares_outstanding"),
            ("floatShares", "float_shares"),
            ("fiftyTwoWeekHigh", "week_52_high"),
            ("fiftyTwoWeekLow", "week_52_low"),
        ):
            v = _clean_float(info.get(key_))
            if v is not None:
                out[field] = v

    if with_fundamentals:
        for key_, field in _FUNDAMENTAL_KEYS.items():
            v = _clean_float(info.get(key_))
            if v is not None and v != 0:
                out[field] = round(v, 6)
        prev_close = _clean_float(info.get("previousClose")) or _clean_float(out.get("regular_market_previous_close"))
        if "trailing_pe" in out and out.get("trailing_pe") is None:
            pass
        # derivation: P/E from price / trailing EPS when Yahoo omits it
        if "trailing_pe" not in out and "trailing_eps" in out and prev_close:
            eps = out["trailing_eps"]
            if eps:
                out["trailing_pe"] = round(prev_close / eps, 4)

    if "error" not in out:
        with _PROFILE_LOCK:
            _PROFILE_CACHE[key] = (now, dict(out))
    return out


class HealthCheck:
    """Checks connectivity to Yahoo finance periodically.

    Kept for backward compatibility; /api/health now prefers the connectivity
    monitor when present.
    """

    def __init__(self, min_interval: float = 60.0) -> None:
        self.min_interval = min_interval
        self._last: float | None = None
        self._ok = False

    def throttle(self) -> bool:
        now = time.time()
        if self._last is None or (now - self._last) >= self.min_interval:
            self._last = now
            try:
                self._ok = _ping()
            except Exception:  # noqa: BLE001
                self._ok = False
        return self._ok

    def status(self) -> dict:
        return {"reachable": self._ok, "last_check": self._last}


def _ping() -> bool:
    url = "https://query1.finance.yahoo.com/v8/finance/chart/SPY"
    try:
        from .http_client import get as http_get

        r = http_get(url, timeout=6, headers={"User-Agent": "Mozilla/5.0"})
        return r.status_code == 200
    except Exception:  # noqa: BLE001
        return False
